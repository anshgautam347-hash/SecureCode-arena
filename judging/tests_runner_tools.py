"""Tests for the runner tooling: memory-limit verdict, language discovery, smoke test, deployment files.
No test here executes any code; Judge0 is always replaced by a scripted double (see judging/tests.py)."""
import socket
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock
import urllib.error

from django.core.management import call_command

from . import language_sync, runner, services
from .language_sync import SMOKE_PROGRAMS
from .models import Language, Submission
from .runner import Judge0Client, RunnerUnavailable
from .tests import FakeRunner, JudgeTestCase, correct, outcome

ROOT = Path(__file__).resolve().parent.parent

RUNNER_LANGUAGES = [
    {"id": 70, "name": "Python (2.7.17)"}, {"id": 71, "name": "Python (3.8.1)"}, {"id": 92, "name": "Python (3.11.2)"},
    {"id": 100, "name": "Python (3.12.5)"}, {"id": 91, "name": "Java (JDK 17.0.6)"}, {"id": 62, "name": "Java (OpenJDK 13.0.1)"},
    {"id": 50, "name": "C (GCC 9.2.0)"}, {"id": 75, "name": "C (Clang 7.0.1)"}, {"id": 103, "name": "C (GCC 14.1.0)"},
    {"id": 54, "name": "C++ (GCC 9.2.0)"}, {"id": 105, "name": "C++ (GCC 14.1.0)"}, {"id": 63, "name": "JavaScript (Node.js 12.14.0)"},
    {"id": 93, "name": "JavaScript (Node.js 18.15.0)"}, {"id": 43, "name": "Plain Text"},
]


# ================================================================ memory limit verdict
class MemoryLimitTests(JudgeTestCase):
    def run_with(self, responder):
        self.use(FakeRunner(responder))
        return self.finish(self.send("submit"))

    def test_an_out_of_memory_message_is_a_memory_limit_verdict(self):
        for stderr in ["Exception in thread main java.lang.OutOfMemoryError: Java heap space", "terminate called after throwing std::bad_alloc",
                       "MemoryError", "FATAL ERROR: JavaScript heap out of memory"]:
            with self.subTest(stderr=stderr):
                self.session.submissions.all().delete()
                data = self.run_with(lambda job: outcome(status_id=11, stderr=stderr, memory_kb=5000))
                self.assertEqual((data["verdict"], data["verdict_label"]), ("memory_limit", "Memory limit exceeded"))
                self.assertEqual(Submission.objects.get().score, Decimal("0.00"))

    def test_memory_at_the_configured_cap_is_a_memory_limit_verdict(self):
        limit_kb = self.q1.memory_limit_mb * 1024
        data = self.run_with(lambda job: outcome(status_id=11, stderr="Segmentation fault", memory_kb=limit_kb))
        self.assertEqual(data["verdict"], "memory_limit")

    def test_an_ordinary_crash_stays_a_runtime_error(self):
        data = self.run_with(lambda job: outcome(status_id=11, stderr="Traceback ... ZeroDivisionError", memory_kb=4000))
        self.assertEqual(data["verdict"], "runtime_error")

    def test_the_heuristic_function(self):
        self.assertTrue(services.looks_like_memory_limit({"stderr": "OutOfMemoryError"}, 131072))
        self.assertTrue(services.looks_like_memory_limit({"memory_kb": 130000}, 131072))
        self.assertFalse(services.looks_like_memory_limit({"memory_kb": 50000, "stderr": "boom"}, 131072))
        self.assertFalse(services.looks_like_memory_limit({}, None))

    def test_every_verdict_the_platform_reports_has_a_label(self):
        labels = dict(Submission.Verdict.choices)
        self.assertEqual(set(labels), {"accepted", "wrong_answer", "time_limit", "memory_limit", "runtime_error", "compile_error"})
        self.assertIn("runner_unavailable", dict(Submission.Status.choices))

    def test_all_seven_outcomes_are_produced_by_the_evaluator(self):
        seen = {}
        cases = {
            "accepted": correct,
            "wrong_answer": lambda job: outcome("nope"),
            "runtime_error": lambda job: outcome(status_id=11, stderr="Traceback"),
            "time_limit": lambda job: outcome(status_id=5),
            "compile_error": lambda job: outcome(status_id=6, compile_output="error: expected ';'"),
            "memory_limit": lambda job: outcome(status_id=11, stderr="MemoryError"),
        }
        for expected, responder in cases.items():
            self.session.submissions.all().delete()
            seen[expected] = self.run_with(responder)["verdict"]
        self.assertEqual(seen, {name: name for name in cases})
        self.session.submissions.all().delete()
        with mock.patch("judging.runner.get_client", return_value=None):                                  # no runner configured
            self.assertEqual(self.send("submit").json()["submission"]["status"], "runner_unavailable")


