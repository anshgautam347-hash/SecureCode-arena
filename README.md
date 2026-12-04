# SecureCode Arena (Stages 1–6 — Production-Hardened)

A Django 5.2 LTS coding competition and monitored examination platform with external Judge0 code execution, server-side scoring, real-time leaderboards, and full Stage 6 administrator controls.

## Implemented Features (Stages 1–6)

- **Stage 1 – Landing Page & Public Catalog**: Responsive landing page, competition status ordering (`Ongoing`, `Upcoming`, `Completed`), competition detail views, and staff-only draft previews.
- **Stage 2 – Competition Management**: Django Admin management for competitions, coding questions, difficulty levels, marks, execution limits (time/memory), and sample cases.
- **Stage 3 – Participant Joining & Monitored Exam Environment**: Kahoot-style 6-digit game PIN + per-competition unique nickname joining, server-enforced timers, fullscreen gate, browser-event violation indicators (`tab_hidden`, `fullscreen_exit`, `focus_lost`, `navigation_attempt`, `connection_gap`), CodeMirror editor, and local-storage + server autosave.
- **Stage 4 – External Judge0 Code Execution**: Isolated HTTP client (`judging/runner.py`) for Judge0 CE (`submit_batch` / `get_batch` with Base64 encoding), public practice runs (`Run`), full scored submissions (`Submit`), per-test-case snapshots, heuristic Memory Limit Exceeded detection, and `runner_unavailable` graceful handling (results are never simulated).
- **Stage 5 – Scoring & Leaderboards**: Server-side proportional weighted scoring, tie-breaking (total score, time to final score, fewer scored submissions), solved counts, staff preview, publishing controls, participant result & submission history views, and formula-injection-safe CSV export.
- **Stage 6 – Administrator Controls & Security Hardening**:
  - Grant fresh exam attempts while preserving previous attempts, answers, submissions, and violation history.
  - Extend participant time (1–240 minutes).
  - Pause and resume exams (freezes timer, blocks writes/runs, returns paused duration on resume).
  - Force-submit active exams.
  - Exclude/include participants from leaderboards with mandatory written reasons.
  - Immutable `AdminAction` audit trail (`Exam control log`) with staff permission checks (`change_examsession` required for mutations; deletion disabled in admin).
  - Strict `Content-Security-Policy` middleware (`script-src 'self'` on public/exam routes, scoped policy on `/admin/`), security headers, atomic rate-limiting, row-level locking (`select_for_update`), and `/healthz/` health check.

## Technology Stack

- **Backend**: Python 3.11+ / 3.14, Django 5.2 LTS (`>=5.2.8,<5.3`)
- **Production Server & Static Files**: Gunicorn, WhiteNoise (`CompressedManifestStaticFilesStorage`)
- **Database**: SQLite (local development) or PostgreSQL via `DATABASE_URL` (`psycopg[binary]`)
- **Code Execution**: External Judge0 CE 1.13.1 (`deploy/judge0/docker-compose.yml`) using Python stdlib `urllib`
- **Frontend**: Vanilla JavaScript (`competitions/static/competitions/main.js`, `exams/static/exams/exam.js`), vendored CodeMirror, custom CSS

## Project Architecture

```text
securecode_arena/   # Project settings, URLs (/healthz/), CSP middleware, security & hardening tests
competitions/       # Competition & CodingQuestion models, landing/detail views, shared base templates & CSS/JS
exams/              # Participant, ExamSession, Violation, Answer, AdminAction models, controls, exam lifecycle & JS
judging/            # Language, QuestionTestCase, Submission, CaseResult models, Judge0Client, scoring & management commands
results/            # Standings calculation, participant results, public leaderboard, admin standings & CSV export
deploy/judge0/      # Self-hosted Judge0 CE Docker Compose configuration & guide
```

## Local Installation & Development

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py seed_demo_data
python manage.py seed_judging_demo
python manage.py check
python manage.py runserver
```

Open `http://127.0.0.1:8000/` and `http://127.0.0.1:8000/admin/`.

## Environment Variables

