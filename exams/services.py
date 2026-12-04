"""Server-side exam rules.

Everything that decides whether an action is allowed lives here, so the browser
is never trusted: it only displays what the server decides.
"""
import re
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from competitions.models import CodingQuestion, Competition

from django.core.exceptions import ObjectDoesNotExist

from .models import Answer, ExamSession, Participant, Violation

Status = ExamSession.Status


class ExamError(Exception):
    """A rule was broken. `code` is machine-readable; `http_status` is for JSON views."""

    def __init__(self, code, message, http_status=409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


@dataclass
class Eligibility:
    ok: bool
    code: str = "ok"
    message: str = ""


def participant_name(user):
    """The name people see: the nickname chosen when joining, else the account's own name."""
    if user is None or not getattr(user, "is_authenticated", False):
        return ""
    try:
        return user.participant.nickname
    except ObjectDoesNotExist:
        return user.get_username()


def _setting(name, default):
    return getattr(settings, name, default)


def _fmt(dt):
    return timezone.localtime(dt).strftime("%d %b %Y, %I:%M %p")


# ---------------------------------------------------------------- eligibility
def current_session(user, competition):
    """The participant's CURRENT attempt. Attempts replaced by an administrator are never returned."""
    return ExamSession.objects.filter(user=user, competition=competition, superseded_at__isnull=True).first()


def check_eligibility(user, competition, now=None, session=None):
    """Can this user start (or resume) an exam for this competition right now?"""
    now = now or timezone.now()
    if session is None:
        session = current_session(user, competition)

    if session is not None and session.is_finished:
        return Eligibility(False, "already_attempted", "You have already completed this exam. Each participant gets one attempt. "
                                                       "If a technical problem got in the way, ask the organizers.")

    joined = Participant.objects.filter(user=user).values_list("competition_id", flat=True).first()
    if joined is not None and joined != competition.id:
        return Eligibility(False, "wrong_game", "You joined a different game. Join this competition with its PIN to take part.")

    S = Competition.Status
    if competition.status == S.DRAFT:
        return Eligibility(False, "unavailable", "This competition is not available.")
    if competition.status == S.COMPLETED or now >= competition.end_time:
        return Eligibility(False, "closed", "This competition has ended.")
    if competition.status == S.UPCOMING:
        return Eligibility(False, "not_open", "This competition has not opened yet.")
    if now < competition.start_time:
        return Eligibility(False, "not_started", f"The exam opens on {_fmt(competition.start_time)}.")
    if not competition.questions.exists():
        return Eligibility(False, "no_questions", "This competition has no questions yet.")
    return Eligibility(True)


def create_session(user, competition, now=None):
    """Create the participant's session after they accepted the notice. Idempotent."""
    now = now or timezone.now()
    existing = current_session(user, competition)
    result = check_eligibility(user, competition, now, session=existing)
    if not result.ok:
        raise ExamError(result.code, result.message)
    if existing:
        return existing
    try:
        with transaction.atomic():
            return ExamSession.objects.create(
                user=user, competition=competition, consented_at=now, created_at=now
            )
    except IntegrityError:  # two quick clicks: the other request won
        return current_session(user, competition)


# ---------------------------------------------------------------- state machine
def finalize(session, status, reason, ended_at=None):
    session.status = status
    session.end_reason = reason
    session.ended_at = ended_at or timezone.now()
    session.save(update_fields=["status", "end_reason", "ended_at"])
    return session


def sync_session(session, now=None):
    """Apply server-side deadlines. Called at the start of every request."""
    now = now or timezone.now()
    competition = session.competition
    closed = competition.status in (Competition.Status.COMPLETED, Competition.Status.DRAFT)

    if session.status == Status.PENDING:
        if closed or now >= competition.end_time:
            finalize(session, Status.EXPIRED, "never_started", now)
    elif session.status == Status.IN_PROGRESS:
        grace = timedelta(seconds=_setting("EXAM_SUBMIT_GRACE_SECONDS", 5))
        if closed:
            finalize(session, Status.EXPIRED, "competition_closed", now)
        elif session.paused_at is None and now > session.deadline + grace:
            finalize(session, Status.EXPIRED, "time_expired", session.deadline)
    return session


def touch(session, now=None):
    """Record contact from the browser; log a review-only indicator after a long silence."""
    now = now or timezone.now()
    if session.status != Status.IN_PROGRESS:
        return
    gap = _setting("EXAM_CONNECTION_GAP_SECONDS", 90)
    if session.paused_at is None and session.last_seen_at and (now - session.last_seen_at).total_seconds() > gap:
        seconds = int((now - session.last_seen_at).total_seconds())
        _log(session, Violation.Kind.CONNECTION_GAP, f"No contact for {seconds} seconds", now, counted=False)
    session.last_seen_at = now
    session.save(update_fields=["last_seen_at"])


def begin_session(session, now=None):
    """Start the clock. The deadline is computed here, on the server."""
    now = now or timezone.now()
    with transaction.atomic():
        locked = ExamSession.objects.select_for_update().select_related("competition", "user").get(pk=session.pk)
        sync_session(locked, now)
        if locked.status == Status.IN_PROGRESS:
            session.refresh_from_db()
            return session  # idempotent
        if locked.status != Status.PENDING:
            session.refresh_from_db()
            raise ExamError("not_pending", "This exam can no longer be started.")

        result = check_eligibility(locked.user, locked.competition, now, session=locked)
        if not result.ok:
            raise ExamError(result.code, result.message)

        competition = locked.competition
        deadline = competition.end_time
        if competition.duration_minutes:
            deadline = min(deadline, now + timedelta(minutes=competition.duration_minutes))
        locked.status = Status.IN_PROGRESS
        locked.started_at = now
        locked.deadline = deadline
        locked.last_seen_at = now
        locked.save(update_fields=["status", "started_at", "deadline", "last_seen_at"])
    session.refresh_from_db()
    return session


def require_in_progress(session):
    if session.status != Status.IN_PROGRESS:
        raise ExamError("not_active", "This exam is not in progress.")


def require_running(session):
    """In progress AND not paused by an administrator. Used before anything is saved or evaluated."""
    require_in_progress(session)
    if session.paused_at is not None:
        raise ExamError("paused", "The organizers have paused your exam. Nothing can be saved or run until it resumes. "
                                  "Your time is frozen.")


# ---------------------------------------------------------------- answers
def save_answer(session, question_id, code, now=None, language=""):
    now = now or timezone.now()
    sync_session(session, now)
    require_running(session)

    max_length = _setting("EXAM_MAX_CODE_LENGTH", 20000)
    if len(code) > max_length:
        raise ExamError("too_long", f"Answers are limited to {max_length} characters.", 413)
    try:
        question = CodingQuestion.objects.get(pk=question_id, competition_id=session.competition_id)
    except CodingQuestion.DoesNotExist:
        raise ExamError("bad_question", "That question is not part of this exam.", 404)

    language = language if re.fullmatch(r"[a-z0-9_+\-]{1,30}", language or "") else ""
    answer, created = Answer.objects.get_or_create(
        session=session, question=question,
        defaults={"code": code, "language_slug": language, "created_at": now, "updated_at": now},
    )
    if not created:
        answer.code = code
        answer.language_slug = language
        answer.updated_at = now
        answer.save(update_fields=["code", "language_slug", "updated_at"])
    return answer


# ---------------------------------------------------------------- violations
def _log(session, kind, detail, now, counted):
    cap = _setting("EXAM_MAX_LOGGED_EVENTS", 200)
    if session.violations.count() >= cap:
        return None
    return Violation.objects.create(
        session=session, kind=kind, detail=detail[:200], occurred_at=now, counted=counted
    )


def record_violation(session, kind, detail="", now=None):
    """Log a browser-reported indicator. The server decides whether it counts."""
    now = now or timezone.now()
    if kind not in Violation.CLIENT_REPORTABLE:
        raise ExamError("bad_kind", "Unknown event type.", 400)

    with transaction.atomic():
        locked = ExamSession.objects.select_for_update().select_related("competition").get(pk=session.pk)
        sync_session(locked, now)
        require_in_progress(locked)
        if locked.paused_at is not None:
            session.refresh_from_db()
            return None        # the exam is paused: nothing the browser reports is an indicator

        window = _setting("EXAM_VIOLATION_DEDUPE_SECONDS", 3)
        last = locked.violations.filter(counted=True).order_by("-occurred_at").first()
        counted = not (last and (now - last.occurred_at).total_seconds() < window)
        violation = _log(locked, kind, detail, now, counted)

        limit = locked.competition.max_violations
        if counted and violation and limit and locked.counted_violations() >= limit:
            finalize(locked, Status.AUTO_SUBMITTED, "violation_limit", now)
    session.refresh_from_db()
    return violation


# ---------------------------------------------------------------- submit
def submit_session(session, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        locked = ExamSession.objects.select_for_update().select_related("competition").get(pk=session.pk)
        sync_session(locked, now)
        if locked.is_finished:
            session.refresh_from_db()
            return session  # idempotent: already ended (submitted, auto-submitted or expired)
        if locked.status != Status.IN_PROGRESS:
            raise ExamError("not_active", "This exam has not begun.")
        require_running(locked)
        finalize(locked, Status.SUBMITTED, "submitted_by_participant", now)
    session.refresh_from_db()
    return session


# ---------------------------------------------------------------- payloads
def state_payload(session, now=None):
    now = now or timezone.now()
    return {
        "status": session.status,
        "status_label": session.get_status_display(),
        "ended": session.is_finished,
        "paused": session.is_paused,
        "attempt": session.attempt_number,
        "seconds_remaining": session.seconds_remaining(now),
        "violations_counted": session.counted_violations(),
        "max_violations": session.competition.max_violations,
        "end_reason": session.end_reason,
    }


def questions_payload(session):
    saved = {a.question_id: a for a in session.answers.all()}
    return [
        {
            "id": q.id,
            "title": q.title,
            "difficulty": q.get_difficulty_display(),
            "marks": q.marks,
            "problem_statement": q.problem_statement,
            "input_format": q.input_format,
            "output_format": q.output_format,
            "constraints": q.constraints,
            "sample_input": q.sample_input,
            "sample_output": q.sample_output,
            "code": saved[q.id].code if q.id in saved else "",
            "language": saved[q.id].language_slug if q.id in saved else "",
            "updated_at": saved[q.id].updated_at.isoformat() if q.id in saved else None,
        }
        for q in session.competition.questions.all()
    ]
