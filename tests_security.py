"""Security tests: SQL injection, XSS, CSRF, access control, headers, input limits.

The injection payloads are sent to every place a visitor can put text or a number: the PIN step, the PIN in the
address, nicknames, code, language and event fields, query strings, slugs and the admin search and filter boxes.
For each one we check the server does not crash (no 500), no database error text leaks, the stored text is the
literal text that was typed, and no table lost or gained rows it should not have.
"""
import re
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, override_settings
from django.urls import reverse

from competitions.models import CodingQuestion, Competition
from exams import services
from exams.models import AdminAction, Answer, ExamSession, Participant, Violation
from exams.tests import ExamTestCase
from judging.models import CaseResult, Language, QuestionTestCase, Submission
from judging.tests import FakeRunner, JudgeTestCase, correct

User = get_user_model()
ROOT = Path(__file__).resolve().parent.parent

SQLI_PAYLOADS = [
    "' OR '1'='1", "' OR 1=1 --", "'; DROP TABLE competitions_competition; --", '" OR ""="',
    "1; DELETE FROM auth_user;", "' UNION SELECT username, password, 1 FROM auth_user --", "admin'--", "%' OR '%'='",
    "1' AND SLEEP(5)--", "\\'; SELECT 1; --", "Robert'); DROP TABLE exams_participant;--", "' OR ''='",
    "1 OR 1=1", "x' AND (SELECT COUNT(*) FROM sqlite_master) > 0 --", "'; UPDATE auth_user SET is_superuser=1; --",
    "\u0000", "{{7*7}}", "${7*7}", "%00", "../../etc/passwd",
]
DB_ERROR = re.compile(r"sqlite3|OperationalError|ProgrammingError|IntegrityError|syntax error|near \"|no such table|Traceback", re.I)
TABLES = [User, Competition, CodingQuestion, ExamSession, Participant, Answer, Violation, Submission, CaseResult,
          Language, QuestionTestCase, AdminAction]


def snapshot():
    return {model.__name__: model.objects.count() for model in TABLES}


