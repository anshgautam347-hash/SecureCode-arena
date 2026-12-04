from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.db.models import Count, Q

from . import controls
from .models import AdminAction, Answer, ExamSession, Participant, Violation
from .services import ExamError, participant_name


class ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ViolationInline(ReadOnlyInline):
    model = Violation
    fields = ("occurred_at", "kind", "counted", "detail")
    readonly_fields = fields
    verbose_name_plural = "Violation indicators (browser events, for review only)"


class AnswerInline(ReadOnlyInline):
    model = Answer
    fields = ("question", "updated_at", "code")
    readonly_fields = fields
    verbose_name_plural = "Saved answers"


class AdminActionInline(ReadOnlyInline):
    model = AdminAction
    fk_name = "session"
    fields = ("created_at", "kind", "actor_name", "detail", "reason")
    readonly_fields = fields
    verbose_name_plural = "Exam control log (what administrators did to this attempt, and why)"


class AttemptFilter(admin.SimpleListFilter):
    title = "attempt"
    parameter_name = "attempt"

    def lookups(self, request, model_admin):
        return [("current", "Current attempts"), ("superseded", "Replaced by a fresh attempt"), ("retries", "Fresh attempts (2nd or later)")]

    def queryset(self, request, queryset):
        if self.value() == "current":
            return queryset.filter(superseded_at__isnull=True)
        if self.value() == "superseded":
            return queryset.filter(superseded_at__isnull=False)
        if self.value() == "retries":
            return queryset.filter(attempt_number__gt=1)
        return queryset


@admin.register(ExamSession)
class ExamSessionAdmin(admin.ModelAdmin):
    list_display = (
        "participant", "competition", "attempt_col", "status", "paused_col", "started_at", "deadline", "ended_at",
        "counted_violations_col", "events_col", "review_status", "leaderboard_excluded", "controls_col",
    )
    list_filter = (AttemptFilter, "status", "review_status", "leaderboard_excluded", "competition")
    search_fields = ("user__participant__nickname", "user__username", "user__email", "competition__title")
    date_hierarchy = "created_at"
    list_select_related = ("user", "user__participant", "competition")
    actions = ["mark_cleared", "mark_flagged", "exclude_from_leaderboard", "include_in_leaderboard"]
    inlines = [AdminActionInline, ViolationInline, AnswerInline]
    readonly_fields = (
        "participant", "competition", "status", "end_reason", "created_at", "consented_at",
        "started_at", "deadline", "ended_at", "last_seen_at", "counted_violations_col", "events_col",
        "leaderboard_excluded", "attempt_col", "controls_link", "restart_of", "authorized_by", "authorized_at",
        "authorization_reason", "superseded_at", "paused_at",
    )
    fieldsets = (
        ("Participant", {"fields": ("participant", "competition", "attempt_col", "controls_link")}),
        ("Fresh attempt details", {"classes": ("collapse",), "fields": (
            "restart_of", "authorized_by", "authorized_at", "authorization_reason", "superseded_at",
        )}),
        ("Timing (set by the server)", {"fields": (
            "status", "paused_at", "end_reason", "consented_at", "started_at", "deadline", "ended_at", "last_seen_at",
        )}),
        ("Violation indicators", {
            "description": "Browser events are indicators for human review. They are not proof of misconduct.",
            "fields": ("counted_violations_col", "events_col"),
        }),
        ("Review", {"description": "Leaderboard exclusion is changed from the Exam controls page, which requires a reason.",
                    "fields": ("review_status", "review_notes", "leaderboard_excluded")}),
    )

    def get_urls(self):
        custom = [path("<int:pk>/control/", self.admin_site.admin_view(self.control_view), name="exams_examsession_control")]
        return custom + super().get_urls()

    @admin.display(description="Attempt", ordering="attempt_number")
    def attempt_col(self, obj):
        return f"{obj.attempt_number} ({'current' if obj.is_current else 'replaced'})"

    @admin.display(description="Paused")
    def paused_col(self, obj):
        return "paused" if obj.is_paused else ""

    @admin.display(description="Controls")
    def controls_col(self, obj):
        return format_html('<a href="{}">Controls</a>', reverse("admin:exams_examsession_control", args=[obj.pk]))

    @admin.display(description="Exam controls")
    def controls_link(self, obj):
        if not obj.pk:
            return "-"
        return format_html('<a class="button" href="{}">Open exam controls (restart, extend, pause, force-submit...)</a>',
                           reverse("admin:exams_examsession_control", args=[obj.pk]))

    def control_view(self, request, pk):
        session = get_object_or_404(ExamSession.objects.select_related("competition", "user"), pk=pk)
        if not self.has_view_permission(request, session):
            raise PermissionDenied
        values = {}
        if request.method == "POST":
            if not self.has_change_permission(request, session):
                raise PermissionDenied
            values = request.POST
            action, reason = request.POST.get("action", ""), request.POST.get("reason", "")
            actor = request.user
            try:
                if action == "fresh":
                    new = controls.grant_fresh_attempt(session, actor, reason)
                    messages.success(request, f"A fresh attempt (attempt {new.attempt_number}) was granted. The previous attempt "
                                              "and everything on it was kept. The participant must accept the notice and begin again.")
                    return redirect(reverse("admin:exams_examsession_control", args=[new.pk]))
                elif action == "extend":
                    s = controls.extend_time(session, actor, request.POST.get("minutes"), reason)
                    messages.success(request, f"Time extended. New deadline: {timezone.localtime(s.deadline):%d %b %Y, %I:%M:%S %p}.")
                elif action == "pause":
                    controls.pause_session(session, actor, reason)
                    messages.success(request, "The exam is paused. The participant's timer is frozen.")
                elif action == "resume":
                    controls.resume_session(session, actor, reason)
                    messages.success(request, "The exam is resumed. The paused time was given back.")
                elif action == "force_submit":
                    controls.force_submit(session, actor, reason)
                    messages.success(request, "The exam was force-submitted.")
                elif action in ("exclude", "include"):
                    controls.set_leaderboard_excluded(session, actor, action == "exclude", reason)
                    messages.success(request, "The leaderboard setting was updated.")
                else:
                    raise ExamError("bad_action", "Unknown action.", 400)
                return redirect(reverse("admin:exams_examsession_control", args=[session.pk]))
            except ExamError as exc:
                messages.error(request, exc.message)
        session.refresh_from_db()
        attempts = (
            ExamSession.objects.filter(user=session.user, competition=session.competition)
            .annotate(_answers_count=Count("answers", distinct=True), _submissions_count=Count("submissions", distinct=True))
            .order_by("attempt_number")
        )
        now = timezone.now()
        active = session.status == ExamSession.Status.IN_PROGRESS
        context = {
            **self.admin_site.each_context(request),
            "title": f"Exam controls: {participant_name(session.user)}",
            "opts": ExamSession._meta, "session": session, "nickname": participant_name(session.user),
            "values": values, "attempts": attempts, "log": session.admin_actions.all(),
            "remaining": session.seconds_remaining(now), "counted": session.counted_violations(),
            "events": session.violations.count(), "can_change": self.has_change_permission(request, session),
            "is_current": session.is_current, "active": active, "paused": session.is_paused,
            "current": attempts.filter(superseded_at__isnull=True).first(),
        }
        return render(request, "admin/exams/session_control.html", context)

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _counted=Count("violations", filter=Q(violations__counted=True), distinct=True),
            _events=Count("violations", distinct=True),
        )

    @admin.display(description="Participant", ordering="user__participant__nickname")
    def participant(self, obj):
        return participant_name(obj.user)

    @admin.display(description="Counted violations", ordering="_counted")
    def counted_violations_col(self, obj):
        return getattr(obj, "_counted", None) if hasattr(obj, "_counted") else obj.counted_violations()

    @admin.display(description="All events logged", ordering="_events")
    def events_col(self, obj):
        return getattr(obj, "_events", None) if hasattr(obj, "_events") else obj.violations.count()

    @admin.action(description="Mark selected as reviewed, no concern", permissions=["change"])
    def mark_cleared(self, request, queryset):
        updated = queryset.update(review_status=ExamSession.Review.CLEARED)
        self.message_user(request, f"{updated} session(s) marked as reviewed.")

    @admin.action(description="Exclude selected from the leaderboard", permissions=["change"])
    def exclude_from_leaderboard(self, request, queryset):
        done = 0
        for session in queryset.filter(superseded_at__isnull=True):
            try:
                controls.set_leaderboard_excluded(session, request.user, True, "Bulk action from the session list (no individual reason entered)")
                done += 1
            except ExamError:
                pass
        self.message_user(request, f"{done} session(s) excluded from the leaderboard and logged. For a proper reason, use each "
                                   "participant's Exam controls page.")

    @admin.action(description="Include selected in the leaderboard", permissions=["change"])
    def include_in_leaderboard(self, request, queryset):
        done = 0
        for session in queryset.filter(superseded_at__isnull=True):
            try:
                controls.set_leaderboard_excluded(session, request.user, False, "Bulk action from the session list (no individual reason entered)")
                done += 1
            except ExamError:
                pass
        self.message_user(request, f"{done} session(s) included in the leaderboard and logged.")

    @admin.action(description="Flag selected for follow-up", permissions=["change"])
    def mark_flagged(self, request, queryset):
        updated = queryset.update(review_status=ExamSession.Review.FLAGGED)
        self.message_user(request, f"{updated} session(s) flagged.")


class ViewOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Violation)
class ViolationAdmin(ViewOnlyAdmin):
    list_display = ("session", "kind", "occurred_at", "counted")
    list_filter = ("kind", "counted", "session__competition")
    search_fields = ("session__user__participant__nickname", "session__user__username", "session__competition__title")
    list_select_related = ("session__user", "session__competition")
    date_hierarchy = "occurred_at"


@admin.register(Answer)
class AnswerAdmin(ViewOnlyAdmin):
    list_display = ("session", "question", "updated_at", "code_length")
    list_filter = ("session__competition",)
    search_fields = ("session__user__participant__nickname", "session__user__username", "question__title", "code")
    list_select_related = ("session__user", "session__competition", "question")

    @admin.display(description="Characters")
    def code_length(self, obj):
        return len(obj.code)


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    """Everyone who joined a game. Rename a nickname here if it is inappropriate."""

    list_display = ("nickname", "competition", "user", "joined_at")
    list_filter = ("competition",)
    search_fields = ("nickname", "user__username")
    list_select_related = ("competition", "user")
    readonly_fields = ("user", "competition", "joined_at")
    fields = ("nickname", "competition", "user", "joined_at")

    def has_add_permission(self, request):
        return False


@admin.register(AdminAction)
class AdminActionAdmin(ViewOnlyAdmin):
    """Immutable audit trail of exam controls."""

    def has_delete_permission(self, request, obj=None):
        return False

    list_display = ("created_at", "kind", "session", "actor_name", "detail", "reason")
    list_filter = ("kind", "session__competition")
    search_fields = ("actor_name", "reason", "session__user__participant__nickname")
    list_select_related = ("session", "session__competition", "session__user", "session__user__participant")
    date_hierarchy = "created_at"
