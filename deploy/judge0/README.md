# Self-hosted Judge0 for SecureCode Arena

Judge0 is the separate service that actually runs candidates' code. SecureCode Arena never runs it itself.
This folder starts Judge0 CE (version 1.13.1) with Docker Compose.

**I could not run Docker where this was written, so this setup has never been started by me.** The files follow
Judge0's published Compose layout. Test it with the steps below before any real event.

## What you need

- A computer or server with **Docker** (Docker Desktop on Windows or Mac, or Docker Engine on Linux) and the `docker compose` command.
- Preferably a **Linux machine dedicated to Judge0** (a small cloud server works). Judge0's sandbox needs privileged containers.
- 2 CPU cores and 2 GB of memory or more. Each worker runs one submission at a time.

## Start it

```powershell
cd deploy\judge0
copy judge0.conf.example judge0.conf
notepad judge0.conf        # replace the three CHANGE_ME values with long random secrets
docker compose up -d db redis
# wait about 10 seconds
docker compose up -d
```

Check that it answers (use your token):

```powershell
curl.exe -H "X-Auth-Token: YOUR_TOKEN" http://localhost:2358/about
```

## Connect SecureCode Arena

In the project folder, create a `.env` file (or set environment variables):

```
JUDGE0_URL=http://localhost:2358
JUDGE0_AUTH_HEADER=X-Auth-Token
JUDGE0_AUTH_TOKEN=YOUR_TOKEN
```

Then run, in this order:

```powershell
.\.venv\Scripts\python.exe manage.py check_runner                 # reachable? which languages does it offer?
.\.venv\Scripts\python.exe manage.py sync_languages               # shows the plan: the REAL language IDs from your Judge0
.\.venv\Scripts\python.exe manage.py sync_languages --apply       # saves them
.\.venv\Scripts\python.exe manage.py check_runner --smoke         # runs a tiny "print ok" program in every language
```

`--smoke` is the real proof: if every language prints PASS, the sandbox, compilers and interpreters all work.
Language IDs differ between Judge0 versions, which is why they are read from your server instead of being assumed.

## Security

- The Compose file publishes Judge0 on `127.0.0.1` only. **Never** publish port 2358 to the internet.
  If Django runs on a different machine, put them on a private network or use a firewall that only allows Django's address.
- Always set `AUTHN_TOKEN`. Without it anyone who can reach the port can run code on your machine.
- `privileged: true` gives the containers wide powers (Judge0 requires it for its sandbox). Do not run anything else
  important on the same machine, and keep Docker and Judge0 updated.
- Keep `judge0.conf` and `.env` private. They are git-ignored.
- Judge0's isolation is what protects you from hostile code. Treat it as a security boundary you must keep patched.

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `check_runner` says "could not be reached" | Containers not running (`docker compose ps`), wrong `JUDGE0_URL`, or a firewall. |
| "rejected our credentials" | `JUDGE0_AUTH_TOKEN` does not match `AUTHN_TOKEN` in `judge0.conf`. |
| Smoke test: every language fails, status 13 (internal error) | Often the sandbox cannot start. Judge0 1.13.x is reported to need **cgroup v1**; hosts and Docker Desktop/WSL 2 setups that use cgroup v2 can fail. On Linux the commonly reported fix is to boot with `systemd.unified_cgroup_hierarchy=0`. Check Judge0's own issue tracker for your platform. |
| Smoke test: only compiled languages fail | Compilation needs more time or memory; raise the limits in `judge0.conf`, or check the worker logs. |
| Submissions stay "queued" | The worker is not running or cannot reach Redis: `docker compose logs worker`. |
| Everything is slow | Add CPU cores, or run more workers (`docker compose up -d --scale worker=2`). |

Useful commands: `docker compose ps`, `docker compose logs -f worker`, `docker compose down` (stop; add `-v` to wipe its data).
