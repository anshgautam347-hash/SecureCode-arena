"""Production hardening regression tests: CSP, Stage 6 permissions, healthz, DB URL, concurrency."""
from datetime import timedelta

from django.contrib.admin.sites import site as admin_site
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse

from exams import services as exam_services
from exams.models import AdminAction, ExamSession
from judging import runner
from judging.tests import FakeRunner, JudgeTestCase, correct
from securecode_arena.settings import _database_from_env

User = get_user_model()


class ContentSecurityPolicyTests(JudgeTestCase):
    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_superuser("boss", "boss@example.com", "pw-S3cure-123")

    def test_public_and_exam_pages_have_strict_csp_without_unsafe_inline(self):
        self.competition.results_published_at = self.competition.start_time
        self.competition.save()
        for url in ["/", reverse("exams:login"), self.url("exam"), reverse("results:leaderboard", args=[self.competition.slug])]:
            response = self.client.get(url)
            csp = response.get("Content-Security-Policy", "")
            self.assertIn("script-src 'self'", csp, url)
            self.assertNotIn("'unsafe-inline'", csp, url)
            self.assertIn("frame-ancestors 'none'", csp, url)

    def test_admin_pages_receive_scoped_admin_csp(self):
        self.client.force_login(self.boss)
        response = self.client.get("/admin/")
        csp = response.get("Content-Security-Policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("script-src 'self' 'unsafe-inline'", csp)

    def test_leaderboard_title_has_no_script_tag_and_uses_data_auto_reload(self):
        self.competition.results_published_at = self.competition.start_time
        self.competition.save()
        response = Client().get(reverse("results:leaderboard", args=[self.competition.slug]))
        body = response.content.decode("utf-8")
        self.assertNotIn("<title>Leaderboard: " + self.competition.title + " — SecureCode Arena<script>", body)
        self.assertIn('data-auto-reload="30000"', body)


class Stage6HardeningTests(JudgeTestCase):
    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_superuser("boss", "boss@example.com", "pw-S3cure-123")
        self.viewer = User.objects.create_user("viewer", "viewer@example.com", "pw-S3cure-123", is_staff=True)
        view_perm = Permission.objects.get(codename="view_examsession")
        self.viewer.user_permissions.add(view_perm)

    def test_admin_action_audit_log_cannot_be_deleted_in_admin(self):
        model_admin = admin_site._registry[AdminAction]
        rf = RequestFactory()
        req = rf.get("/admin/exams/adminaction/")
        req.user = self.boss
        self.assertFalse(model_admin.has_add_permission(req))
        self.assertFalse(model_admin.has_change_permission(req))
        self.assertFalse(model_admin.has_delete_permission(req))

    def test_view_only_staff_cannot_run_mutating_session_actions(self):
        self.client.force_login(self.viewer)
        control_url = reverse("admin:exams_examsession_control", args=[self.session.pk])
        self.assertEqual(self.client.get(control_url).status_code, 200)
        self.assertEqual(
            self.client.post(control_url, {"action": "force_submit", "reason": "unauthorized"}).status_code,
            403,
        )
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, ExamSession.Status.IN_PROGRESS)


class HealthAndConfigTests(JudgeTestCase):
    def test_healthz_returns_ok_and_no_cache(self):
        response = Client().get("/healthz/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "database": "ok"})
        self.assertIn("no-store", response.get("Cache-Control", ""))

    def test_judge0_client_rejects_empty_netloc(self):
        for bad in ["http://", "https://", "http:///submissions"]:
            with self.subTest(url=bad):
                with self.assertRaises(ValueError):
                    runner.Judge0Client(bad)

    def test_database_url_parses_postgres_with_sslmode(self):
        with override_settings():
            import os
            old = os.environ.get("DATABASE_URL")
            try:
                os.environ["DATABASE_URL"] = "postgresql://arena:s3cret@db.example.com:5432/arena_db?sslmode=require"
                cfg = _database_from_env()
                self.assertEqual(cfg["ENGINE"], "django.db.backends.postgresql")
                self.assertEqual(cfg["NAME"], "arena_db")
                self.assertEqual(cfg["USER"], "arena")
                self.assertEqual(cfg["HOST"], "db.example.com")
                self.assertEqual(cfg["PORT"], "5432")
                self.assertEqual(cfg["OPTIONS"], {"sslmode": "require"})
            finally:
                if old is None:
                    os.environ.pop("DATABASE_URL", None)
                else:
                    os.environ["DATABASE_URL"] = old

    def test_pin_rate_limit_respects_x_forwarded_for_when_enabled(self):
        cache.clear()
        with override_settings(TRUST_X_FORWARDED_FOR=True, JOIN_MAX_PIN_FAILURES=2):
            c = Client()
            self.assertEqual(c.post(reverse("exams:login"), {"pin": "000000"}, HTTP_X_FORWARDED_FOR="203.0.113.10").status_code, 200)
            self.assertEqual(c.post(reverse("exams:login"), {"pin": "000000"}, HTTP_X_FORWARDED_FOR="203.0.113.10").status_code, 200)
            self.assertEqual(c.post(reverse("exams:login"), {"pin": "000000"}, HTTP_X_FORWARDED_FOR="203.0.113.10").status_code, 429)
            # Different forwarded IP is not blocked
            self.assertEqual(c.post(reverse("exams:login"), {"pin": "000000"}, HTTP_X_FORWARDED_FOR="203.0.113.11").status_code, 200)



    def test_static_url_is_root_relative_on_nested_pages(self):
        from django.conf import settings
        self.assertEqual(settings.STATIC_URL, "/static/")
        for url in [self.competition.get_absolute_url(), self.url("exam")]:
            body = self.client.get(url).content.decode("utf-8")
            self.assertIn('"/static/competitions/styles.css"', body, url)

    def test_healthz_exempt_from_ssl_redirect(self):
        with override_settings(SECURE_SSL_REDIRECT=True, SECURE_REDIRECT_EXEMPT=[r"^healthz/$"]):
            response = Client().get("/healthz/")
            self.assertEqual(response.status_code, 200)


class ExamReliabilityTests(JudgeTestCase):
    def test_begin_and_submit_are_idempotent(self):
        self.use(FakeRunner(correct))
        exam_services.begin_session(self.session, self.now + timedelta(seconds=5))
        self.assertEqual(self.session.status, ExamSession.Status.IN_PROGRESS)
        exam_services.submit_session(self.session, self.now + timedelta(seconds=10))
        self.assertEqual(self.session.status, ExamSession.Status.SUBMITTED)
        ended_at = self.session.ended_at
        exam_services.submit_session(self.session, self.now + timedelta(seconds=20))
        self.assertEqual(self.session.ended_at, ended_at)
