"""Administrator controls for individual exam attempts.

Every control needs a written reason, is validated on the server, and is recorded in the
audit log (AdminAction). Nothing here ever deletes an attempt, its answers, its submissions or
its violation history. Nothing is triggered automatically: reaching a violation limit never
restarts anyone.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import services
from .models import AdminAction, ExamSession
from .services import ExamError

Status = ExamSession.Status
MIN_REASON, MAX_REASON = 3, 500
MAX_EXTENSION_MINUTES = 240


def clean_reason(reason):
    reason = " ".join((reason or "").split())
    if len(reason) < MIN_REASON:
        raise ExamError("reason_required", f"A reason is required (at least {MIN_REASON} characters).", 400)
    if len(reason) > MAX_REASON:
        raise ExamError("reason_too_long", f"Please keep the reason under {MAX_REASON} characters.", 400)
    return reason


def _log(session, actor, kind, reason, detail="", now=None):
    return AdminAction.objects.create(
        session=session, actor=actor, actor_name=(actor.get_username() if actor else "unknown"),
        kind=kind, reason=reason, detail=detail[:200], created_at=now or timezone.now(),
    )


def _locked_current(session):
    """Re-read the attempt inside a transaction and make sure it is still the current one."""
    fresh = ExamSession.objects.select_for_update().select_related("competition", "user").get(pk=session.pk)
    if fresh.superseded_at is not None:
        raise ExamError("superseded", "That attempt has already been replaced by a fresh one.", 409)
    return fresh


def _stamp_notes(session, actor, text, now):
    stamp = timezone.localtime(now).strftime("%Y-%m-%d %H:%M")
    session.review_notes = (session.review_notes + "\n" if session.review_notes else "") + f"[{stamp}] {actor.get_username()}: {text}"


# ---------------------------------------------------------------- fresh attempt
def grant_fresh_attempt(session, actor, reason, now=None):
    """Replace this attempt with a new one. The old attempt, its answers, submissions and violations are kept.

    The new attempt starts PENDING with an empty editor and a full timer (set when the participant begins).
    The participant must accept the monitoring notice again. It still has to fit inside the competition window:
    if the window has closed, extend the competition's end time first.
    """
    now = now or timezone.now()
    reason = clean_reason(reason)
    with transaction.atomic():
        old = _locked_current(session)
        if old.competition.status == old.competition.Status.DRAFT:
            raise ExamError("unavailable", "This competition is a draft.", 409)
        if old.is_active:
            old.paused_at = None
            services.finalize(old, Status.EXPIRED, "superseded_by_admin", now)
        old.superseded_at = now
        old.save(update_fields=["superseded_at", "paused_at"])
        new = ExamSession.objects.create(
            user=old.user, competition=old.competition, attempt_number=old.attempt_number + 1,
            restart_of=old, authorized_by=actor, authorized_at=now, authorization_reason=reason,
            consented_at=None, created_at=now,
        )
        _log(old, actor, AdminAction.Kind.FRESH_ATTEMPT, reason, f"replaced by attempt {new.attempt_number}", now)
        _log(new, actor, AdminAction.Kind.FRESH_ATTEMPT, reason, f"fresh attempt {new.attempt_number}, replaces attempt {old.attempt_number}", now)
    return new


# ---------------------------------------------------------------- time, pause, force-submit
def extend_time(session, actor, minutes, reason, now=None):
    now = now or timezone.now()
    reason = clean_reason(reason)
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        raise ExamError("bad_minutes", "Enter the number of minutes as a whole number.", 400)
    if not 1 <= minutes <= MAX_EXTENSION_MINUTES:
        raise ExamError("bad_minutes", f"Extend by between 1 and {MAX_EXTENSION_MINUTES} minutes.", 400)
    with transaction.atomic():
        fresh = _locked_current(session)
        services.sync_session(fresh, now)
        if fresh.status != Status.IN_PROGRESS:
            raise ExamError("not_active", "Only an exam that is in progress can be extended. "
                                          "For an attempt that already ended, grant a fresh attempt.", 409)
        fresh.deadline = fresh.deadline + timedelta(minutes=minutes)
        fresh.save(update_fields=["deadline"])
        _log(fresh, actor, AdminAction.Kind.EXTEND, reason, f"+{minutes} minutes", now)
    return fresh


def pause_session(session, actor, reason, now=None):
    now = now or timezone.now()
    reason = clean_reason(reason)
    with transaction.atomic():
        fresh = _locked_current(session)
        services.sync_session(fresh, now)
        if fresh.status != Status.IN_PROGRESS:
            raise ExamError("not_active", "Only an exam that is in progress can be paused.", 409)
        if fresh.paused_at is not None:
            raise ExamError("already_paused", "This exam is already paused.", 409)
        fresh.paused_at = now
        fresh.save(update_fields=["paused_at"])
        _log(fresh, actor, AdminAction.Kind.PAUSE, reason, "", now)
    return fresh


def resume_session(session, actor, reason, now=None):
    now = now or timezone.now()
    reason = clean_reason(reason)
    with transaction.atomic():
        fresh = _locked_current(session)
        if fresh.status != Status.IN_PROGRESS or fresh.paused_at is None:
            raise ExamError("not_paused", "This exam is not paused.", 409)
        paused_for = max(timedelta(0), now - fresh.paused_at)
        fresh.deadline = fresh.deadline + paused_for      # the paused time is given back
        fresh.paused_at = None
        fresh.last_seen_at = now                           # so the pause is not logged as a connection gap
        fresh.save(update_fields=["deadline", "paused_at", "last_seen_at"])
        _log(fresh, actor, AdminAction.Kind.RESUME, reason, f"paused for {int(paused_for.total_seconds())} seconds", now)
    return fresh


def force_submit(session, actor, reason, now=None):
    now = now or timezone.now()
    reason = clean_reason(reason)
    with transaction.atomic():
        fresh = _locked_current(session)
        services.sync_session(fresh, now)
        if fresh.status != Status.IN_PROGRESS:
            raise ExamError("not_active", "Only an exam that is in progress can be force-submitted.", 409)
        fresh.paused_at = None
        fresh.save(update_fields=["paused_at"])
        services.finalize(fresh, Status.SUBMITTED, "forced_by_admin", now)
        _log(fresh, actor, AdminAction.Kind.FORCE_SUBMIT, reason, "", now)
    return fresh


# ---------------------------------------------------------------- leaderboard exclusion
def set_leaderboard_excluded(session, actor, excluded, reason, now=None):
    now = now or timezone.now()
    reason = clean_reason(reason)
    with transaction.atomic():
        fresh = _locked_current(session)
        if fresh.leaderboard_excluded == excluded:
            raise ExamError("no_change", "That participant is already " + ("excluded." if excluded else "included."), 409)
        fresh.leaderboard_excluded = excluded
        kind = AdminAction.Kind.EXCLUDE if excluded else AdminAction.Kind.INCLUDE
        _stamp_notes(fresh, actor, f"{'excluded from' if excluded else 'included in'} leaderboard: {reason}", now)
        fresh.save(update_fields=["leaderboard_excluded", "review_notes"])
        _log(fresh, actor, kind, reason, "", now)
    return fresh
