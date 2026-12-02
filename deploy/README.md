# Running the API and the batch worker as services

Two long-lived processes do the batch work:

- `api/main.py` — FastAPI. Serves login, FITS upload, batch submission, job
  monitoring and archive download.
- `scripts/run_worker.py` — the queue worker. Claims jobs, runs the pipeline,
  archives the results and sends one email per batch. Streamlit only submits and
  monitors, so closing the tab does not stop a job.

Start **one** worker per database — see "Why one worker" below.

The checked-in units are `rpp-api.service` and `rpp-worker.service`; both assume
the project at `/opt/rpp` and the account `rpp`. `install-systemd.sh` rewrites
those two values (and the API bind address) for the real host, so on a Linux box
the whole thing is one command.

## Linux, single command

```bash
sudo ./deploy/install-systemd.sh --dry-run          # review the rendered units
sudo ./deploy/install-systemd.sh                    # install, enable, start
```

What it does, in order:

1. resolves the checkout (this script's parent directory) and the account that
   owns it, unless `--project-dir` / `--user` say otherwise;
2. checks `<project>/.venv/bin/python` can `import uvicorn` and `import
   sqlalchemy` before installing anything that would crash-loop;
3. renders both units into `/etc/systemd/system/`, replacing the project path,
   `User=`, `Group=`, the interpreter in `ExecStart=` and, for the API,
   `--host/--port`;
4. creates `/etc/rpp/rpp-api.env` and `/etc/rpp/rpp-worker.env` from the
   `*.env.example` files **once** — an existing file is never overwritten, since
   it may hold an SMTP password;
5. inspects the database: a `users.db` whose `analysis_jobs` lacks `batch_id`
   predates the batch feature and is reported with the exact migration command
   (it is not run automatically);
6. `systemctl daemon-reload`, `enable`, `restart`, then a short `status`.

Useful options (`--help` lists all): `--units worker|api`, `--api-host`,
`--api-port`, `--python`, `--no-start`, `--dry-run`.

Re-running is safe: it updates the unit files, keeps the env files and restarts
the services.

The migration it may point you at is:

```bash
sudo -u rpp /opt/rpp/.venv/bin/python /opt/rpp/scripts/migrate_batch_jobs.py \
    --db-path /opt/rpp/users.db
```

It backs the database up first (`legacy_backup_<timestamp>.db`), refuses to touch
non-empty queue tables without `--force`, and is a no-op on a database that is
already migrated.

## Linux, by hand

Equivalent to the script, for a host where it cannot run:

```bash
sudo install -m 644 deploy/rpp-worker.service deploy/rpp-api.service /etc/systemd/system/
sudo install -d -m 750 /etc/rpp
sudo install -m 640 -g rpp deploy/rpp-worker.env.example /etc/rpp/rpp-worker.env
sudo install -m 640 -g rpp deploy/rpp-api.env.example /etc/rpp/rpp-api.env
sudo -e /etc/rpp/rpp-worker.env /etc/rpp/rpp-api.env   # set paths, CORS, SMTP
sudo systemctl daemon-reload
sudo systemctl enable --now rpp-api rpp-worker
sudo systemctl status rpp-api rpp-worker
journalctl -u rpp-worker -f
```

Then edit the two unit files if the project is not at `/opt/rpp` and the
services do not run as `rpp` (`/opt/rpp` appears in `Documentation=` and
`ExecStart=`; `User=`/`Group=` are one line each).

## Windows (NSSM)

NSSM wraps the interpreter as a service, which is the closest equivalent of the
unit above. Run these from an elevated shell:

```bat
nssm install RPPWorker C:\rpp\.venv\Scripts\python.exe
nssm set RPPWorker AppParameters "C:\rpp\scripts\run_worker.py --job-timeout 1800 --poll-seconds 5"
nssm set RPPWorker AppDirectory C:\rpp
nssm set RPPWorker AppStdout C:\rpp\logs\worker.out.log
nssm set RPPWorker AppStderr C:\rpp\logs\worker.err.log
nssm set RPPWorker AppRotateFiles 1
nssm set RPPWorker AppRotateBytes 10485760
nssm set RPPWorker AppExit Default Restart
nssm set RPPWorker AppRestartDelay 10000
nssm set RPPWorker AppPriority BELOW_NORMAL_PRIORITY_CLASS
nssm set RPPWorker AppEnvironmentExtra RPP_RESULTS_ROOT=D:\rpp_results RPP_MIN_FREE_DISK_BYTES=5368709120
nssm start RPPWorker

:: Same pattern for the API, one process, loopback bind
nssm install RPPApi C:\rpp\.venv\Scripts\python.exe
nssm set RPPApi AppParameters "-m uvicorn api.main:app --host 127.0.0.1 --port 8000"
nssm set RPPApi AppDirectory C:\rpp
nssm set RPPApi AppExit Default Restart
nssm start RPPApi
```

One caveat specific to Windows: `SIGALRM` does not exist there, so `--job-timeout`
is not enforced per job. A hung job is recovered by the heartbeat instead — a
`RUNNING` job whose heartbeat is older than 3x the poll interval is requeued, and
after `--max-attempts` (3) it fails with an explanatory event. Do not lower
`--poll-seconds` below the heartbeat's tolerance without re-reading
`docs/batch_resume.md` section 5.

## Environment variables

The API and the worker read the same path settings, so keep the two env files in
sync; `SMTP_*` is needed by both (recovery mail from the API, batch summaries
from the worker).

| Variable | Default | Effect |
|---|---|---|
| `RPP_DB_PATH` | `<project>/users.db` (`users_dev.db` when `APP_ENV=development`) | SQLite file the worker and the API share. |
| `RPP_RESULTS_ROOT` | `<project>/../rpp_results` | Where archives, scratch directories and the ZIP rows resolve. |
| `RPP_FITS_ROOT` | `<project>/../rpp_data/fits` | Pristine uploads and the WCS copies. |
| `RPP_MIN_FREE_DISK_BYTES` | `2147483648` (2 GiB) | **Worker.** Free space required on the results volume before a job is claimed; `0` disables the check. A full disk then leaves jobs `QUEUED` instead of failing them one by one. |
| `RPP_APP_URL` | unset | **Worker.** Adds a "Details" link to the batch email. |
| `RPP_MAX_UPLOAD_MB` | `500` | **API.** Largest accepted single FITS upload. |
| `RPP_MAX_QUEUED_JOBS_PER_USER` | `50` | **API.** Per-user ceiling on queued images; `POST /api/batches` answers `429` above it. |
| `RPP_CORS_ORIGINS` | the four local development origins | **API.** Comma-separated origins allowed to call the API; the Streamlit origin must be listed. |
| `SMTP_SERVER`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS_ENCODED` | unset | `SMTP_PASS_ENCODED` is base64 of the password. With `SMTP_USER`/`SMTP_PASS_ENCODED` empty, `is_configured()` is false and `try_send_email` returns false: the worker records a `notify_failed` job event and the batch still finishes normally. |

## Stopping and restarting

`rpp-worker` handles `SIGTERM` by finishing the job in flight and then exiting,
so `systemctl restart rpp-worker` on an idle worker is immediate and never
truncates a result. `TimeoutStopSec=120` bounds the wait: if a job is still
running after two minutes systemd kills the worker, the row stays `RUNNING`, and
the heartbeat requeue re-runs that image after the restart (a retry is consumed
only when the job keeps dying). `rpp-api` stops in under 30 seconds.

## Why one worker

Claiming is safe in principle (`BEGIN IMMEDIATE` plus
`UPDATE ... WHERE id = ? AND status = 'QUEUED'`), but three things assume a
single process:

- the requeue rule treats a heartbeat older than 3x the poll interval as a dead
  process, so two workers with different `--poll-seconds` can steal live jobs;
- a job's scratch directory is deterministic (`batch_<n>/job_<id>`), so two
  runs of the same job would collide;
- analysis is CPU/memory-bound, so a second process buys throughput only on a
  host with cores and RAM to spare.

If throughput ever matters more than that, the change is a `--worker-id` column
and per-worker heartbeat comparison, not a second `ExecStart`.

## Health check

```bash
# Queue depth, oldest waiting image, worker heartbeat age (authenticated)
curl -s -u "$RPP_USER:$RPP_PASS" http://127.0.0.1:8000/api/queue/stats
# -> {"queued":3,"running":1,...,"oldest_queued_age_seconds":480,
#     "last_heartbeat_age_seconds":12,"batches_awaiting_notification":0}
# `batches_awaiting_notification` must return to 0 within one poll interval;
# a value that persists means the worker is not running its closing sweep.

# Is the queue moving? (the oldest QUEUED job should not stay at the top)
sqlite3 /opt/rpp/users.db \
  "SELECT status, COUNT(*) FROM analysis_jobs GROUP BY status;"

# Is the disk pre-check tripping? This line is printed at most once a minute.
journalctl -u rpp-worker | grep -i "free"

# Did the API create its tables and can it answer?
curl -s http://127.0.0.1:8000/docs > /dev/null && echo "api up"
```