# ================================================================ never double-score
class NoDuplicateScoringTests(JudgeTestCase):
    def test_collecting_results_again_cannot_change_or_repeat_the_score(self):
        fake = self.use(FakeRunner(correct))
        data = self.finish(self.send("submit"))
        submission = Submission.objects.get()
        score, finished = submission.score, submission.finished_at
        fake.scripted = {token: outcome("changed after the fact") for token in fake.scripted}     # the runner "changes its mind"
        for _ in range(3):
            services.refresh_submission(submission, client=fake)
        submission.refresh_from_db()
        self.assertEqual((submission.score, submission.finished_at, submission.verdict), (score, finished, "accepted"))
        self.assertEqual(Submission.objects.count(), 1)

    def test_resubmitting_the_same_code_raises_attempts_not_the_score(self):
        from exams import services as exam_services
        self.use(FakeRunner(correct))
        for _ in range(3):
            self.finish(self.send("submit"))
        scores = list(Submission.objects.values_list("score", flat=True))
        self.assertEqual(scores, [Decimal("10.00")] * 3)
        from results.services import build_standings
        rows, _ = build_standings(self.competition)
        self.assertEqual(rows[0]["total"], Decimal("10.00"))            # the best score, never the sum
        self.assertEqual(rows[0]["attempts"], 3)


# ================================================================ language discovery
class LanguageSyncTests(JudgeTestCase):
    def test_picks_the_newest_matching_version_of_each_family(self):
        chosen = language_sync.pick_languages(RUNNER_LANGUAGES)
        self.assertEqual(chosen["python"], (100, "Python (3.12.5)"))        # not Python 2.7, not 3.8.1
        self.assertEqual(chosen["java"], (62, "Java (OpenJDK 13.0.1)"))      # not "Java (JDK ...)"
        self.assertEqual(chosen["c"], (103, "C (GCC 14.1.0)"))               # GCC, not Clang
        self.assertEqual(chosen["cpp"], (105, "C++ (GCC 14.1.0)"))
        self.assertEqual(chosen["javascript"], (93, "JavaScript (Node.js 18.15.0)"))
        self.assertEqual(set(chosen), {"python", "java", "c", "cpp", "javascript"})

    def test_versions_compare_as_numbers_not_text(self):
        chosen = language_sync.pick_languages([{"id": 1, "name": "Python (3.9.0)"}, {"id": 2, "name": "Python (3.10.1)"}])
        self.assertEqual(chosen["python"][0], 2)

    def test_missing_families_are_simply_omitted_and_junk_is_ignored(self):
        self.assertEqual(language_sync.pick_languages([]), {})
        self.assertEqual(language_sync.pick_languages([{"id": 5, "name": "Brainf*ck"}, "junk", {"name": "no id"}, None]), {})

    def run_sync(self, *args, client):
        out = StringIO()
        with mock.patch("judging.runner.get_client", return_value=client):
            call_command("sync_languages", *args, stdout=out)
        return out.getvalue()

    class Client:
        base_url, token = "http://x", ""
        def __init__(self, languages): self._languages = languages
        def languages(self): return self._languages

    def test_the_default_is_a_plan_that_changes_nothing(self):
        text = self.run_sync(client=self.Client(RUNNER_LANGUAGES))
        self.assertIn("Python 3: set to id 100", text)
        self.assertIn("only a plan", text)
        self.assertEqual(Language.objects.get(slug="python").judge0_language_id, 71)
        self.assertFalse(Language.objects.filter(slug="java").exists())

    def test_apply_updates_existing_languages_and_creates_missing_ones(self):
        text = self.run_sync("--apply", client=self.Client(RUNNER_LANGUAGES))
        self.assertIn("Saved 5 change(s)", text)
        self.assertEqual(Language.objects.get(slug="python").judge0_language_id, 100)
        java = Language.objects.get(slug="java")
        self.assertEqual((java.judge0_language_id, java.editor_mode), (62, "text/x-java"))
        self.assertIn("public class Main", java.starter_code)
        self.assertEqual(Language.objects.get(slug="python").name, "Python 3")        # the admin's naming is kept
        again = self.run_sync("--apply", client=self.Client(RUNNER_LANGUAGES))
        self.assertIn("Nothing to change", again)

    def test_reports_languages_the_runner_does_not_offer(self):
        text = self.run_sync(client=self.Client([{"id": 71, "name": "Python (3.8.1)"}]))
        self.assertIn("offers no matching language", text)

    def test_clear_messages_when_the_runner_is_missing_or_down(self):
        out = StringIO()
        call_command("sync_languages", stdout=out)
        self.assertIn("No runner configured", out.getvalue())

        class Down:
            def languages(self): raise RunnerUnavailable("The code runner could not be reached.")
        self.assertIn("could not be reached", self.run_sync(client=Down()))


# ================================================================ smoke test
class SmokeClient(FakeRunner):
    base_url, token = "http://smoke", "tok"

    def about(self): return {"version": "1.13.1"}
    def languages(self): return RUNNER_LANGUAGES


