"""Tests for the administrator exam controls: fresh attempt, extend, pause/resume, force-submit, exclusion."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from competitions.models import Competition
from judging.models import Submission
from judging.tests import FakeRunner, JudgeTestCase, correct, outcome

from . import controls, services
from .models import AdminAction, Answer, ExamSession, Violation
from .services import ExamError

User = get_user_model()
S = ExamSession.Status


class ControlTestCase(JudgeTestCase):
    """Alice (self.session) has begun the exam. `self.boss` is the administrator."""

    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_superuser("boss", "boss@example.com", "pw-S3cure-123")

    def state(self, when=None):
        if when is None:
            return self.client.get(self.url("state")).json()
        with at_(when):
            return self.client.get(self.url("state")).json()


def at_(moment):
    from exams.tests import at
    return at(moment)


# ================================================================ fresh attempt
class FreshAttemptTests(ControlTestCase):
    def grant(self, reason="Laptop crashed during the exam", when=None):
        return controls.grant_fresh_attempt(self.session, self.boss, reason, when or self.now + timedelta(minutes=10))

    def test_a_reason_is_mandatory(self):
        for bad in ["", "   ", "ab", None]:
            with self.subTest(reason=bad):
                with self.assertRaises(ExamError) as ctx:
                    controls.grant_fresh_attempt(self.session, self.boss, bad)
                self.assertEqual(ctx.exception.code, "reason_required")
        self.assertEqual(ExamSession.objects.count(), 1)
        self.assertFalse(AdminAction.objects.exists())
        with self.assertRaises(ExamError):
            controls.grant_fresh_attempt(self.session, self.boss, "x" * 501)

    def test_the_previous_attempt_and_all_its_data_are_preserved(self):
        services.save_answer(self.session, self.q1.id, "OLD-CODE", self.now)
        services.record_violation(self.session, "tab_hidden", "x", self.now + timedelta(seconds=30))
        self.use(FakeRunner(correct))
        self.finish(self.send("submit", code="old submission"))
        old_pk, submissions = self.session.pk, Submission.objects.count()

        new = self.grant()

        old = ExamSession.objects.get(pk=old_pk)
        self.assertEqual(old.answers.get().code, "OLD-CODE")
        self.assertEqual(old.violations.count(), 1)
        self.assertEqual(old.submissions.count(), submissions)
        self.assertEqual(Submission.objects.count(), submissions)       # nothing deleted
        self.assertIsNotNone(old.superseded_at)
        self.assertEqual((old.status, old.end_reason), (S.EXPIRED, "superseded_by_admin"))   # it was still running
        self.assertEqual(new.answers.count(), 0)
        self.assertEqual(new.violations.count(), 0)

    def test_a_finished_attempt_keeps_its_original_outcome(self):
        services.submit_session(self.session, self.now)
        self.grant()
        old = ExamSession.objects.get(pk=self.session.pk)
        self.assertEqual((old.status, old.end_reason), (S.SUBMITTED, "submitted_by_participant"))
        self.assertIsNotNone(old.superseded_at)

    def test_the_new_attempt_is_linked_and_records_who_why_and_when(self):
        when = self.now + timedelta(minutes=10)
        new = self.grant("Power cut at the venue", when)
        new.refresh_from_db()
        self.assertEqual((new.user, new.competition, new.attempt_number), (self.alice, self.competition, 2))
        self.assertEqual(new.restart_of_id, self.session.pk)
        self.assertEqual(new.authorized_by, self.boss)
        self.assertEqual(new.authorized_at, when)
        self.assertEqual(new.authorization_reason, "Power cut at the venue")
        self.assertEqual(new.status, S.PENDING)
        self.assertIsNone(new.superseded_at)
        entries = AdminAction.objects.filter(kind=AdminAction.Kind.FRESH_ATTEMPT)
        self.assertEqual(entries.count(), 2)                              # one on each attempt
        self.assertEqual({e.actor_name for e in entries}, {"boss"})
        self.assertTrue(all(e.reason == "Power cut at the venue" for e in entries))

    def test_the_timer_is_reset_to_the_full_duration_when_the_new_attempt_begins(self):
        used = self.now + timedelta(minutes=50)                           # the old attempt had almost run out
        new = self.grant("Browser froze", used)
        self.assertIsNone(new.deadline)
        later = used + timedelta(minutes=2)
        services.begin_session(new, later)
        new.refresh_from_db()
        self.assertEqual(new.deadline, later + timedelta(minutes=self.competition.duration_minutes))

    def test_only_one_attempt_is_ever_current(self):
        new = self.grant()
        self.assertEqual(ExamSession.objects.filter(user=self.alice, competition=self.competition, superseded_at__isnull=True).count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ExamSession.objects.create(user=self.alice, competition=self.competition, attempt_number=3)
        with self.assertRaises(ExamError) as ctx:                         # the replaced attempt cannot be replaced again
            controls.grant_fresh_attempt(self.session, self.boss, "again?")
        self.assertEqual(ctx.exception.code, "superseded")
        newer = controls.grant_fresh_attempt(new, self.boss, "Second problem", self.now + timedelta(minutes=20))
        self.assertEqual(newer.attempt_number, 3)

    def test_a_finished_participant_can_take_the_fresh_attempt(self):
        services.submit_session(self.session, self.now)
        self.assertEqual(services.check_eligibility(self.alice, self.competition, self.now).code, "already_attempted")
        self.grant()
        self.assertTrue(services.check_eligibility(self.alice, self.competition, self.now + timedelta(minutes=10)).ok)

    def test_the_participant_must_accept_the_notice_again_then_starts_with_a_blank_editor(self):
        services.save_answer(self.session, self.q1.id, "OLD-CODE", self.now)
        self.grant("Crash", timezone.now())
        page = self.client.get(self.url("exam"))
        self.assertRedirects(page, self.url("start"), fetch_redirect_response=False)       # consent first
        self.assertContains(self.client.get(self.url("start")), "Monitoring notice")
        self.client.post(self.url("start"), {"accept": "on"})
        self.assertEqual(ExamSession.objects.get(attempt_number=2).consented_at is not None, True)
        self.assertEqual(self.client.get(self.url("exam")).status_code, 200)
        self.assertEqual(self.client.post(self.url("begin"), {"fullscreen": "1"}).status_code, 200)
        questions = self.client.get(self.url("questions")).json()["questions"]
        self.assertEqual(questions[0]["code"], "")                         # a fresh editor
        self.assertEqual(ExamSession.objects.get(attempt_number=1).answers.get().code, "OLD-CODE")

    def test_a_participants_open_page_learns_it_was_replaced(self):
        before = self.client.get(self.url("state")).json()["state"]
        self.assertEqual(before["attempt"], 1)
        self.grant("Crash", timezone.now())
        after = self.client.get(self.url("state")).json()["state"]
        self.assertEqual((after["attempt"], after["status"]), (2, "pending"))

    def test_nothing_is_restarted_automatically_at_the_violation_limit(self):
        self.competition.max_violations = 2
        self.competition.save()
        self.session.refresh_from_db()
        for i in range(2):
            services.record_violation(self.session, "tab_hidden", "", self.now + timedelta(seconds=10 * (i + 1)))
        self.session.refresh_from_db()
        self.assertEqual(self.session.status, S.AUTO_SUBMITTED)
        self.assertEqual(ExamSession.objects.count(), 1)
        self.assertFalse(AdminAction.objects.exists())
        self.assertIsNone(self.session.superseded_at)

    def test_a_draft_competition_cannot_be_restarted(self):
        self.competition.status = Competition.Status.DRAFT
        self.competition.save()
        with self.assertRaises(ExamError):
            self.grant()

    def test_the_competition_window_still_applies_to_the_fresh_attempt(self):
        new = self.grant("Crash", self.now + timedelta(minutes=10))
        with self.assertRaises(ExamError):
            services.begin_session(new, self.competition.end_time + timedelta(minutes=1))
        new.refresh_from_db()
        self.assertEqual((new.status, new.end_reason), (S.EXPIRED, "never_started"))     # the window had closed
        # The remedy: extend the competition's end time, then grant another fresh attempt.
        self.competition.end_time += timedelta(hours=2)
        self.competition.save()
        again = controls.grant_fresh_attempt(new, self.boss, "Window extended after the outage", self.now + timedelta(hours=2, minutes=5))
        services.begin_session(again, self.now + timedelta(hours=2, minutes=6))
        again.refresh_from_db()
        self.assertEqual((again.attempt_number, again.status), (3, S.IN_PROGRESS))


# ================================================================ extend time
class ExtendTimeTests(ControlTestCase):
    def test_extends_only_this_participants_deadline(self):
        bob = self.begun(self.bob)
        old_deadline = self.session.deadline
        controls.extend_time(self.session, self.boss, 15, "Slow connection", self.now + timedelta(minutes=5))
        self.session.refresh_from_db(); bob.refresh_from_db()
        self.assertEqual(self.session.deadline, old_deadline + timedelta(minutes=15))
        self.assertEqual(bob.deadline, old_deadline)
        entry = AdminAction.objects.get()
        self.assertEqual((entry.kind, entry.detail, entry.reason, entry.actor_name), ("extend", "+15 minutes", "Slow connection", "boss"))

    def test_the_participant_sees_the_new_time(self):
        before = self.state(self.now + timedelta(minutes=5))["state"]["seconds_remaining"]
        controls.extend_time(self.session, self.boss, 10, "Needed more time", self.now + timedelta(minutes=5))
        after = self.state(self.now + timedelta(minutes=5))["state"]["seconds_remaining"]
        self.assertEqual(after - before, 600)

    def test_validation(self):
        for minutes in [0, -5, 241, "abc", None, ""]:
            with self.subTest(minutes=minutes):
                with self.assertRaises(ExamError) as ctx:
                    controls.extend_time(self.session, self.boss, minutes, "valid reason")
                self.assertEqual(ctx.exception.code, "bad_minutes")
        with self.assertRaises(ExamError):
            controls.extend_time(self.session, self.boss, 10, "")
        self.assertFalse(AdminAction.objects.exists())

    def test_cannot_extend_an_attempt_that_is_not_running(self):
        services.submit_session(self.session, self.now)
        with self.assertRaises(ExamError) as ctx:
            controls.extend_time(self.session, self.boss, 10, "too late")
        self.assertEqual(ctx.exception.code, "not_active")


# ================================================================ pause and resume
class PauseResumeTests(ControlTestCase):
    def pause(self, minutes_in=10):
        return controls.pause_session(self.session, self.boss, "Fire alarm", self.now + timedelta(minutes=minutes_in))

    def test_pausing_freezes_the_timer(self):
        self.pause()
        a = self.state(self.now + timedelta(minutes=11))["state"]
        b = self.state(self.now + timedelta(minutes=40))["state"]
        self.assertTrue(a["paused"] and b["paused"])
        self.assertEqual(a["seconds_remaining"], b["seconds_remaining"])
        self.assertEqual(a["seconds_remaining"], 50 * 60)

    def test_a_paused_exam_does_not_expire_by_time(self):
        self.pause()
        far_future = self.session.deadline + timedelta(hours=3)
        state = self.state(far_future)["state"]
        self.assertEqual((state["status"], state["ended"]), ("in_progress", False))

    def test_nothing_can_be_saved_run_or_submitted_while_paused(self):
        self.use(FakeRunner(correct))
        self.pause()
        self.assertEqual(self.client.post(reverse("exams:answer", args=[self.competition.slug, self.q1.id]), {"code": "x"}).status_code, 409)
        self.assertEqual(self.send("run").status_code, 409)
        self.assertEqual(self.send("submit").status_code, 409)
        self.assertEqual(self.client.post(self.url("submit")).status_code, 409)
        questions = self.client.get(self.url("questions"))
        self.assertEqual(questions.status_code, 409)
        self.assertEqual(questions.json()["error"], "paused")
        self.assertFalse(Answer.objects.exists())
        self.assertFalse(Submission.objects.exists())

    def test_browser_events_during_a_pause_are_not_recorded(self):
        self.pause()
        with at_(self.now + timedelta(minutes=12)):
            response = self.client.post(self.url("violation"), {"kind": "tab_hidden"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["recorded"])
        self.assertFalse(Violation.objects.exists())

    def test_resuming_gives_the_paused_time_back_and_does_not_log_a_gap(self):
        self.pause(10)
        before = self.session.deadline
        controls.resume_session(self.session, self.boss, "All clear", self.now + timedelta(minutes=25))
        self.session.refresh_from_db()
        self.assertEqual(self.session.deadline, before + timedelta(minutes=15))
        self.assertIsNone(self.session.paused_at)
        with at_(self.now + timedelta(minutes=26)):
            data = self.client.get(self.url("state")).json()["state"]
        self.assertFalse(data["paused"])
        self.assertEqual(data["seconds_remaining"], int((before + timedelta(minutes=15) - (self.now + timedelta(minutes=26))).total_seconds()))
        self.assertFalse(Violation.objects.filter(kind="connection_gap").exists())
        self.assertEqual(AdminAction.objects.get(kind="resume").detail, "paused for 900 seconds")

    def test_saving_works_again_after_resuming(self):
        self.pause()
        controls.resume_session(self.session, self.boss, "Back", self.now + timedelta(minutes=12))
        with at_(self.now + timedelta(minutes=13)):
            response = self.client.post(reverse("exams:answer", args=[self.competition.slug, self.q1.id]), {"code": "ok"})
        self.assertEqual(response.status_code, 200)

    def test_pause_and_resume_validate_their_state_and_reason(self):
        with self.assertRaises(ExamError) as ctx:
            controls.resume_session(self.session, self.boss, "not paused")
        self.assertEqual(ctx.exception.code, "not_paused")
        with self.assertRaises(ExamError):
            controls.pause_session(self.session, self.boss, "")
        self.pause()
        with self.assertRaises(ExamError) as ctx:
            self.pause(11)
        self.assertEqual(ctx.exception.code, "already_paused")

    def test_closing_the_competition_still_ends_a_paused_exam(self):
        self.pause()
        self.competition.status = Competition.Status.COMPLETED
        self.competition.save()
        self.assertTrue(self.state()["state"]["ended"])


# ================================================================ force submit and exclusion
class ForceSubmitAndExclusionTests(ControlTestCase):
    def test_force_submit_ends_the_exam_and_keeps_the_work(self):
        services.save_answer(self.session, self.q1.id, "kept", self.now)
        controls.force_submit(self.session, self.boss, "Time's up for the room", self.now + timedelta(minutes=5))
        self.session.refresh_from_db()
        self.assertEqual((self.session.status, self.session.end_reason), (S.SUBMITTED, "forced_by_admin"))
        self.assertEqual(self.session.answers.get().code, "kept")
        self.assertEqual(self.client.post(reverse("exams:answer", args=[self.competition.slug, self.q1.id]), {"code": "late"}).status_code, 409)
        self.assertEqual(AdminAction.objects.get().kind, "force_submit")

    def test_force_submit_of_a_paused_exam_and_validation(self):
        controls.pause_session(self.session, self.boss, "break", self.now)
        controls.force_submit(self.session, self.boss, "done", self.now)
        self.session.refresh_from_db()
        self.assertIsNone(self.session.paused_at)
        with self.assertRaises(ExamError):
            controls.force_submit(self.session, self.boss, "again")
        with self.assertRaises(ExamError):
            controls.force_submit(self.begun(self.bob), self.boss, "")

    def test_exclusion_needs_a_reason_is_logged_and_noted(self):
        with self.assertRaises(ExamError):
            controls.set_leaderboard_excluded(self.session, self.boss, True, "")
        controls.set_leaderboard_excluded(self.session, self.boss, True, "Reviewed the timeline: copied code")
        self.session.refresh_from_db()
        self.assertTrue(self.session.leaderboard_excluded)
        self.assertIn("boss: excluded from leaderboard: Reviewed the timeline: copied code", self.session.review_notes)
        with self.assertRaises(ExamError) as ctx:
            controls.set_leaderboard_excluded(self.session, self.boss, True, "again")
        self.assertEqual(ctx.exception.code, "no_change")
        controls.set_leaderboard_excluded(self.session, self.boss, False, "Appeal accepted")
        self.session.refresh_from_db()
        self.assertFalse(self.session.leaderboard_excluded)
        self.assertEqual([a.kind for a in AdminAction.objects.all()], ["exclude", "include"])


# ================================================================ the admin screens
class ControlPageTests(ControlTestCase):
    def setUp(self):
        super().setUp()
        self.page = reverse("admin:exams_examsession_control", args=[self.session.pk])
        self.client.force_login(self.boss)

    def act(self, **data):
        return self.client.post(self.page, data)

    def test_the_page_shows_the_attempt_and_every_control(self):
        response = self.client.get(self.page)
        self.assertEqual(response.status_code, 200)
        for text in ["alice", "Grant a fresh attempt", "Extend this participant", "Pause this exam", "Force-submit",
                     "Exclude from the leaderboard", "Exam control log", "not proof of misconduct"]:
            self.assertContains(response, text)

    def test_every_control_works_from_the_page_and_is_logged(self):
        self.act(action="extend", minutes="10", reason="Slow laptop")
        self.act(action="pause", reason="Fire drill")
        self.assertContains(self.client.get(self.page), "Resume this exam")
        self.act(action="resume", reason="All clear")
        self.act(action="exclude", reason="Confirmed collusion")
        self.act(action="include", reason="Appeal upheld")
        self.act(action="force_submit", reason="Room closing")
        self.assertEqual([a.kind for a in AdminAction.objects.all()], ["extend", "pause", "resume", "exclude", "include", "force_submit"])
        self.assertEqual(ExamSession.objects.get().status, S.SUBMITTED)

    def test_a_missing_reason_is_refused_and_nothing_changes(self):
        deadline = self.session.deadline
        for action in ["extend", "pause", "force_submit", "exclude", "fresh"]:
            with self.subTest(action=action):
                response = self.act(action=action, reason="  ", minutes="5")
                self.assertContains(response, "A reason is required")
        self.session.refresh_from_db()
        self.assertEqual((self.session.status, self.session.deadline, self.session.paused_at), (S.IN_PROGRESS, deadline, None))
        self.assertEqual(ExamSession.objects.count(), 1)
        self.assertFalse(AdminAction.objects.exists())

    def test_fresh_attempt_from_the_page(self):
        response = self.act(action="fresh", reason="Browser crashed twice")
        new = ExamSession.objects.get(attempt_number=2)
        self.assertRedirects(response, reverse("admin:exams_examsession_control", args=[new.pk]), fetch_redirect_response=False)
        page = self.client.get(reverse("admin:exams_examsession_control", args=[new.pk]))
        self.assertContains(page, "Browser crashed twice")
        self.assertContains(page, "All attempts by this participant")
        old_page = self.client.get(self.page)
        self.assertContains(old_page, "replaced by a fresh attempt")
        self.assertNotContains(old_page, "Grant a fresh attempt")        # a replaced attempt cannot be changed
        self.assertEqual(self.act(action="pause", reason="late").status_code, 200)   # refused politely, no crash
        self.assertEqual(ExamSession.objects.get(attempt_number=1).paused_at, None)

    def test_unknown_actions_and_bad_input_do_not_crash(self):
        for data in [{"action": "delete_everything", "reason": "valid reason"}, {"action": "extend", "minutes": "'; DROP TABLE x;--", "reason": "valid reason"}, {}]:
            with self.subTest(data=data):
                self.assertEqual(self.act(**data).status_code, 200)
        self.assertEqual(ExamSession.objects.count(), 1)

    def test_only_authorised_staff_can_use_the_controls(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.page).status_code, 302)
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(self.page).status_code, 302)
        viewer = User.objects.create_user("viewer", "v@example.com", "pw-S3cure-123", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_examsession"))
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(self.page).status_code, 200)
        self.assertNotContains(self.client.get(self.page), "Grant a fresh attempt")
        self.assertEqual(self.act(action="force_submit", reason="sneaky").status_code, 403)
        self.assertEqual(ExamSession.objects.get().status, S.IN_PROGRESS)

    def test_the_session_list_shows_attempts_and_links_to_the_controls(self):
        controls.grant_fresh_attempt(self.session, self.boss, "Crash")
        listing = self.client.get("/admin/exams/examsession/")
        self.assertContains(listing, "1 (replaced)")
        self.assertContains(listing, "2 (current)")
        self.assertContains(listing, "Controls")
        self.assertEqual(self.client.get("/admin/exams/examsession/?attempt=current").context["cl"].result_count, 1)
        self.assertEqual(self.client.get("/admin/exams/examsession/?attempt=superseded").context["cl"].result_count, 1)
        self.assertEqual(self.client.get("/admin/exams/examsession/?attempt=retries").context["cl"].result_count, 1)

    def test_the_session_change_page_links_to_controls_and_shows_the_log(self):
        controls.pause_session(self.session, self.boss, "Fire drill")
        page = self.client.get(f"/admin/exams/examsession/{self.session.pk}/change/")
        self.assertContains(page, "Open exam controls")
        self.assertContains(page, "Fire drill")

    def test_bulk_exclusion_is_logged_and_the_exclusion_field_is_read_only(self):
        self.client.post("/admin/exams/examsession/", {"action": "exclude_from_leaderboard", "_selected_action": [self.session.pk]})
        self.assertTrue(ExamSession.objects.get().leaderboard_excluded)
        self.assertEqual(AdminAction.objects.get().kind, "exclude")
        self.client.post(f"/admin/exams/examsession/{self.session.pk}/change/", {
            "review_status": "flagged", "review_notes": "n", "leaderboard_excluded": "",
            **{f"{p}-{k}": v for p in ("violations", "answers", "admin_actions") for k, v in
               {"TOTAL_FORMS": "0", "INITIAL_FORMS": "0", "MIN_NUM_FORMS": "0", "MAX_NUM_FORMS": "0"}.items()},
        })
        self.assertTrue(ExamSession.objects.get().leaderboard_excluded)       # cannot be changed without a reason

    def test_the_audit_log_is_read_only(self):
        controls.pause_session(self.session, self.boss, "Fire drill")
        self.assertContains(self.client.get("/admin/exams/adminaction/"), "Fire drill")
        self.assertEqual(self.client.get("/admin/exams/adminaction/add/").status_code, 403)
        entry = AdminAction.objects.get()
        self.assertEqual(self.client.post(f"/admin/exams/adminaction/{entry.pk}/change/", {"reason": "rewritten"}).status_code, 403)
        entry.refresh_from_db()
        self.assertEqual(entry.reason, "Fire drill")
