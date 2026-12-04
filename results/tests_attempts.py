"""Leaderboard behaviour with fresh attempts: only the valid (current) attempt counts, no duplicates."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse

from exams import controls, services
from exams.models import ExamSession

from .services import build_standings
from .tests import ResultsTestCase


class LeaderboardAttemptTests(ResultsTestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        self.boss = get_user_model().objects.create_superuser("boss", "b@example.com", "pw-S3cure-123")

    def rows(self):
        rows, _ = build_standings(self.competition)
        return {r["username"]: r for r in rows}, rows

    def test_a_superseded_attempt_never_counts_and_there_is_one_row_per_participant(self):
        self.sub(self.alice, self.q1, "9", 10)
        self.sub(self.bob, self.q1, "5", 10)
        new = controls.grant_fresh_attempt(self.session, self.boss, "Crash", self.start_time + timedelta(minutes=30))
        # The fresh attempt has not begun yet: alice is not listed, and her old 9 points are not counted.
        by_name, rows = self.rows()
        self.assertEqual([r["username"] for r in rows], ["bob"])
        # She begins again and scores less: only the new attempt counts.
        services.begin_session(new, self.start_time + timedelta(minutes=31))
        from judging.models import Submission
        Submission.objects.create(
            session=new, question=self.q1, language=self.python, source_code="x", kind="submit", status="completed",
            verdict="accepted", created_at=new.started_at + timedelta(minutes=5), passed_count=1, total_count=1,
            passed_weight=1, total_weight=1, score=Decimal("4"))
        by_name, rows = self.rows()
        self.assertEqual([r["username"] for r in rows], ["bob", "alice"])           # exactly one row each
        self.assertEqual(by_name["alice"]["total"], Decimal("4"))
        self.assertEqual(by_name["alice"]["attempts"], 1)
        self.assertEqual((by_name["bob"]["rank"], by_name["alice"]["rank"]), (1, 2))

    def test_the_old_attempts_submissions_are_kept_but_not_ranked(self):
        from judging.models import Submission
        self.sub(self.alice, self.q1, "9", 10)
        controls.grant_fresh_attempt(self.session, self.boss, "Crash", self.start_time + timedelta(minutes=30))
        self.assertEqual(Submission.objects.count(), 1)
        self.assertEqual(self.rows()[1], [])

    def test_exclusion_is_honoured_and_a_fresh_attempt_starts_included(self):
        self.sub(self.alice, self.q1, "9", 10)
        controls.set_leaderboard_excluded(self.session, self.boss, True, "Reviewed: collusion")
        self.assertIsNone(self.rows()[0]["alice"]["rank"])
        new = controls.grant_fresh_attempt(self.session, self.boss, "Second chance after appeal")
        self.assertFalse(new.leaderboard_excluded)

    def test_a_participants_results_page_shows_only_the_current_attempt(self):
        self.sub(self.alice, self.q1, "9", 10)
        controls.grant_fresh_attempt(self.session, self.boss, "Crash")
        self.client.force_login(self.alice)
        page = self.client.get(reverse("results:mine", args=[self.competition.slug]))
        # the new attempt is still pending, so the participant is sent to take it
        self.assertEqual(page.status_code, 302)

    def test_the_admin_standings_page_lists_replaced_attempts_separately(self):
        self.sub(self.alice, self.q1, "9", 10)
        controls.grant_fresh_attempt(self.session, self.boss, "Crash")
        self.client.force_login(self.boss)
        page = self.client.get(f"/admin/competitions/competition/{self.competition.pk}/standings/")
        self.assertContains(page, "Replaced attempts")
        self.assertContains(page, "Crash")