class SecurityTestCase(JudgeTestCase):
    """Alice (self.client) has an exam in progress; a runner double and one admin exist."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.boss = User.objects.create_superuser("boss", "boss@example.com", "pw-S3cure-123")
        self.pin = self.competition.join_code
        self.use(FakeRunner(correct))

    def clean(self, response, label=""):
        self.assertLess(response.status_code, 500, f"server error for {label!r}")
        body = response.content.decode("utf-8", "replace")
        self.assertIsNone(DB_ERROR.search(body), f"database error text leaked for {label!r}")
        return response


# ================================================================ SQL injection
class SqlInjectionTests(SecurityTestCase):
    def test_no_application_code_builds_sql_by_hand(self):
        pattern = re.compile(r"\.raw\(|\.extra\(|RawSQL|cursor\(|connection\.execute|\.execute\(")
        offenders = []
        for path in ROOT.rglob("*.py"):
            if any(part in path.parts for part in ("migrations", ".venv", "venv", "site-packages")) or path.name.startswith("test"):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line) and not line.strip().startswith("#"):
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "every query must go through the ORM's parameterised queries")

    def test_the_pin_step_never_treats_input_as_sql(self):
        before = snapshot()
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                client = Client()
                response = self.clean(client.post(reverse("exams:login"), {"pin": payload}), payload)
                self.assertEqual(response.status_code, 200, "an injection string must not be accepted as a PIN")
        self.assertEqual(snapshot(), before)

    def test_the_pin_in_the_address_never_matches_a_game(self):
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                response = self.clean(Client().get(f"/join/{quote(payload, safe='')}/"), payload)
                self.assertIn(response.status_code, (302, 404))
                if response.status_code == 302:
                    self.assertEqual(response["Location"], reverse("exams:login"))

    def test_nicknames_are_stored_as_literal_text_and_nothing_else_changes(self):
        accepted = 0
        for number, payload in enumerate(SQLI_PAYLOADS):
            with self.subTest(payload=payload):
                before = snapshot()
                client = Client()
                response = self.clean(client.post(reverse("exams:join", args=[self.pin]), {"nickname": payload}), payload)
                after = snapshot()
                if response.status_code == 302:
                    accepted += 1
                    stored = Participant.objects.latest("pk").nickname
                    self.assertEqual(stored, " ".join(__import__("unicodedata").normalize("NFKC", payload).split()))
                    self.assertEqual(after["Participant"], before["Participant"] + 1)
                    self.assertEqual(after["User"], before["User"] + 1)
                else:
                    self.assertEqual(after, before)
                for name in ("Competition", "CodingQuestion", "ExamSession", "Submission", "Answer"):
                    self.assertEqual(after[name], before[name])
        self.assertGreater(accepted, 0)                       # apostrophes and SQL words are ordinary text
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 1)     # the UPDATE ... is_superuser payload did nothing
        self.assertTrue(User.objects.filter(username="alice").exists())

    def test_a_sql_looking_nickname_is_shown_escaped_on_every_page(self):
        nick = "Robert'); DROP--"
        client = Client()
        client.post(reverse("exams:join", args=[self.pin]), {"nickname": nick})
        user = User.objects.get(participant__nickname=nick)
        self.competition.results_published_at = self.competition.start_time
        self.competition.save()
        from judging.models import Submission as S
        session = services.create_session(user, self.competition, self.now)
        services.begin_session(session, self.now)
        S.objects.create(session=session, question=self.q1, language=self.python, source_code="x", kind="submit", status="completed",
                         verdict="accepted", passed_count=1, total_count=1, passed_weight=1, total_weight=1, score=5)
        page = self.clean(Client().get(reverse("results:leaderboard", args=[self.competition.slug])))
        self.assertContains(page, "Robert&#x27;); DROP--")
        self.client.force_login(self.boss)
        for url in ["/admin/exams/participant/", "/admin/exams/examsession/", f"/admin/competitions/competition/{self.competition.pk}/standings/"]:
            self.clean(self.client.get(url), url)
        self.assertEqual(Participant.objects.filter(nickname=nick).count(), 1)

    def test_exam_inputs_are_stored_literally(self):
        answer_url = reverse("exams:answer", args=[self.competition.slug, self.q1.id])
        before = snapshot()
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                response = self.clean(self.client.post(answer_url, {"code": payload, "language": payload}), payload)
                self.assertEqual(response.status_code, 200)
                saved = Answer.objects.get(session=self.session, question=self.q1)
                self.assertEqual(saved.code, payload)                       # the text itself, untouched
                self.assertEqual(saved.language_slug, "")                   # a non-slug language is dropped
        after = snapshot()
        self.assertEqual({k: v for k, v in after.items() if k != "Answer"}, {k: v for k, v in before.items() if k != "Answer"})

    def test_violation_and_event_fields_cannot_inject(self):
        url = self.url("violation")
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                self.clean(self.client.post(url, {"kind": payload, "detail": payload}), payload)
        self.assertFalse(Violation.objects.exclude(kind__in=["tab_hidden", "fullscreen_exit", "focus_lost", "navigation_attempt", "connection_gap"]).exists())
        self.clean(self.client.post(url, {"kind": "tab_hidden", "detail": "' OR 1=1 --"}))
        self.assertEqual(Violation.objects.get(kind="tab_hidden").detail, "' OR 1=1 --")

    def test_run_and_submit_inputs_cannot_inject(self):
        for number, payload in enumerate(SQLI_PAYLOADS):
            with self.subTest(payload=payload):
                bad = self.clean(self.send("run", language=payload, code="print(1)"), payload)
                self.assertEqual(bad.status_code, 400)                      # unknown language
        self.session.submissions.all().delete()
        for payload in ["' OR 1=1 --", "'; DROP TABLE judging_submission; --"]:
            response = self.clean(self.send("submit", code=payload), payload)
            self.assertEqual(response.status_code, 201)
            self.finish(response)
        self.assertEqual(sorted(Submission.objects.values_list("source_code", flat=True)), sorted(["' OR 1=1 --", "'; DROP TABLE judging_submission; --"]))

    def test_query_strings_and_numeric_ids_cannot_inject(self):
        for payload in SQLI_PAYLOADS:
            q = quote(payload, safe="")
            for url in [self.jurl("history") + f"?question={q}", f"/competitions/{q}/", f"/competitions/{q}/leaderboard/",
                        f"/competitions/{q}/exam/state/", f"/competitions/{self.competition.slug}/results/submissions/{q}/"]:
                with self.subTest(url=url):
                    self.clean(self.client.get(url), url)
        self.assertEqual(self.client.get(self.jurl("history") + "?question=1 OR 1=1").status_code, 200)

    def test_admin_search_filter_and_ordering_boxes_cannot_inject(self):
        self.client.force_login(self.boss)
        pages = ["/admin/exams/examsession/", "/admin/exams/participant/", "/admin/judging/submission/", "/admin/competitions/competition/",
                 "/admin/competitions/codingquestion/", "/admin/exams/adminaction/", "/admin/exams/violation/", "/admin/auth/user/"]
        before = snapshot()
        for page in pages:
            for payload in SQLI_PAYLOADS:
                q = quote(payload, safe="")
                for suffix in (f"?q={q}", f"?status={q}", f"?o={q}", f"?attempt={q}", f"?kind={q}", f"?competition__id__exact={q}", f"?e={q}"):
                    response = self.client.get(page + suffix)
                    self.assertLess(response.status_code, 500, f"{page}{suffix}")
                    self.assertIsNone(DB_ERROR.search(response.content.decode("utf-8", "replace")), f"{page}{suffix}")
        self.assertEqual(snapshot(), before)

    def test_admin_standings_and_control_forms_cannot_inject(self):
        self.client.force_login(self.boss)
        standings = f"/admin/competitions/competition/{self.competition.pk}/standings/"
        control = reverse("admin:exams_examsession_control", args=[self.session.pk])
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                self.clean(self.client.get(standings + f"?format={quote(payload, safe='')}"), payload)
                self.clean(self.client.post(control, {"action": payload, "reason": payload, "minutes": payload}), payload)
                self.clean(self.client.post(control, {"action": "extend", "reason": payload, "minutes": payload}), payload)
        self.assertEqual(ExamSession.objects.count(), 1)

    def test_signing_in_to_the_admin_with_injection_strings_fails_cleanly(self):
        for payload in SQLI_PAYLOADS:
            with self.subTest(payload=payload):
                client = Client()
                response = self.clean(client.post("/admin/login/?next=/admin/", {"username": payload, "password": payload}), payload)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("_auth_user_id", client.session)

    def test_every_table_is_still_intact(self):
        self.test_the_pin_step_never_treats_input_as_sql()
        self.test_nicknames_are_stored_as_literal_text_and_nothing_else_changes()
        with connection.cursor() as cursor:
            names = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table in ["competitions_competition", "exams_participant", "auth_user", "judging_submission", "exams_examsession"]:
            self.assertIn(table, names)
        self.assertTrue(Competition.objects.filter(pk=self.competition.pk).exists())


# ================================================================ cross-site scripting
class XssTests(SecurityTestCase):
    SCRIPT = '<script>window.__pwned=1</script><img src=x onerror=alert(1)>'

    def test_markup_in_nicknames_is_refused(self):
        before = Participant.objects.count()
        for bad in [self.SCRIPT, "<b>bold</b>", "a&b", 'x"y', "back`tick", "<svg/onload=alert(1)>"]:
            with self.subTest(bad=bad):
                self.assertEqual(Client().post(reverse("exams:join", args=[self.pin]), {"nickname": bad}).status_code, 200)
        self.assertEqual(Participant.objects.count(), before)

    def test_code_and_program_output_are_escaped_everywhere_they_are_shown(self):
        evil_output = self.SCRIPT
        self.use(FakeRunner(lambda job: {"status_id": 3, "stdout": evil_output, "stderr": "", "compile_output": "", "message": "", "time_ms": 1, "memory_kb": 1}))
        response = self.send("submit", code=self.SCRIPT)
        sub = self.finish(response)
        from exams import services as s
        s.submit_session(self.session, self.now)
        page = self.client.get(reverse("results:submission", args=[self.competition.slug, sub["id"]]))
        body = page.content.decode()
        self.assertNotIn("<script>window.__pwned", body)
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;script&gt;window.__pwned=1&lt;/script&gt;", body)
        self.client.force_login(self.boss)
        admin_body = self.client.get(f"/admin/judging/submission/{sub['id']}/change/").content.decode()
        self.assertNotIn("<script>window.__pwned", admin_body)
        self.assertIn("&lt;script&gt;", admin_body)

    def test_titles_and_descriptions_entered_by_organizers_are_escaped(self):
        self.competition.title = self.SCRIPT
        self.competition.description = self.SCRIPT
        self.competition.rules = self.SCRIPT
        self.competition.results_published_at = self.competition.start_time
        self.competition.save()
        self.q1.title = self.SCRIPT
        self.q1.save()
        for url in ["/", self.competition.get_absolute_url(), reverse("results:leaderboard", args=[self.competition.slug]),
                    reverse("exams:start", args=[self.competition.slug]), f"/join/{self.pin}/"]:
            body = self.clean(self.client.get(url), url).content.decode()
            self.assertNotIn("<script>window.__pwned", body, url)
            self.assertNotIn("<img src=x onerror", body, url)

    def test_json_endpoints_are_json_never_html(self):
        for url in [self.url("state"), self.url("questions"), self.jurl("overview"), self.jurl("history")]:
            response = self.client.get(url)
            self.assertEqual(response["Content-Type"], "application/json", url)


# ================================================================ CSRF, authentication and access control
class AccessControlTests(SecurityTestCase):
    POSTS = None

    def post_targets(self):
        slug = self.competition.slug
        return [
            reverse("exams:login"), reverse("exams:join", args=[self.pin]), reverse("exams:logout"),
            f"/competitions/{slug}/exam/start/", f"/competitions/{slug}/exam/begin/", f"/competitions/{slug}/exam/violations/",
            f"/competitions/{slug}/exam/submit/", f"/competitions/{slug}/exam/answers/{self.q1.id}/",
            f"/competitions/{slug}/exam/solutions/{self.q1.id}/run/", f"/competitions/{slug}/exam/solutions/{self.q1.id}/submit/",
        ]

    def test_every_state_changing_endpoint_rejects_requests_without_a_csrf_token(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.alice)
        for url in self.post_targets():
            with self.subTest(url=url):
                self.assertEqual(strict.post(url, {"x": "1"}).status_code, 403, url)
        strict.force_login(self.boss)
        control = reverse("admin:exams_examsession_control", args=[self.session.pk])
        self.assertEqual(strict.post(control, {"action": "force_submit", "reason": "csrf test"}).status_code, 403)
        self.assertEqual(ExamSession.objects.get().status, ExamSession.Status.IN_PROGRESS)

    def test_signed_out_visitors_cannot_use_any_exam_or_judging_endpoint(self):
        anonymous = Client()
        slug = self.competition.slug
        gets = [f"/competitions/{slug}/exam/state/", f"/competitions/{slug}/exam/questions/", f"/competitions/{slug}/exam/judging/",
                f"/competitions/{slug}/exam/submissions/", f"/competitions/{slug}/exam/submissions/1/"]
        for url in gets:
            self.assertEqual(anonymous.get(url).status_code, 401, url)
        for url in self.post_targets()[3:]:
            self.assertIn(anonymous.post(url).status_code, (401, 302), url)
        for url in [f"/competitions/{slug}/exam/", f"/competitions/{slug}/results/", f"/competitions/{slug}/results/submissions/1/"]:
            self.assertEqual(anonymous.get(url).status_code, 302, url)

    def test_participants_cannot_reach_each_others_data(self):
        self.use(FakeRunner(correct))
        mine = self.finish(self.send("submit"))
        other = Client()
        other.post(reverse("exams:join", args=[self.pin]), {"nickname": "Intruder"})
        slug = self.competition.slug
        for url in [f"/competitions/{slug}/exam/submissions/{mine['id']}/", f"/competitions/{slug}/results/submissions/{mine['id']}/"]:
            self.assertEqual(other.get(url).status_code, 404, url)
        self.assertEqual(other.get(f"/competitions/{slug}/exam/questions/").status_code, 404)      # no session of their own
        self.assertEqual(other.post(f"/competitions/{slug}/exam/answers/{self.q1.id}/", {"code": "overwrite"}).status_code, 404)
        self.assertEqual(Answer.objects.filter(code="overwrite").count(), 0)

    def test_participants_cannot_use_organizer_pages_or_controls(self):
        participant = Client()
        participant.post(reverse("exams:join", args=[self.pin]), {"nickname": "Sneaky"})
        for url in ["/admin/", "/admin/exams/examsession/", reverse("admin:exams_examsession_control", args=[self.session.pk]),
                    f"/admin/competitions/competition/{self.competition.pk}/standings/", "/admin/judging/submission/"]:
            self.assertEqual(participant.get(url).status_code, 302, url)
        self.assertEqual(participant.post(reverse("admin:exams_examsession_control", args=[self.session.pk]),
                                          {"action": "force_submit", "reason": "hack"}).status_code, 302)
        self.assertEqual(ExamSession.objects.get().status, ExamSession.Status.IN_PROGRESS)

    def test_extra_fields_cannot_make_anyone_staff_or_change_other_data(self):
        client = Client()
        client.post(reverse("exams:join", args=[self.pin]), {"nickname": "Escalator", "is_staff": "1", "is_superuser": "on", "password": "x", "user": str(self.boss.pk)})
        user = User.objects.get(participant__nickname="Escalator")
        self.assertFalse(user.is_staff or user.is_superuser)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(client.get("/admin/").status_code, 302)

    def test_participant_accounts_have_no_usable_password_and_admin_passwords_are_hashed(self):
        Client().post(reverse("exams:join", args=[self.pin]), {"nickname": "NoPassword"})
        self.assertFalse(User.objects.get(participant__nickname="NoPassword").has_usable_password())
        self.assertTrue(self.boss.password.startswith("pbkdf2_") or "$" in self.boss.password)
        self.assertNotIn("pw-S3cure-123", self.boss.password)

    def test_open_redirects_are_not_possible_when_joining(self):
        for target in ["https://evil.example/", "//evil.example/", "/admin/", "javascript:alert(1)"]:
            client = Client()
            response = client.post(reverse("exams:join", args=[self.pin]), {"nickname": f"Visitor{abs(hash(target)) % 9999}", "next": target})
            self.assertEqual(response["Location"], reverse("exams:start", args=[self.competition.slug]), target)

    def test_the_server_refuses_unknown_host_names(self):
        self.assertEqual(Client(HTTP_HOST="evil.example").get("/").status_code, 400)


# ================================================================ headers, cookies and limits
class HardeningTests(SecurityTestCase):
    def test_security_headers(self):
        for url in ["/", reverse("exams:login"), self.competition.get_absolute_url()]:
            response = Client().get(url)
            self.assertEqual(response["X-Frame-Options"], "DENY", url)
            self.assertEqual(response["X-Content-Type-Options"], "nosniff", url)
            self.assertEqual(response["Referrer-Policy"], "same-origin", url)

    def test_exam_pages_and_data_are_never_cached(self):
        for url in [self.url("exam"), self.url("state"), self.url("questions"), self.jurl("overview")]:
            self.assertIn("no-store", self.client.get(url)["Cache-Control"], url)

    def test_session_and_csrf_cookies_are_hardened(self):
        client = Client()
        client.post(reverse("exams:join", args=[self.pin]), {"nickname": "Cookie Check"})
        session_cookie = client.cookies["sessionid"]
        self.assertTrue(session_cookie["httponly"])
        self.assertEqual(session_cookie["samesite"], "Lax")
        self.assertEqual(Client().get(reverse("exams:login")).cookies["csrftoken"]["samesite"], "Lax")

    def test_oversized_requests_are_rejected_not_crashed_on(self):
        url = reverse("exams:answer", args=[self.competition.slug, self.q1.id])
        too_long = self.client.post(url, {"code": "x" * 30000})
        self.assertEqual(too_long.status_code, 413)
        self.assertFalse(Answer.objects.filter(code__startswith="xxxx").exists())
        huge = self.client.post(url, {"code": "y" * (3 * 1024 * 1024)})
        self.assertIn(huge.status_code, (400, 413))
        self.assertLess(huge.status_code, 500)

    def test_wrong_http_methods_are_refused(self):
        self.assertEqual(self.client.get(self.jurl("run", self.q1.id)).status_code, 405)
        self.assertEqual(self.client.post(self.url("state")).status_code, 405)
        self.assertEqual(self.client.delete(self.url("submit")).status_code, 405)

    def test_error_pages_do_not_reveal_internals(self):
        response = Client().get("/competitions/does-not-exist/")
        self.assertEqual(response.status_code, 404)
        self.assertIsNone(DB_ERROR.search(response.content.decode()))
        self.assertNotIn("SECRET_KEY", response.content.decode())

    def test_guessing_pins_is_rate_limited(self):
        with override_settings(JOIN_MAX_PIN_FAILURES=5):
            statuses = [Client().post(reverse("exams:login"), {"pin": "000000"}).status_code for _ in range(8)]
        self.assertEqual(statuses[-1], 429)

    def test_code_submission_is_rate_limited(self):
        with override_settings(JUDGE_MIN_SECONDS_BETWEEN_SUBMISSIONS=30):
            first = self.send("run")
            self.finish(first)
            self.assertEqual(self.send("run").status_code, 429)

    def test_the_runner_credential_never_appears_in_responses_or_errors(self):
        with override_settings(JUDGE0_AUTH_TOKEN="TOP-SECRET-TOKEN-123"):
            from judging.runner import Judge0Client, RunnerUnavailable
            client = Judge0Client("http://127.0.0.1:9", token="TOP-SECRET-TOKEN-123", timeout=1)
            with self.assertRaises(RunnerUnavailable) as ctx:
                client.about()
            self.assertNotIn("TOP-SECRET-TOKEN-123", str(ctx.exception))


# ================================================================ configuration safety
import os
import subprocess
import sys


class ConfigurationSafetyTests(SecurityTestCase):
    """Run Django's own checks in a separate process with different environment variables."""

    def manage(self, *args, **env):
        full = {**os.environ, "PYTHONPATH": str(ROOT), **env}
        for key in ("DJANGO_SECRET_KEY", "DJANGO_DEBUG"):
            if key not in env:
                full.pop(key, None)
        return subprocess.run([sys.executable, "manage.py", *args], cwd=ROOT, env=full, capture_output=True, text=True, timeout=120)

    def test_production_mode_refuses_the_public_development_key(self):
        result = self.manage("check", DJANGO_DEBUG="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY", result.stderr)

    def test_production_mode_with_a_real_key_passes_the_deployment_check_except_for_known_extras(self):
        result = self.manage("check", "--deploy", DJANGO_DEBUG="0", DJANGO_SECRET_KEY="x" * 60 + "q7#Zk!")
        self.assertEqual(result.returncode, 0, result.stderr)
        for fixed in ("W008", "W012", "W016", "W018", "W009"):
            self.assertNotIn(f"security.{fixed}", result.stderr + result.stdout)

    def test_development_defaults_still_work_without_any_environment(self):
        self.assertEqual(self.manage("check").returncode, 0)

    def test_hosts_come_from_the_environment(self):
        result = self.manage("shell", "-c", "from django.conf import settings; print(settings.ALLOWED_HOSTS)", DJANGO_ALLOWED_HOSTS="arena.example, www.arena.example")
        self.assertIn("'arena.example', 'www.arena.example'", result.stdout)

    def test_the_runner_client_refuses_non_web_addresses(self):
        from judging.runner import Judge0Client
        for bad in ["file:///etc/passwd", "ftp://example.com", "gopher://x", "/etc/passwd", "javascript:alert(1)", ""]:
            with self.subTest(address=bad):
                with self.assertRaises(ValueError):
                    Judge0Client(bad)
        Judge0Client("http://localhost:2358")
        Judge0Client("https://judge.example")
