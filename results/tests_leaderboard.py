"""Leaderboard columns, final/provisional labelling and refresh behaviour."""
from decimal import Decimal
from datetime import timedelta

from django.urls import reverse

from competitions.models import Competition

from .services import build_standings
from .tests import ResultsTestCase


class LeaderboardColumnsTests(ResultsTestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        self.boss = get_user_model().objects.create_superuser("boss", "b@example.com", "pw-S3cure-123")
        self.url_ = reverse("results:leaderboard", args=[self.competition.slug])

    def full_marks_sub(self, user, question, minutes):
        sub = self.sub(user, question, str(question.marks), minutes)
        return sub

    def test_solved_counts_questions_whose_best_submission_passed_every_test(self):
        self.full_marks_sub(self.alice, self.q1, 5)                    # solved (all tests passed)
        self.sub(self.alice, self.q2, "4", 8)                          # partial: 1 of 1 test row says passed, so make it partial below
        partial = self.sub(self.bob, self.q1, "4", 5)
        partial.passed_count, partial.total_count = 3, 5
        partial.save()
        rows, _ = build_standings(self.competition)
        by_name = {r["username"]: r for r in rows}
        self.assertEqual(by_name["alice"]["solved"], 2)
        self.assertEqual(by_name["bob"]["solved"], 0)

    def test_the_public_board_shows_nickname_rank_total_solved_time_and_submissions(self):
        self.full_marks_sub(self.alice, self.q1, 5)
        self.sub(self.alice, self.q2, "3", 9)
        self.publish()
        page = self.client.get(self.url_)
        for header in ["Rank", "Nickname", "Total", "Solved", "Time to final score", "Submissions"]:
            self.assertContains(page, header)
        row = page.context["rows"][0]
        self.assertEqual((row["rank"], row["username"], row["total"], row["solved"], row["attempts"]), (1, "alice", Decimal("13"), 2, 2))
        self.assertContains(page, "2/2")
        self.assertContains(page, "9m 00s")

    def test_final_results_are_labelled_once_the_competition_has_ended(self):
        self.full_marks_sub(self.alice, self.q1, 5)
        self.publish()
        provisional = self.client.get(self.url_)
        self.assertContains(provisional, "PROVISIONAL")
        self.assertContains(provisional, "window.location.reload")          # live board refreshes itself
        self.competition.status = Competition.Status.COMPLETED
        self.competition.save()
        final = self.client.get(self.url_)
        self.assertContains(final, "FINAL RESULTS")
        self.assertNotContains(final, "PROVISIONAL")
        self.assertNotContains(final, "window.location.reload")             # nothing left to update

    def test_rankings_follow_new_submissions_without_any_manual_step(self):
        self.full_marks_sub(self.alice, self.q1, 5)
        self.sub(self.bob, self.q1, "4", 6)
        self.publish()
        self.assertEqual([r["username"] for r in self.client.get(self.url_).context["rows"]], ["alice", "bob"])
        self.full_marks_sub(self.bob, self.q1, 7)
        self.full_marks_sub(self.bob, self.q2, 8)
        self.assertEqual([r["username"] for r in self.client.get(self.url_).context["rows"]], ["bob", "alice"])

    def test_the_board_is_specific_to_its_competition(self):
        other = Competition.objects.create(title="Other", slug="other", description="d", start_time=self.competition.start_time,
                                           end_time=self.competition.end_time, status=Competition.Status.COMPLETED,
                                           results_published_at=self.competition.start_time)
        self.full_marks_sub(self.alice, self.q1, 5)
        self.publish()
        self.client.logout()       # the page header shows the signed-in viewer's name
        page = self.client.get(reverse("results:leaderboard", args=[other.slug]))
        self.assertEqual(page.context["rows"], [])
        self.assertNotContains(page, "alice")

    def test_no_participant_appears_twice(self):
        for minutes in (5, 6, 7):
            self.full_marks_sub(self.alice, self.q1, minutes)
        self.publish()
        names = [r["username"] for r in self.client.get(self.url_).context["rows"]]
        self.assertEqual(names, ["alice"])

    def test_csv_and_admin_standings_include_the_solved_column(self):
        self.full_marks_sub(self.alice, self.q1, 5)
        self.client.force_login(self.boss)
        page = f"/admin/competitions/competition/{self.competition.pk}/standings/"
        header = self.client.get(page + "?format=csv").content.decode().splitlines()[0]
        self.assertIn("Total solved", header)
        self.assertContains(self.client.get(page), "Solved")
