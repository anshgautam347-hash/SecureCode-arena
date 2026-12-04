"""Settings for SecureCode Arena (Stages 1-6, development & production)."""
import importlib.util
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(path):
    """Read KEY=VALUE lines from an optional, git-ignored .env file. Real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _database_from_env():
    """Parse DATABASE_URL (PostgreSQL) or fall back to local SQLite."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    parsed = urlparse(url)
    if parsed.scheme in ("postgres", "postgresql"):
        options = {}
        qs = parse_qs(parsed.query)
        if "sslmode" in qs and qs["sslmode"]:
            options["sslmode"] = qs["sslmode"][0]
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(parsed.path.lstrip("/")),
            "USER": unquote(parsed.username or ""),
            "PASSWORD": unquote(parsed.password or ""),
            "HOST": parsed.hostname or "localhost",
            "PORT": str(parsed.port or 5432),
            "CONN_MAX_AGE": int(os.environ.get("DJANGO_DB_CONN_MAX_AGE", "60")),
            "OPTIONS": options,
        }
    if parsed.scheme == "sqlite":
        db_path = unquote(parsed.path)
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": db_path if db_path else BASE_DIR / "db.sqlite3",
        }
    raise ValueError(f"Unsupported DATABASE_URL scheme: {parsed.scheme!r}")


_load_env_file(BASE_DIR / ".env")

# --- Environment-driven basics. The defaults are for LOCAL DEVELOPMENT ONLY. ---
_DEV_SECRET_KEY = "stage-1-local-development-only-do-not-use-in-production"   # public placeholder, not a credential
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", _DEV_SECRET_KEY)
DEBUG = _env_bool("DJANGO_DEBUG", default=True)
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1]").split(",")
    if h.strip()
]
CSRF_TRUSTED_ORIGINS = [
    o.strip()
    for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",")
    if o.strip()
]
TRUST_X_FORWARDED_FOR = _env_bool("DJANGO_TRUST_X_FORWARDED_FOR", default=False)

# Security headers & cookies
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

if not DEBUG:
    # Production mode: refuse the public development key and switch on secure cookies and HTTPS redirects.
    from django.core.exceptions import ImproperlyConfigured
    if SECRET_KEY == _DEV_SECRET_KEY or len(SECRET_KEY) < 32:
        raise ImproperlyConfigured("Set DJANGO_SECRET_KEY to a long random value before running with DJANGO_DEBUG=0.")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = _env_bool("DJANGO_SSL_REDIRECT", default=True)
    SECURE_REDIRECT_EXEMPT = [r"^healthz/$"]
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "3600"))   # raise gradually once HTTPS works
    SECURE_HSTS_INCLUDE_SUBDOMAINS = _env_bool("DJANGO_HSTS_INCLUDE_SUBDOMAINS", default=False)
    SECURE_HSTS_PRELOAD = _env_bool("DJANGO_HSTS_PRELOAD", default=False)
    if _env_bool("DJANGO_TRUST_PROXY_SSL", default=True):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "competitions.apps.CompetitionsConfig",
    "exams.apps.ExamsConfig",
    "judging.apps.JudgingConfig",
    "results",
]

_HAS_WHITENOISE = importlib.util.find_spec("whitenoise") is not None

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    *(["whitenoise.middleware.WhiteNoiseMiddleware"] if _HAS_WHITENOISE else []),
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "securecode_arena.middleware.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "securecode_arena.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "exams.context_processors.participant",
    ]},
}]
WSGI_APPLICATION = "securecode_arena.wsgi.application"
ASGI_APPLICATION = "securecode_arena.asgi.application"

DATABASES = {
    "default": _database_from_env(),
}

_CACHE_TABLE = os.environ.get("DJANGO_CACHE_TABLE", "").strip()
if _CACHE_TABLE:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": _CACHE_TABLE,
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "exams:login"
# Kahoot-style joining: a candidate enters the competition's PIN, then picks a nickname that is unique
# within that game. False: a taken nickname is refused. True: typing a taken nickname signs in as that
# participant (lets someone get back in after losing their browser session, but lets anyone who types
# the name take over that person's exam).
PARTICIPANT_NICKNAME_REJOIN = _env_bool("PARTICIPANT_NICKNAME_REJOIN", default=False)
JOIN_MAX_PIN_FAILURES = 20               # wrong PINs allowed per address ...
JOIN_PIN_FAILURE_WINDOW_SECONDS = 600    # ... within this many seconds
JOIN_MAX_NEW_PARTICIPANTS_PER_HOUR = 2000  # whole site, to stop mass sign-ups
LOGIN_REDIRECT_URL = "competitions:home"
LOGOUT_REDIRECT_URL = "competitions:home"

# Exam rules (Stage 3). All enforcement happens on the server.
EXAM_SUBMIT_GRACE_SECONDS = 5      # writes are still accepted this long after the deadline
EXAM_VIOLATION_DEDUPE_SECONDS = 3  # events closer together than this count as one violation
EXAM_CONNECTION_GAP_SECONDS = 90   # silence longer than this is logged for review (not counted)
EXAM_MAX_LOGGED_EVENTS = 200       # cap on stored events per session
EXAM_MAX_CODE_LENGTH = 20000       # maximum characters saved per answer

# --- Code judging (Stage 4) ---
# Code is NEVER run by this project. It is sent to an external Judge0 service. Configure it with
# environment variables (or a git-ignored .env file). With no JUDGE0_URL, submissions are recorded
# as "runner unavailable" and nothing is evaluated or scored: results are never simulated.
JUDGE0_URL = os.environ.get("JUDGE0_URL", "")
JUDGE0_AUTH_TOKEN = os.environ.get("JUDGE0_AUTH_TOKEN", "")                  # secret: keep out of source code
JUDGE0_AUTH_HEADER = os.environ.get("JUDGE0_AUTH_HEADER", "X-Auth-Token")    # RapidAPI uses X-RapidAPI-Key
try:
    JUDGE0_EXTRA_HEADERS = json.loads(os.environ.get("JUDGE0_EXTRA_HEADERS", "{}") or "{}")
except ValueError:
    JUDGE0_EXTRA_HEADERS = {}
JUDGE0_TIMEOUT_SECONDS = 10                  # per HTTP call to the runner
JUDGE_MIN_SECONDS_BETWEEN_SUBMISSIONS = 3    # per participant
JUDGE_MAX_SUBMISSIONS_PER_QUESTION = 60      # runs plus submissions, per participant per question
JUDGE_EVALUATION_TIMEOUT_SECONDS = 120       # give up waiting for a runner result after this long
JUDGE_MAX_OUTPUT_CHARS = 10000               # stored output per test case

# --- Results (Stage 5) ---
LEADERBOARD_MAX_ROWS = 200

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
if not DEBUG and _HAS_WHITENOISE:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOG_LEVEL = os.environ.get("DJANGO_LOG_LEVEL", "INFO" if not DEBUG else "WARNING").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        "django.security": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
    },
}