class SmokeTestCommandTests(JudgeTestCase):
    def setUp(self):
        super().setUp()
        for position, (name, slug, judge_id) in enumerate([("Java", "java", 62), ("C", "c", 50), ("C++", "cpp", 54), ("JavaScript", "javascript", 63)], 1):
            Language.objects.create(name=name, slug=slug, judge0_language_id=judge_id, position=position)

    def run_smoke(self, responder):
        fake = SmokeClient(responder)
        out = StringIO()
        with mock.patch("judging.runner.get_client", return_value=fake):
            call_command("check_runner", "--smoke", stdout=out)
        return fake, out.getvalue()

    def test_every_language_passing(self):
        fake, text = self.run_smoke(lambda job: outcome("ok\n"))
        self.assertEqual(text.count("PASS"), 5)
        self.assertIn("All languages work", text)

    def test_only_our_own_fixed_programs_are_sent(self):
        fake, _ = self.run_smoke(lambda job: outcome("ok\n"))
        sent = {job["source_code"] for job in fake.jobs}
        self.assertEqual(sent, set(SMOKE_PROGRAMS.values()))
        self.assertTrue(all(job["stdin"] == "" and job["cpu_time_limit"] == 5.0 for job in fake.jobs))

    def test_a_broken_language_is_reported_with_its_reason(self):
        def responder(job):
            if job["language_id"] == 62:
                return outcome(status_id=6, compile_output="Main.java: error: class not found")
            return outcome("ok\n")
        _, text = self.run_smoke(responder)
        self.assertIn("FAIL  Java", text)
        self.assertIn("class not found", text)
        self.assertEqual(text.count("PASS"), 4)
        self.assertIn("1 language(s) failed", text)

    def test_wrong_output_counts_as_a_failure_even_if_it_ran(self):
        _, text = self.run_smoke(lambda job: outcome("something else\n"))
        self.assertEqual(text.count("FAIL"), 5)

    def test_sandbox_errors_everywhere_are_reported(self):
        _, text = self.run_smoke(lambda job: outcome(status_id=13, message="isolate: cannot start"))
        self.assertEqual(text.count("FAIL"), 5)
        self.assertIn("README troubleshooting", text)

    def test_without_the_flag_nothing_is_run(self):
        fake = SmokeClient()
        out = StringIO()
        with mock.patch("judging.runner.get_client", return_value=fake):
            call_command("check_runner", stdout=out)
        self.assertEqual(fake.jobs, [])
        self.assertIn("Add --smoke", out.getvalue())


# ================================================================ errors the participant can understand
class RunnerErrorMessageTests(JudgeTestCase):
    def test_a_slow_runner_is_reported_as_a_timeout(self):
        client = Judge0Client("http://slow.example", timeout=1)
        with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            with self.assertRaises(RunnerUnavailable) as ctx:
                client.about()
        self.assertIn("did not answer in time", str(ctx.exception))
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError(socket.timeout("timed out"))):
            with self.assertRaises(RunnerUnavailable) as ctx:
                client.about()
        self.assertIn("did not answer in time", str(ctx.exception))

    def test_a_timeout_while_submitting_is_shown_as_unavailable_and_never_scored(self):
        self.use(FakeRunner(fail_submit=RunnerUnavailable("The code runner did not answer in time.")))
        data = self.send("submit").json()["submission"]
        self.assertEqual((data["status"], data["cases"]), ("runner_unavailable", []))
        self.assertIn("not available", data["message"])
        self.assertIsNone(Submission.objects.get().score)


# ================================================================ the deployment files
class DeploymentFileTests(JudgeTestCase):
    def test_compose_file_is_locked_down_and_pinned(self):
        compose = (ROOT / "deploy/judge0/docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("judge0/judge0:1.13.1", compose)                 # pinned, not :latest
        self.assertNotIn(":latest", compose)
        self.assertIn('"127.0.0.1:2358:2358"', compose)                 # not exposed to the network
        self.assertNotIn('"2358:2358"', compose)
        for service in ("server:", "worker:", "db:", "redis:"):
            self.assertIn(service, compose)
        self.assertIn("./judge0.conf:/judge0.conf:ro", compose)

    def test_config_template_has_placeholders_not_secrets(self):
        conf = (ROOT / "deploy/judge0/judge0.conf.example").read_text(encoding="utf-8")
        for key in ("AUTHN_HEADER=X-Auth-Token", "AUTHN_TOKEN=CHANGE_ME", "REDIS_PASSWORD=CHANGE_ME", "POSTGRES_PASSWORD=CHANGE_ME", "MAX_MEMORY_LIMIT"):
            self.assertIn(key, conf)
        self.assertEqual(sum(1 for line in conf.splitlines() if line.endswith("=CHANGE_ME") or "=CHANGE_ME_" in line), 3)

    def test_the_real_config_cannot_be_committed(self):
        self.assertIn("deploy/judge0/judge0.conf", (ROOT / ".gitignore").read_text(encoding="utf-8"))
        self.assertFalse((ROOT / "deploy/judge0/judge0.conf").exists())

    def test_the_guide_covers_setup_security_and_troubleshooting(self):
        guide = (ROOT / "deploy/judge0/README.md").read_text(encoding="utf-8")
        for text in ["docker compose up -d", "sync_languages", "check_runner --smoke", "Security", "Troubleshooting", "cgroup"]:
            self.assertIn(text, guide)