Copy `.env.example` to `.env` (git-ignored) for local development, or set these in your hosting environment:

| Variable | Purpose | Default (Dev) |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | Cryptographic signing key (required, 32+ chars when `DJANGO_DEBUG=0`) | Local dev placeholder |
| `DJANGO_DEBUG` | Enable debug mode (`1`/`0`) | `1` |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated allowed hostnames | `localhost,127.0.0.1,[::1]` |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Comma-separated HTTPS origins for CSRF (e.g. `https://arena.example.com`) | Empty |
| `DATABASE_URL` | PostgreSQL connection URI (`postgresql://user:pass@host:5432/db?sslmode=require`) | Unset (SQLite `db.sqlite3`) |
| `DJANGO_SSL_REDIRECT` | Redirect HTTP to HTTPS when `DJANGO_DEBUG=0` | `1` |
| `DJANGO_HSTS_SECONDS` | HSTS max-age in seconds when `DJANGO_DEBUG=0` | `3600` |
| `DJANGO_TRUST_PROXY_SSL` | Trust `X-Forwarded-Proto: https` from reverse proxy | `1` |
| `DJANGO_TRUST_X_FORWARDED_FOR` | Use `X-Forwarded-For` for PIN rate limiting behind a proxy | `0` |
| `DJANGO_CACHE_TABLE` | Optional DB cache table name (`manage.py createcachetable`) | Unset (`LocMemCache`) |
| `JUDGE0_URL` | Base `http://` or `https://` URL of Judge0 server | Empty (runner disabled) |
| `JUDGE0_AUTH_TOKEN` | Secret token sent to Judge0 | Empty |
| `JUDGE0_AUTH_HEADER` | Header name for Judge0 token (`X-Auth-Token` or `X-RapidAPI-Key`) | `X-Auth-Token` |
| `JUDGE0_EXTRA_HEADERS` | Optional JSON object of extra headers | `{}` |

## Judge0 Setup

Untrusted code is never executed inside Django. Configure an external Judge0 instance:

1. **Self-hosted**: See `deploy/judge0/README.md` and `deploy/judge0/docker-compose.yml` (binds to `127.0.0.1:2358` with token auth).
2. **Hosted (e.g. RapidAPI)**: Set `JUDGE0_URL`, `JUDGE0_AUTH_HEADER`, `JUDGE0_AUTH_TOKEN`, and `JUDGE0_EXTRA_HEADERS`.

Verify connectivity and language IDs:

```bash
python manage.py check_runner
python manage.py check_runner --smoke
python manage.py sync_languages --apply
```

## Running Tests

```bash
python manage.py test
python manage.py check --deploy
```

## Production Deployment

### Docker

```bash
docker build -t securecode-arena .
docker run -p 8000:8000 --env-file .env securecode-arena
```

### Render

A `render.yaml` Blueprint is included at the repository root. Connect the repository in Render, set `JUDGE0_URL` and `JUDGE0_AUTH_TOKEN` in the dashboard, and Render will provision PostgreSQL, run `collectstatic` and `migrate`, start Gunicorn (`gunicorn.conf.py`), and monitor `/healthz/`.

### Manual Gunicorn

```bash
export DJANGO_DEBUG=0
export DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(50))')"
python manage.py migrate --noinput
python manage.py collectstatic --noinput
gunicorn securecode_arena.wsgi:application -c gunicorn.conf.py
```

## Known Limitations & External Requirements

- **External Judge0 Required**: Without a reachable `JUDGE0_URL`, submissions are marked `Runner unavailable` and are never simulated.
- **Browser Monitoring**: Fullscreen, focus, and visibility checks are browser-level indicators for human review, not OS-level lockdown.
- **Rate-Limit Persistence**: By default `LocMemCache` is per-process and resets on restart. Set `DJANGO_CACHE_TABLE` (after running `python manage.py createcachetable`) for multi-worker persistence without Redis.
- **Periodic Cleanup Commands**: Run `python manage.py finalize_expired_sessions` and `python manage.py process_pending_submissions` via cron/scheduled jobs if participants abandon sessions before completion.
