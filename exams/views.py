import secrets
from functools import wraps
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.db import IntegrityError, transaction
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from competitions.models import Competition

from . import services
from .forms import NicknameForm, PinForm, StartExamForm
from .models import ExamSession, Participant
from .services import ExamError


# ---------------------------------------------------------------- joining a game (Kahoot style)
PIN_NOT_FOUND = "We couldn't find a game with that PIN. Check it and try again."
GAME_ENDED = "That game has already ended."
NICKNAME_TAKEN = "That nickname is already taken in this game. Pick another one."


def _client_ip(request):
    if getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
    return request.META.get("REMOTE_ADDR", "unknown")


def _joinable_competition(pin):
    """The competition for a PIN, or None. Drafts are invisible; ended games are reported separately."""
    return Competition.objects.filter(join_code=pin).exclude(status=Competition.Status.DRAFT).first()


def _safe_next(request, competition):
    """Only follow a `next` address that stays inside this competition."""
    candidate = request.POST.get("next") or request.GET.get("next") or ""
    prefix = f"/competitions/{competition.slug}/"
    if url_has_allowed_host_and_scheme(candidate, allowed_hosts={request.get_host()}) and candidate.startswith(prefix):
        return candidate
    return ""


def join_pin(request):
    """Step 1: enter the game PIN."""
    form = PinForm(request.POST if request.method == "POST" else None)
    status = 200
    if request.method == "POST":
        key = "join-pin-failures:" + _client_ip(request)
        limit = getattr(settings, "JOIN_MAX_PIN_FAILURES", 20)
        window = getattr(settings, "JOIN_PIN_FAILURE_WINDOW_SECONDS", 600)
        if cache.get(key, 0) >= limit:
            form.add_error(None, f"Too many wrong PINs. Please wait {window // 60} minutes and try again.")
            status = 429
        elif form.is_valid():
            competition = _joinable_competition(form.cleaned_data["pin"])
            if competition is None:
                cache.add(key, 0, window)
                try:
                    cache.incr(key)
                except ValueError:
                    cache.set(key, 1, window)
                form.add_error("pin", PIN_NOT_FOUND)
            elif competition.status == Competition.Status.COMPLETED:
                form.add_error("pin", GAME_ENDED)
            else:
                target = reverse("exams:join", args=[competition.join_code])
                nxt = request.POST.get("next") or request.GET.get("next") or ""
                if not url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) or not nxt.startswith("/"):
                    nxt = ""
                return redirect(f"{target}?next={quote(nxt)}" if nxt else target)
    return render(request, "exams/login.html", {
        "form": form, "next": request.POST.get("next") or request.GET.get("next") or "",
    }, status=status)


def join_nickname(request, pin):
    """Step 2: choose a nickname, unique within the game. Creates the participant and lets them in."""
    competition = _joinable_competition(pin)
    if competition is None or competition.status == Competition.Status.COMPLETED:
        return redirect("exams:login")
    start_url = reverse("exams:start", args=[competition.slug])

    # Still signed in as a participant of THIS game on this browser: just carry on.
    if request.user.is_authenticated and Participant.objects.filter(user=request.user, competition=competition).exists():
        return redirect(_safe_next(request, competition) or start_url)

    allow_rejoin = getattr(settings, "PARTICIPANT_NICKNAME_REJOIN", False)
    form = NicknameForm(request.POST if request.method == "POST" else None)
    status = 200
    if request.method == "POST" and form.is_valid():
        nickname = form.cleaned_data["nickname"]
        existing = Participant.objects.select_related("user").filter(
            competition=competition, nickname_key=Participant.key_for(nickname)).first()
        if existing is not None:
            if allow_rejoin and existing.user.is_active:
                login(request, existing.user, backend="django.contrib.auth.backends.ModelBackend")
                return redirect(_safe_next(request, competition) or start_url)
            form.add_error("nickname", NICKNAME_TAKEN)
        else:
            key = "new-participants:" + timezone.now().strftime("%Y%m%d%H")
            cache.add(key, 0, 3600)
            if cache.incr(key) > getattr(settings, "JOIN_MAX_NEW_PARTICIPANTS_PER_HOUR", 2000):
                form.add_error(None, "Too many people joined in the last hour. Please try again later.")
                status = 429
            else:
                user = _create_participant(competition, nickname)
                if user is None:
                    form.add_error("nickname", NICKNAME_TAKEN)       # someone took it a moment ago
                else:
                    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
                    return redirect(_safe_next(request, competition) or start_url)
    return render(request, "exams/join.html", {
        "form": form, "competition": competition, "next": request.POST.get("next") or request.GET.get("next") or "",
        "rejoin": allow_rejoin,
    }, status=status)


def _create_participant(competition, nickname):
    """An internal password-less account plus the participant record. None if the nickname is already taken."""
    User = get_user_model()
    user = User(username=f"p{competition.pk}-{secrets.token_hex(5)}", first_name=nickname[:150])
    user.set_unusable_password()
    try:
        with transaction.atomic():
            user.save()
            Participant.objects.create(user=user, competition=competition, nickname=nickname)
    except IntegrityError:
        return None
    return user


# ---------------------------------------------------------------- helpers
def _public_competition(slug):
    return get_object_or_404(Competition.objects.exclude(status=Competition.Status.DRAFT), slug=slug)


def _session_or_none(user, competition):
    """The participant's CURRENT attempt (attempts an administrator replaced are never used)."""
    return (
        ExamSession.objects.select_related("competition", "user")
        .filter(user=user, competition=competition, superseded_at__isnull=True)
        .first()
    )


