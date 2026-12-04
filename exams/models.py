from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.utils import timezone

from competitions.models import CodingQuestion, Competition


class Participant(models.Model):
    """A candidate's identity inside ONE game (competition), like a Kahoot nickname.

    The Django user behind it is an internal, password-less account with a random name. The nickname is
    what everyone sees. Nicknames are unique within a game (ignoring capitals), not across games.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="participant")
    competition = models.ForeignKey(Competition, on_delete=models.PROTECT, related_name="participants")
    nickname = models.CharField(max_length=20)
    nickname_key = models.CharField(max_length=80, editable=False)
    joined_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["competition", "nickname_key"]
        constraints = [
            models.UniqueConstraint(fields=["competition", "nickname_key"], name="unique_nickname_per_competition"),
        ]

    def __str__(self):
        return f"{self.nickname} ({self.competition})"

    @staticmethod
    def key_for(nickname):
        return nickname.casefold()

    def clean(self):
        super().clean()
        self.nickname_key = self.key_for(self.nickname or "")
        clash = Participant.objects.filter(competition_id=self.competition_id, nickname_key=self.nickname_key)
        if self.pk:
            clash = clash.exclude(pk=self.pk)
        if self.competition_id and clash.exists():
            raise ValidationError({"nickname": "Another participant in this game already uses that nickname."})

    def save(self, *args, **kwargs):
        self.nickname_key = self.key_for(self.nickname)
        super().save(*args, **kwargs)


class ExamSession(models.Model):
    """One ATTEMPT by one participant at one competition.

    Normally a participant has a single attempt. If an administrator grants a fresh attempt (after a genuine
    technical problem), the old attempt is kept untouched and marked superseded, and a new attempt is created.
    Only the current (non-superseded) attempt can be worked on or counts toward the leaderboard.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Not begun"
        IN_PROGRESS = "in_progress", "In progress"
        SUBMITTED = "submitted", "Submitted"
        AUTO_SUBMITTED = "auto_submitted", "Auto-submitted (violation limit)"
        EXPIRED = "expired", "Time expired"

    class Review(models.TextChoices):
        UNREVIEWED = "unreviewed", "Not reviewed"
        CLEARED = "cleared", "Reviewed, no concern"
        FLAGGED = "flagged", "Flagged for follow-up"

    ACTIVE_STATUSES = (Status.PENDING, Status.IN_PROGRESS)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="exam_sessions"
    )
    competition = models.ForeignKey(
        Competition, on_delete=models.PROTECT, related_name="exam_sessions"
    )
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    consented_at = models.DateTimeField(
        default=timezone.now, editable=False, null=True, blank=True,
        help_text="When the participant accepted the monitoring notice. Empty for a fresh attempt that "
                  "has not been accepted yet.",
    )
    attempt_number = models.PositiveSmallIntegerField(default=1)
    superseded_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="Set when an administrator replaced this attempt with a fresh one. Superseded attempts never count.",
    )
    restart_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="successors", editable=False,
        help_text="The attempt this one replaced.",
    )
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="authorized_attempts", editable=False,
    )
    authorized_at = models.DateTimeField(null=True, blank=True, editable=False)
    authorization_reason = models.TextField(blank=True, editable=False)
    paused_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        help_text="Set while an administrator has paused this exam. The timer is frozen while paused.",
    )
    started_at = models.DateTimeField(null=True, blank=True)
    deadline = models.DateTimeField(
        null=True, blank=True, help_text="Set by the server when the exam begins."
    )
    ended_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField(max_length=40, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    review_status = models.CharField(
        max_length=12, choices=Review.choices, default=Review.UNREVIEWED
    )
    review_notes = models.TextField(blank=True)
    leaderboard_excluded = models.BooleanField(
        default=False,
        help_text="Hide this participant from the public leaderboard (for example after review). "
                  "Their submissions are kept. Record the reason in the review notes.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["competition", "superseded_at", "started_at"], name="exam_comp_curr_start_idx"),
            models.Index(fields=["status"], name="exam_status_idx"),
        ]
        constraints = [
            # Attempts are numbered per participant and competition ...
            models.UniqueConstraint(
                fields=["user", "competition", "attempt_number"], name="unique_attempt_number_per_user_competition"
            ),
            # ... and exactly one of them may be the current (not superseded) one.
            models.UniqueConstraint(
                fields=["user", "competition"], condition=models.Q(superseded_at__isnull=True),
                name="one_current_attempt_per_user_per_competition",
            ),
        ]

    def __str__(self):
        try:
            name = self.user.participant.nickname      # the nickname people chose, not the internal account name
        except ObjectDoesNotExist:
            name = str(self.user)
        suffix = f" (attempt {self.attempt_number})" if self.attempt_number > 1 else ""
        return f"{name} / {self.competition}{suffix}"

    @property
    def is_current(self):
        return self.superseded_at is None

    @property
    def is_paused(self):
        return self.status == self.Status.IN_PROGRESS and self.paused_at is not None

    @property
    def is_active(self):
        return self.status in self.ACTIVE_STATUSES

    @property
    def is_finished(self):
        return not self.is_active

    def seconds_remaining(self, now=None):
        if self.status != self.Status.IN_PROGRESS or not self.deadline:
            return 0
        now = self.paused_at or now or timezone.now()      # the clock is frozen while paused
        return max(0, int((self.deadline - now).total_seconds()))

    def counted_violations(self):
        return self.violations.filter(counted=True).count()


class Violation(models.Model):
    """A browser event that may indicate the participant left the exam environment.

    These are indicators for human review. They are not proof of misconduct.
    """

    class Kind(models.TextChoices):
        TAB_HIDDEN = "tab_hidden", "Tab or window hidden"
        FULLSCREEN_EXIT = "fullscreen_exit", "Left fullscreen"
        FOCUS_LOST = "focus_lost", "Window lost focus"
        NAVIGATION_ATTEMPT = "navigation_attempt", "Tried to leave or reload the page"
        CONNECTION_GAP = "connection_gap", "No contact from browser (server-detected)"

    CLIENT_REPORTABLE = (Kind.TAB_HIDDEN, Kind.FULLSCREEN_EXIT, Kind.FOCUS_LOST, Kind.NAVIGATION_ATTEMPT)

    session = models.ForeignKey(ExamSession, on_delete=models.CASCADE, related_name="violations")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    detail = models.CharField(max_length=200, blank=True, help_text="Unverified text from the browser.")
    occurred_at = models.DateTimeField(
        default=timezone.now, editable=False, help_text="Server time when the event was received."
    )
    counted = models.BooleanField(
        default=True,
        help_text="Whether this event counts toward the competition's violation limit.",
    )

    class Meta:
        ordering = ["occurred_at", "id"]
        indexes = [models.Index(fields=["session", "counted", "occurred_at"], name="viol_sess_cnt_occ_idx")]
        verbose_name = "violation indicator"

    def __str__(self):
        return f"{self.get_kind_display()} at {self.occurred_at:%Y-%m-%d %H:%M:%S}"


class Answer(models.Model):
    """The code a participant has saved for one question (placeholder editor; not executed)."""

    session = models.ForeignKey(ExamSession, on_delete=models.CASCADE, related_name="answers")
    question = models.ForeignKey(CodingQuestion, on_delete=models.CASCADE, related_name="answers")
    code = models.TextField(blank=True)
    language_slug = models.CharField(max_length=30, blank=True, help_text="Language chosen in the editor.")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["question_id"]
        constraints = [
            models.UniqueConstraint(fields=["session", "question"], name="one_answer_per_question_per_session"),
        ]

    def __str__(self):
        return f"Answer to {self.question.title}"

    def clean(self):
        super().clean()
        if self.session_id and self.question_id and self.question.competition_id != self.session.competition_id:
            raise ValidationError("The question does not belong to this session's competition.")


class AdminAction(models.Model):
    """Audit trail of what an administrator did to an exam attempt, and why."""

    class Kind(models.TextChoices):
        FRESH_ATTEMPT = "fresh_attempt", "Fresh attempt granted"
        EXTEND = "extend", "Time extended"
        PAUSE = "pause", "Exam paused"
        RESUME = "resume", "Exam resumed"
        FORCE_SUBMIT = "force_submit", "Exam force-submitted"
        EXCLUDE = "exclude", "Excluded from leaderboard"
        INCLUDE = "include", "Included in leaderboard"

    session = models.ForeignKey(ExamSession, on_delete=models.CASCADE, related_name="admin_actions")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    actor_name = models.CharField(max_length=150, help_text="Kept even if the administrator's account is later removed.")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    reason = models.TextField()
    detail = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "exam control log entry"
        verbose_name_plural = "exam control log"

    def __str__(self):
        return f"{self.get_kind_display()} by {self.actor_name}"