def ajax_login_required(view):
    """Like login_required, but answers API calls with JSON instead of a redirect."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "auth", "message": "Please sign in again."}, status=401)
        return view(request, *args, **kwargs)

    return wrapper


def _error(exc, session=None):
    body = {"error": exc.code, "message": exc.message}
    if session is not None:
        body["state"] = services.state_payload(session)
    return JsonResponse(body, status=exc.http_status)


def _load_session(request, slug):
    """The signed-in user's own session. There is no way to name someone else's."""
    competition = _public_competition(slug)
    session = _session_or_none(request.user, competition)
    if session is None:
        raise ExamError("no_session", "You have not started this exam.", 404)
    now = timezone.now()
    services.sync_session(session, now)
    services.touch(session, now)
    return session


def _api(view):
    """Wrap an endpoint: login required, never cached, rule violations become JSON errors."""

    @wraps(view)
    @ajax_login_required
    @never_cache
    def wrapper(request, slug, **kwargs):
        session = None
        try:
            session = _load_session(request, slug)
            return view(request, session, **kwargs)
        except ExamError as exc:
            return _error(exc, session)

    return wrapper


# ---------------------------------------------------------------- pages
@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def start(request, slug):
    competition = _public_competition(slug)
    now = timezone.now()
    session = _session_or_none(request.user, competition)
    if session:
        services.sync_session(session, now)
        needs_consent = session.is_active and session.consented_at is None      # a fresh attempt granted by an admin
        if session.is_finished or (session.is_active and not needs_consent):
            return redirect("exams:exam", slug=slug)

    eligibility = services.check_eligibility(request.user, competition, now, session)
    form = StartExamForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and eligibility.ok and form.is_valid():
        try:
            if session is not None:                       # accept the notice for the fresh attempt
                with transaction.atomic():
                    locked = ExamSession.objects.select_for_update().get(pk=session.pk)
                    if locked.superseded_at is not None:
                        raise ExamError("superseded", "A newer attempt was granted. Please reload.", 409)
                    locked.consented_at = now
                    locked.save(update_fields=["consented_at"])
            else:
                services.create_session(request.user, competition, now)
        except ExamError as exc:
            eligibility = services.Eligibility(False, exc.code, exc.message)
        else:
            return redirect("exams:exam", slug=slug)

    return render(request, "exams/start.html", {
        "competition": competition,
        "eligibility": eligibility,
        "form": form,
        "question_count": competition.questions.count(),
        "total_marks": sum(competition.questions.values_list("marks", flat=True)),
        "fresh_attempt": session is not None and session.attempt_number > 1,
        "active_nav": "competitions",
    })


@login_required
@never_cache
@require_GET
def exam(request, slug):
    competition = _public_competition(slug)
    session = _session_or_none(request.user, competition)
    if session is None:
        return redirect("exams:start", slug=slug)

    now = timezone.now()
    services.sync_session(session, now)
    if session.is_finished:
        answered = session.answers.exclude(code="").count()
        return render(request, "exams/finished.html", {
            "competition": competition,
            "session": session,
            "answered": answered,
            "question_count": competition.questions.count(),
            "violations_counted": session.counted_violations(),
            "active_nav": "competitions",
        })

    if session.consented_at is None:      # a fresh attempt: accept the monitoring notice first
        return redirect("exams:start", slug=slug)
    services.touch(session, now)
    config = {
        "csrfToken": get_token(request),
        "storageKey": f"sca-exam-{session.pk}",          # one browser backup per attempt, never shared between attempts
        "examUrl": reverse("exams:exam", args=[slug]),
        "urls": {
            "state": reverse("exams:state", args=[slug]),
            "begin": reverse("exams:begin", args=[slug]),
            "questions": reverse("exams:questions", args=[slug]),
            "violation": reverse("exams:violation", args=[slug]),
            "submit": reverse("exams:submit", args=[slug]),
            "answerTemplate": reverse("exams:answer", args=[slug, 0]),
            "judging": reverse("judging:overview", args=[slug]),
            "runTemplate": reverse("judging:run", args=[slug, 0]),
            "submitTemplate": reverse("judging:submit", args=[slug, 0]),
            "submissionTemplate": reverse("judging:submission", args=[slug, 0]),
        },
        "state": services.state_payload(session, now),
        "maxCodeLength": getattr(settings, "EXAM_MAX_CODE_LENGTH", 20000),
        "syncSeconds": 15,
    }
    return render(request, "exams/exam.html", {"competition": competition, "config": config})


# ---------------------------------------------------------------- JSON endpoints
@_api
@require_GET
def state(request, session):
    return JsonResponse({"state": services.state_payload(session)})


@_api
@require_POST
def begin(request, session):
    if request.POST.get("fullscreen") != "1":
        raise ExamError("fullscreen_required", "Enter fullscreen mode to begin the exam.", 400)
    services.begin_session(session)
    return JsonResponse({"state": services.state_payload(session)})


@_api
@require_GET
def questions(request, session):
    services.require_running(session)
    return JsonResponse({
        "questions": services.questions_payload(session),
        "state": services.state_payload(session),
    })


@_api
@require_POST
def answer(request, session, question_id):
    saved = services.save_answer(
        session, question_id, request.POST.get("code", ""), language=request.POST.get("language", "")
    )
    return JsonResponse({"saved": True, "saved_at": saved.updated_at.isoformat(), "state": services.state_payload(session)})


@_api
@require_POST
def violation(request, session):
    recorded = services.record_violation(
        session, request.POST.get("kind", ""), request.POST.get("detail", "")
    )
    return JsonResponse({"recorded": recorded is not None, "state": services.state_payload(session)})


@_api
@require_POST
def submit(request, session):
    services.submit_session(session)
    return JsonResponse({"state": services.state_payload(session)})
