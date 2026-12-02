# Batch Analysis — Resume Document

**Purpose.** Everything needed to pick this feature up later without re-reading
the whole design or the conversation that produced it.

**Status.** Phases 1–7 of `docs/batch_analysis_design.md` are implemented
(extraction, schema, worker, routes, email, batch page). The **interactive
Streamlit page was deliberately not modified**, so the existing pipeline is
untouched. The whole upload → queue → worker → archive → download chain has been
exercised end to end on a synthetic FITS frame (§6) and the batch page renders
headlessly without errors. Nothing is committed or pushed.

Companion documents:

- `docs/batch_analysis_design.md` — the authoritative design, risks and phases.
- `docs/batch_resume.md` — this file: what exists, how to run it, what is left.

---

## 1. What the feature does

1. A logged-in user opens **Batch Analysis** (`pages/batch.py`), selects several
   FITS images and one shared parameter set, and presses *Queue batch analysis*.
2. Each image is uploaded with `POST /api/upload/fits` (idempotent), then
   `POST /api/batches` creates one `analysis_jobs` row per image.
3. `scripts/run_worker.py` runs in its own process, claims jobs atomically and
   calls `src/analysis_service.run_analysis()`, which never touches Streamlit.
4. Each successful run writes the `_wcs.fits` copy under
   `rpp_data/fits/private_v2/user_<id>/`, a monthly ZIP under
   `rpp_results/private_v2/user_<id>/YYYY/MM/`, the `zip_archives` /
   `wcs_fits_files` / association rows.
5. When the last job in a batch reaches a terminal state the worker sends **one**
   summary email (if the batch opted in) and stamps `notified_at`.
6. The page's 5-second `st.fragment` refresh shows progress and offers the
   finished ZIPs. The user may close the tab at any time.

```
Streamlit (pages/batch.py)        FastAPI                     worker (scripts/run_worker.py)
upload + submit  ─────────────►  fits_files, analysis_batches,
                                 analysis_jobs (QUEUED)
monitor (fragment) ◄───────────  GET /api/batches[/id], /api/jobs/{id}
                                                            BEGIN IMMEDIATE → claim
                                                            run_analysis()
                                                            ZIP → results, DB rows
                                                            one email per batch
download ◄──────────────────────  GET /api/archives/{id}/download
```

---

## 2. Files

### New

| File | Responsibility |
|---|---|
| `src/analysis_service.py` | Streamlit-free `run_analysis()`, `AnalysisParameters`, `AnalysisResult`, progress reporter. No DB writes. |
| `api/batch_routes.py` | `/api/batches`, `/api/batches/{id}`, `/api/jobs/{id}`, `/api/archives`, `/api/archives/{id}/download`. |
| `api/notifications.py` | Shared SMTP transport: `send_email` (raises), `try_send_email` (never raises), `is_configured`. |
| `scripts/run_worker.py` | Queue worker: claim, heartbeat, retry, timeout, archive, email. |
| `scripts/migrate_batch_jobs.py` | Drops/recreates `analysis_jobs` + `job_events`, creates `analysis_batches`. |
| `scripts/capture_golden_baselines.py` | Golden-file capture/verify/compare harness (needs real FITS data). |
| `pages/batch.py` | Upload, review table, submit, live monitor, ZIP download. |
| `tests/test_batch_api.py` | Route contract tests (14), including the configurable queue cap. |
| `tests/test_batch_worker.py` | Worker tests with a stub runner (22), including the `SIGTERM` drain. |
| `tests/test_analysis_service.py` | Service contract/event tests (21), including the coordinate overrides. |
| `tests/test_batch_jobs_schema.py` | ORM schema + migration tests (13), including a legacy-database rehearsal through the ORM. |
| `tests/test_fits_upload_idempotency.py` | Duplicate upload behaviour (5). |
| `tests/test_notifications.py` | SMTP extraction (14). |
| `tests/test_golden_baselines.py` | Harness self-tests (13). |
| `tests/test_batch_page.py` | `AppTest` end-to-end of `pages/batch.py` with a stubbed API client (1). |
| `tests/test_batch_smoke.py` | Queue smoke test: two uploads → `POST /api/batches` → real worker loop (stub science) → both archives listed, downloadable and distinct. |
| `deploy/rpp-worker.service` | systemd unit for the worker (one process, `nice`, `MemoryMax`, restart limits, `SIGTERM` drain). |
| `deploy/rpp-api.service` | systemd unit for the FastAPI backend (single uvicorn process, loopback bind). |
| `deploy/install-systemd.sh` | One-command installer for both units: renders paths/account, seeds the env files once, warns about a legacy queue schema. |
| `deploy/rpp-{worker,api}.env.example` | Environment files installed as `/etc/rpp/rpp-{worker,api}.env`. |
| `deploy/README.md` | Install/runbook for systemd and NSSM, env-var table, stop semantics, why one worker, health check. |

### Modified

| File | Change |
|---|---|
| `api/main.py` | Idempotent `upload_fits` (`200` + `duplicate: true`), recovery email delegates to `api/notifications.py`, includes `batch_router`. |
| `api/models.py` | `AnalysisBatch`; `AnalysisJob` gains `batch_id`, `progress`, `current_step`, `worker_id`, `heartbeat_at`, `attempt_count`, `archive_id`, `started_at`, `notified_at`; drops `uq_job_file_created`. |
| `api/schemas.py` | `FitsUploadResponse.duplicate`; batch/job/archive schemas. |
| `api/config.py` | `RESULTS_ROOT` (`rpp_results`, overridable with `RPP_RESULTS_ROOT`) and `MAX_QUEUED_JOBS_PER_USER` (`RPP_MAX_QUEUED_JOBS_PER_USER`, default 50). |
| `pages/api_client.py` | `upload_fits`, `submit_batch`, `list_batches`, `get_batch`, `download_archive`. |
| `pages/app.py` | Interactive analysis now calls `run_analysis()` (see §8.4); imports trimmed to what the page still uses. |
| `src/analysis_service.py` | `AnalysisResult.header` + `astrometry_notes`, `summary["astrometry"]`, `ra_override`/`dec_override`, PSF merge kept on the instrumental export paths, closing "Processing completed" log line written before archiving. |
| `scripts/run_worker.py` | `SIGTERM` sets a stop flag (`request_stop`), so a service restart finishes the job in flight. |
| `tests/test_analysis_service.py` | Two coordinate-override tests added. |
| `tests/test_wcs_integrity.py` | AppTest specs stub the new seam (`src.analysis_service`) and read per-stage messages from the archived log. |
| `tests/test_robustness_ingestion.py` | Two tests updated from the old `409` contract to `200` + `duplicate`. |

---

## 3. Contracts to remember

### Job status storage

`JobStatus` is a SQLAlchemy `SAEnum`, which persists **enum names**:

```
QUEUED, RUNNING, SUCCEEDED, FAILED
```

Raw SQL in the worker compares against these names (constants
`run_worker.QUEUED` …). Comparing against lowercase values silently matches
nothing — this caused a real bug during implementation. The DDL default in
`scripts/migrate_batch_jobs.py` and the ORM `server_default` are now `'QUEUED'`.

### API

| Route | Notes |
|---|---|
| `POST /api/upload/fits` | `201` new, `200` + `duplicate: true` for identical bytes of the same user. Temp copy is removed on a hit. |
| `POST /api/batches` | `{fits_ids, parameters, label, notify}` → `{batch_id, job_ids, queued, queue_position}`. `201`. |
| `GET /api/batches` | Caller's 50 newest batches with counters. |
| `GET /api/batches/{id}` | Batch counters + per-image rows. |
| `GET /api/jobs/{id}` | Job, stored parameters, last 50 `JobEvent`s. |
| `GET /api/archives` | Caller's ZIPs. |
| `GET /api/archives/{id}/download` | Streams the ZIP; path must resolve inside `RESULTS_ROOT`. |

All are authenticated and scoped to `user_id`; another account's id is `404`.

`POST /api/batches` refuses, before writing anything:

- unknown/foreign `fits_ids` → `404`
- two images with the same base name → `400` (the WCS copy would overwrite one)
- invalid parameters → `422` (validated with `AnalysisParameters`, `extra="forbid"`)
- more than `MAX_QUEUED_JOBS_PER_USER` queued → `429` (default 50, set with
  `RPP_MAX_QUEUED_JOBS_PER_USER`; the value lives in `api/config.py`)

### Analysis service (one path)

`run_analysis(fits_path, parameters, output_dir, *, user_id, original_filename,
username, reporter, archive_dir)` is the only pipeline entry point: the worker
calls it, and so does `pages/app.py`. It never touches Streamlit, never writes
the database, closes the figures it makes, and finishes by zipping
`output_dir` into `archive_dir` and **removing** the loose result files — so a
caller that wants the catalog reads it back from the ZIP (the page does).
`AnalysisResult` carries `status`, `zip_path`, `wcs_fits_relpath`, `summary`,
`error`, plus `header` (the header the run finished with) and
`astrometry_notes` (solver diagnostics the page shows as info lines).
`summary` holds `has_wcs`, `astrometry{attempted,invalid_solution,fallback_to_original_wcs,error}`,
`pixel_scale_arcsec`, `mean_fwhm_pixel`, `ra`, `dec`, `airmass`, `n_detected`,
`n_sources`, `zero_point`, `zero_point_std`, `color_term`, `instrumental_only`,
`elapsed_seconds`. `AnalysisParameters` is also the batch parameter schema, so
`ra_override`/`dec_override` (manual coordinates from the page) are available to
both, and unknown keys are rejected.

### Storage

| Path | Content |
|---|---|
| `rpp_data/fits/user_<id>/YYYY/MM/<ts>_<uuid>_<name>` | Pristine upload (`fits_files`). |
| `rpp_data/fits/private_v2/user_<id>/YYYY/MM/<name>_wcs.fits` | WCS copy (`wcs_fits_files`), same as interactive. |
| `rpp_results/private_v2/user_<id>/batch_<n>/job_<id>/` | Scratch, deleted when the job ends. |
| `rpp_results/private_v2/user_<id>/YYYY/MM/<name>_<ts>.zip` | Final archive (`zip_archives.stored_relpath` is absolute, like the interactive rows). |

The design's §4.1 "write both layouts" is satisfied without a second copy: the
batch path uploads the original through `POST /api/upload/fits`, so the
`fits_files` row and its pristine file already exist before the worker runs.

---

## 4. How to run it

```bash
# 1. One-off schema change (empty queue tables only; refuses otherwise)
python scripts/migrate_batch_jobs.py            # add --force to discard rows
python scripts/migrate_batch_jobs.py --db-path path/to/users.db --skip-backup

# 2. API (same process as today) and Streamlit
python -m uvicorn api.main:app --port 8000
streamlit run frontend.py

# 3. Worker, one job per iteration or until stopped
python scripts/run_worker.py --once
python scripts/run_worker.py --poll-seconds 5 --job-timeout 1800

# Optional: disk floor before claiming (default 2 GiB; 0 disables)
RPP_MIN_FREE_DISK_BYTES=5368709120 python scripts/run_worker.py
```

Production (Linux) — both units are checked in, `deploy/rpp-api.service` and
`deploy/rpp-worker.service`, plus one installer:

```bash
sudo ./deploy/install-systemd.sh --dry-run   # show the rendered units
sudo ./deploy/install-systemd.sh             # install, enable, start
```

It rewrites the project path, the run-as account and the API bind address,
seeds `/etc/rpp/rpp-{api,worker}.env` once, and points at
`migrate_batch_jobs.py` if the database still has the pre-batch `analysis_jobs`.
`deploy/README.md` has the manual and NSSM equivalents, the env-var table and
the stop semantics (`SIGTERM` drains the job in flight, `TimeoutStopSec=120`).

Optional: `RPP_APP_URL=https://app.example` adds a "Details" line to the batch
email. SMTP comes from the existing git-ignored `config.py`
(`SMTP_SERVER`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS_ENCODED`).

---

## 5. Worker behaviour

- **Claiming.** `BEGIN IMMEDIATE`; pick the oldest queued job per user, then the
  user with the fewest processed jobs (round-robin fairness); `UPDATE … WHERE
  id = ? AND status = 'QUEUED'`. A CTE+`RETURNING` variant was implemented and
  removed: SQLite can evaluate the CTE after the row changes, so it matched
  nothing.
- **Heartbeat.** Every reporter callback writes `progress`, `current_step`,
  `heartbeat_at`; a new `step:<name>` event is added when the step changes.
- **Crash recovery.** Every poll, `running` jobs with a heartbeat older than
  3× the poll interval are requeued; after `--max-attempts` (3) they fail with
  an explanatory event.
- **Timeout.** `SIGALRM` on POSIX only (unchanged behaviour on Windows, where
  the warning is printed and recovery relies on the heartbeat).
- **Stop.** `SIGTERM` only sets a flag (`request_stop`): the loop exits at the
  top of the next iteration, after the claimed job is finished, so
  `systemctl restart rpp-worker` never truncates a result. `TimeoutStopSec=120`
  bounds the wait; past that systemd kills the worker, the row stays `RUNNING`
  and the heartbeat requeue re-runs it.
- **Finalise.** ZIP is created in the scratch directory, then `os.replace` into
  the monthly archive directory (name collision gets `_job<id>`), then
  `zip_archives` + `wcs_fits_files` + association rows are inserted, then the
  job is marked `SUCCEEDED` and the scratch directory removed.
- **Disk pre-check.** Before every claim, `check_disk_space` requires
  `RPP_MIN_FREE_DISK_BYTES` (default 2 GiB, `0` disables) free on the
  `RPP_RESULTS_ROOT` volume; below that the job stays `QUEUED` and a throttled
  `[WARN]` is printed. The volume is looked up through the nearest existing
  ancestor so a not-yet-created results root does not disable the check.
- **Failure.** Job marked `FAILED`, error stored, last ~4 kB of the run log kept
  in a `log` event, scratch removed.
- **Email.** `maybe_notify_batch` runs after every job and, on every poll,
  through `notify_pending_batches()`: `pending_batch_notifications()` selects the
  batches with `notified_at IS NULL` and no `queued`/`running` job (at most
  `NOTIFY_SWEEP_LIMIT` = 10 per poll). One query therefore covers a job failed by
  the stale sweep, a batch cancelled from the page, and a crash between
  completion and notification. It sends only when `notified_at` is null; sets
  `finished_at` before sending and `notified_at` even when sending fails
  (`notify_failed` event). Opted-out batches are closed without an email. The
  body adds `Cancelled: n` and the subject appends `, n cancelled` when it
  applies.

---

## 6. Verification performed

```
pytest tests/test_batch_worker.py tests/test_batch_api.py \
       tests/test_fits_upload_idempotency.py tests/test_batch_jobs_schema.py \
       tests/test_analysis_service.py tests/test_database.py \
       tests/test_docs_consistency.py tests/test_runtime_compat.py \
       tests/test_app_ui_regressions.py tests/test_user_storage_security.py \
       tests/test_fits_science_image.py tests/test_auth_login.py \
       tests/test_src_regression.py -q
→ 276 passed

pytest tests -q
→ 824 passed, 3 skipped, 0 failed
```

An earlier run of this suite reported three failures. All three have since been
fixed rather than tolerated: the two `test_session_isolation` cases now assert
the `info` message the parser actually emits (commit `75aa9a3` deliberately
downgraded it from `warning`), and `docs/_build/html` was rebuilt at v1.9.6
(§9.11). The three skips are the two POSIX-only astrometry tests and the Sphinx
build, which skips on a runtime install without `sphinx`.

Also checked: `python -m compileall` on every new/modified module; worker CLI
against a fresh database prints `[OK] Worker … started`, `[OK] No job claimed`,
exit 0; migration script exit 0 on a legacy DB, 0 when already migrated, 1 for a
missing DB (from the earlier phase).

`pytest tests/test_batch_jobs_schema.py -q` → 13 passed. The last of them is a
rehearsal for the production upgrade: it migrates the legacy fixture, then
drives the rebuilt tables **through the ORM** (not just `PRAGMA table_info`) —
two jobs for the same image in the same second, `QUEUED`/`progress`/`attempt`
defaults, a transition to `RUNNING` and a `job_events` row. The fixture's old
`UNIQUE(fits_file_id, created_at)` really does reject that second insert
(verified directly), so the test covers the constraint being dropped.

### Migration CLI rehearsal (what success looks like)

Run against a scratch copy of the pre-batch schema, so the operator can compare
the production run line for line:

```
[Step 1/3] Creating backup...
  Backup created: …/legacy_backup_20261128_202153.db
[Step 2/3] Rebuilding queue tables...
  Creating table 'analysis_batches'...
  Recreating table 'analysis_jobs'...
  Recreating table 'job_events'...
[Step 3/3] Verifying...
    [OK] analysis_batches: 0 rows
    [OK] analysis_jobs: 0 rows
    [OK] job_events: 0 rows
  analysis_jobs columns: … 19 names incl. batch_id, progress, worker_id
Migration completed successfully!
```

exit 0, and the backup appears next to the database as
`<stem>_backup_<YYYYmmdd_HHMMSS>.db`. Re-running prints *"Queue tables already
use the batch schema - nothing to do."* and exits 0. The scratch copy was
deleted afterwards; nothing in the project was touched.

### End-to-end smoke (no stubs, synthetic image)

A throwaway harness in the OS temp directory created a scratch SQLite database,
scratch `RPP_FITS_ROOT` / `RPP_RESULTS_ROOT` trees, one user, and a 512×512
synthetic FITS frame (80 Gaussian sources, TAN WCS in the header). Then:

1. `POST /api/upload/fits` → `201`; the same bytes again → `200` with
   `duplicate=true` and the same id.
2. `POST /api/batches` (`astrometry_check=false`, `threshold_sigma=5`) → `201`,
   `queued=1`; `GET /api/batches/1` reported `queued`.
3. `scripts/run_worker.py --db <scratch> --once` in its own process → exit 0
   after ~45 s, `[OK] Processed job 1`.
4. `GET /api/batches/1` → `finished`, job `succeeded`, `attempt_count=1`,
   `archive_id=1`, `result_relpath` pointing at the ZIP file; 17 `job_events`
   (`queued`, `started`, `step:*`, `finished`). No `attempts`/`events` fields on
   `BatchJobSummary`/`BatchDetail` by design — use `GET /api/jobs/{id}` for the
   event tail.
5. `GET /api/archives` → one row (`archives` key);
   `GET /api/archives/1/download` → `200`, 24 897 bytes, a valid ZIP containing
   `synth_field.csv`, `.vot`, `.log` and `_header.txt`.
6. `pages/batch.py` rendered with `streamlit.testing.v1.AppTest` against that
   live server and a logged-in session: **no exceptions, no `st.error`**, title
   *Batch Analysis*, one uploader, the *Queue batch analysis* button, the existing
   batch table and its *Prepare … ZIP* button.

This is the first execution of `run_analysis()` on an actual FITS file and the
first full upload → queue → claim → compute → archive → HTTP download pass. The
frame is synthetic, so the numbers are plumbing evidence, not science.

**Not verified:** golden baselines still do not exist (the repository holds no
FITS data), so batch output is not yet proven equal to interactive output on a
real observation. `pages/batch.py` has been rendered headlessly by `AppTest`, not
in a browser.

`tests/test_batch_page.py` repeats the page half of this smoke run automatically,
without a server: it swaps `pages.api_client.ApiClient` for an in-memory double
and drives upload → review table → *Queue batch analysis* → monitor tables →
*Prepare … ZIP* → download button, asserting the uploaded bytes and the
`POST /api/batches` payload along the way.

### Batch email delivery (real SMTP, no stub)

The notification had only ever been exercised with `try_send_email`
monkeypatched. It was then run with an actual SMTP configuration: `SMTP_SERVER`,
`SMTP_PORT`, `SMTP_USER` and a base64 `SMTP_PASS_ENCODED` were exported, so the
git-ignored `config.py` loaded them and `is_configured()` returned True. The
relay was a throwaway local server (STARTTLS with a self-signed certificate
trusted through `SSL_CERT_FILE`, `AUTH LOGIN`/`PLAIN`), because this checkout has
no mailbox credentials: the delivery is proven to the relay, not to a public
provider.

Scratch SQLite database, one user (`alice@example.com`), one batch of two images
with `notify_email=1` and label `night 1`, one job already `FAILED` and one
`QUEUED`. `run_worker.run_once()` — with the runner stubbed to write a ZIP and
return `AnalysisResult(status="succeeded")`, the photometry being the only
substituted step — then:

- claimed the queued job, finalised it `SUCCEEDED` and moved its ZIP to the archive;
- recorded `started`, `step:photometry`, `step:archiving`, `finished`, `notified`;
- stamped `analysis_batches.finished_at` and `notified_at`;
- produced one wire conversation: `EHLO` → `STARTTLS` → `AUTH` (accepted) →
  `MAIL FROM:<rapas-reviewer@example.com>` → `RCPT TO:<alice@example.com>` → `DATA`;
- delivered `Subject: RAPAS batch 1 finished: 1 succeeded, 1 failed` and a body
  with `Batch 1 (night 1) finished.`, `Images: 2`, `Succeeded: 1`, `Failed: 1`,
  `Elapsed: 0:00:00` and `- science.fits: synthetic: no WCS in header`,

and a second `maybe_notify_batch()` returned `False` without sending again.

**Still unverified:** delivery through the production provider
(`smtp.mail.ovh.net`) to a real inbox, and `notify_failed` after a genuine
network rejection rather than the stubbed failure used by the tests.

### Notification sweep, cancellation and queue health (§9.2, §9.5, §9.7)

The closing email is triggered by one query instead of by the transition that
completed the batch: `pending_batch_notifications()` returns batches with
`notified_at IS NULL` and no `queued`/`running` job, and both `run_once()` and
the idle loop send them through `notify_finished_batches()`. That covers the
retry-limit failure from the stale sweep (the original gap), a batch cancelled
from the page, and a crash between completion and notification.

Cancellation: `POST /api/batches/{id}/cancel` and `POST /api/jobs/{id}/cancel`
flip `queued` rows to the new terminal `CANCELLED` state, record a `cancelled`
event and set `completed_at`. The `status = 'QUEUED'` condition is part of the
`UPDATE`, matching the worker's claim, so a claim that lands first is respected
rather than overwritten (`test_the_cancel_update_never_overwrites_a_claimed_job`).
The enum gained a value, but `status` is
`VARCHAR(9)` with no CHECK constraint (ORM and migration script agree), so no
schema change is needed. `RUNNING` images answer `409`: the worker owns them and
a half-run pipeline has nothing to archive. The API never sends the summary
itself; the worker's sweep closes the batch, so it is announced once like any
other.

`GET /api/queue/stats` gained `cancelled` and now keys
`batches_awaiting_notification` off `notified_at IS NULL`, matching the sweep.
`pages/batch.py` renders that endpoint as a four-metric row (waiting, running,
oldest wait, worker heartbeat) above the batch table, with a warning when images
wait and the heartbeat is stale, and an expander per batch with cancel controls;
an API without the route degrades to a caption.

New tests: `test_a_cancelled_batch_is_closed_and_emailed` and
`test_a_batch_completed_by_the_stale_sweep_is_emailed` (one email, `notified`
event, no duplicate on a later sweep), four cancel/queue-stats API tests, and a
page AppTest for the health row plus both cancel buttons.
`pytest tests/test_batch_worker.py tests/test_batch_api.py tests/test_batch_page.py -q`
→ 47 passed.

### Retrying a failed or cancelled image (§9.6)

`_retry_terminal_job()` reuses the job row instead of inserting a new one:
`job_count`, the batch counters and the event trail all describe the same
image, so a retry is that job with a fresh attempt budget. The
`status IN ('FAILED', 'CANCELLED')` condition is part of the `UPDATE` (same
race argument as the cancel), and a second retry matches nothing and answers
`409`. The route also applies the per-user queue ceiling before flipping the
row, so retrying cannot bypass `RPP_MAX_QUEUED_JOBS_PER_USER`.

The batch is reopened — `finished_at` and `notified_at` are cleared — because
`maybe_notify_batch()` only stamps `finished_at` on an unannounced batch:
leaving `notified_at` set would leave the batch active forever with no summary.
With both cleared, the sweep closes the reopened batch once the retried image
ends and sends the summary again with the final counts.

Page: each failed or cancelled row in the **Batch N results** expander gets a
**Retry …** button, and that expander now opens for a still-running batch that
has a failed image, so the action is reachable before the whole batch ends.

New tests: `test_retry_a_failed_image_requeues_it_and_reopens_the_batch`,
`test_retry_refuses_anything_but_a_finished_image`,
`test_retry_respects_the_queue_limit`, and the retry click in the page
AppTest. `pytest tests/test_batch_api.py tests/test_batch_page.py -q` →
27 passed; the six batch suites → 79 passed.

### Queue health on a live run (`GET /api/queue/stats`, worker heartbeat)

The stats route and the heartbeat had only been exercised by unit tests and the
page's in-memory double. They were then driven against a real deployment: a
scratch `RPP_DB_PATH` / `RPP_FITS_ROOT` / `RPP_RESULTS_ROOT` under the OS temp
directory, `uvicorn api.main:app` on port 8765, and
`scripts/run_worker.py` as a child process, fed with five 512×512 synthetic
frames (80 Gaussian sources, TAN WCS from a CD matrix plus `PIXSCALE`). Nothing
under the project was touched.

Sampled once per second, two images queued then drained:

```
before worker   queued=2 running=0 oldest_wait=0   hb_age=None
 t=  6.7 s      queued=1 running=1 oldest_wait=7   hb_age=0
t= 12.3 s      queued=1 running=1 oldest_wait=12  hb_age=4
t= 13.3 s      queued=0 running=1                hb_age=1
t= 19.9 s      queued=0 running=0                hb_age=None
```

- Jobs waiting, no worker: `queued` stays positive while
  `oldest_queued_age_seconds` climbs 0 → 12 s and `last_heartbeat_age_seconds`
  remains `null` — the documented "queued with no recent heartbeat" signal.
- While an image runs: `running=1`, heartbeat ages `0,1,1,2,3,4,1,1,2,3,4,5`
  (mean 2.25 s), returning to `null` as soon as nothing is `RUNNING`.
- `GET /api/queue/stats` without credentials answers `401`.
- All five jobs ended `SUCCEEDED` with `attempt_count=1`,
  `heartbeat_at == completed_at`, `archive_id` 1–5 under
  `results/private_v2/user_1/2026/11/`. The batch with `notify: true` and no
  SMTP configured closed immediately (`finished_at == notified_at`), recorded a
  single `notify_failed` event on its first job ("… the results are still
  available in your archive") and left `batches_awaiting_notification` at 0; the
  `notify: false` batch closed silently.

Two operational notes:

1. Heartbeats are written on step transitions (`heartbeat()` is called per
   `step:*`), not on a timer, so the age grows inside a long step (5 s here).
   The stale threshold is `3 × --poll-seconds` — 15 s at the default 5 s.
2. `requeue_stale()` matches any `RUNNING` row older than that threshold; it
   does not compare `worker_id`. With one worker this is safe because the sweep
   only runs while idle, but it is one more reason for the
   one-worker-per-database rule in `deploy/README.md` and for the per-worker
   comparison in §9.9.

These timings come from cheap synthetic frames. A real frame whose catalog step
blocks for tens of seconds is the case note 2 describes, and has not been
measured.

### The health row in the live page

The same isolated deployment was then driven through the real UI: `streamlit
run frontend.py` against that API, Chrome (headless, via Playwright), logging in
through `pages/login.py`, and three synthetic frames queued from the API while
the page stayed open on **Batch Analysis**. `.streamlit/config.toml` sets
`showSidebarNavigation = false`, so the automatic sidebar nav was enabled on the
command line (`--client.showSidebarNavigation true`) for this run only; the page
itself was not modified. Clicking the nav link matters: a full reload of
`/batch` starts a new Streamlit session and the login in `st.session_state` is
gone, so the page correctly falls back to *"You must log in"*.

| moment | Waiting | Running | Oldest wait | Worker heartbeat |
| --- | --- | --- | --- | --- |
| empty queue | 0 | 0 | — | — |
| 3 queued, no worker | 3 | 0 | 5 s | — |
| worker processing | 2 | 1 | 15 s | 1 s |
| after drain | 0 | 0 | — | — |

- The row is built from `GET /api/queue/stats`, and its values track the
  endpoint: at the processing sample the API reported `queued=2, running=1`,
  `oldest_queued_age_seconds=17`, `last_heartbeat_age_seconds=2` with 15 s and
  1 s on screen (one fragment interval of rounding and rendering delay).
- No stale-worker warning appeared, which is correct: the warning needs a
  heartbeat older than 300 s, or queued work older than 120 s with no heartbeat,
  and the oldest wait here was 5 s.
- The batch table moved `queued` → `running` (18 %) → `finished` with the
  *Batch 1 — 2 image(s) still queued* cancel expander present while work
  remained; `GET /api/batches/1` ended `finished`, `succeeded=3`,
  `archive_id` 1–3, and `batches_awaiting_notification` returned to 0. The only
  alert on the page was the expected *"Email notification is not configured on
  this server"* caption, because `notify` was off and SMTP was unset.
- The fragment reruns every 5 s, so the row can trail the database by up to two
  samples. Sampled every 2 s, 15 samples showed one interval where the API had a
  job RUNNING while the row still said `Waiting 3`, and one where the API was
  already drained while the row still said `Running 1`. An operator watching the
  row should allow one refresh interval before concluding the worker is stuck.

Still unverified in a browser: the stale-worker warning and the
`batches_awaiting_notification` info line, both of which need a specific server
state (heartbeat older than 300 s, or a finished batch closed by a later poll)
rather than a normal run.

### Noise observed in the smoke run (pre-existing, left alone)

- The worker's stderr shows Streamlit's *"missing ScriptRunContext"* warnings:
  the shared `src` helpers still call `st.info` / `st.write` (100+ sites) and
  those calls are no-ops in bare mode. Harmless, but the accurate claim is "no
  Streamlit *session*", not "literally Streamlit-free".
- `api.main` and the worker print a large base64/HTML blob plus *"Archive down
  for maintenance"* — the Gaia mirror probe and a stray `print()` of the fetched
  page. Cosmetic; not introduced by this feature.
- Windows has no `signal.SIGALRM`, so the per-job timeout reports itself as
  unavailable (already noted in §5).

---

## 7. Known deviations / decisions

1. ~~**Interactive path unchanged.**~~ **Superseded** by §8.4: the page now
   calls `run_analysis()` too, so the browser and the queue run the same
   orchestration. Without golden baselines the agreement is still only proven
   structurally (§8.2).
2. **Review table is read-only** (filename, size, FILTER, INSTRUME). The design
   sketch had an editable per-file table, but the worker executes **one**
   parameter set per batch, so per-file editing would be misleading. Parameter
   editing happens in the sidebar.
3. **No `.part` ZIP suffix.** The ZIP is created in the scratch directory and
   moved with `os.replace`, which is atomic; a `.part` file adds nothing.
4. **`RESULTS_ROOT`** is a new env-overridable constant; archive rows keep the
   absolute `stored_relpath` convention already used by the interactive page.
5. **Duplicate-upload tests updated** in `tests/test_robustness_ingestion.py`
   because the old `409` contract was intentionally replaced.
6. **Cancellation stops queued work only.** `RUNNING` is left alone (the worker
   owns it; a half-run pipeline has nothing to archive), cancelling is not
   reversible, and the API never sends the batch email itself — the worker's
   closing sweep does, once, for every terminal path including cancellation.

---

## 8. What is left

1. **Run the migration on the production SQLite** before any job query; the
   tables currently exist without the batch columns (assuming
   `create_all()` has not recreated them). Take the timestamped backup the
   script makes by default, then re-check that `analysis_jobs` shows the batch
   columns in the final report. Note the script only rebuilds the queue tables:
   `users`, `fits_files`, `zip_archives` are left exactly as they are, so a
   database where those already lag the ORM stays lagging (pre-existing, not
   caused by this feature).
2. **Golden baselines** on the deployment host (`scripts/capture_golden_baselines.py`),
   then compare interactive vs batch output on three real images. This is now the
   only open item that can prove batch == interactive.
3. ~~End-to-end run~~ — done on a synthetic frame (§6), and the batch email is now
   known to be delivered, not skipped: §6, *Batch email delivery*, ran the worker
   with `SMTP_*` set against a real STARTTLS/AUTH relay. Still open: the same
   pass against the production provider (a real inbox) and a repeat of the whole
   smoke run on a real observation.
4. ~~Move `pages/app.py` onto `analysis_service.run_analysis()`~~ — **done**, on
   request, accepting the loss of the in-page diagnostic figures. The ~1400-line
   inline block (`pages/app.py:771-2180`, spinners + detection + cross-match +
   calibration + export) is replaced by one call plus a results view built from
   the run's own artifacts, so the browser and the queue now execute the same
   code. What changed for a user:
   - **kept**: image preview, header expander, image statistics, manual RA/DEC
     entry (now `AnalysisParameters.ra_override`/`dec_override`), catalog table,
     magnitude-distribution and PSF/aperture-offset plots (appended to the
     archive), transient table, Aladin viewer, sky-service links, download
     button, DB recording.
   - **collapsed**: the per-stage spinners, success/INFO boxes and diagnostic
     figures that the `src` helpers still emit with `st.*` are not gone — they
     now render inside one collapsed `st.status("Analysis finished")` block,
     so they stay available on click without pushing the catalogue down. The
     solver's own notes are summarised in a single `st.info` box.
   - **gone**: the colour-term and reference-offset plots, and the "proceed
     without WCS?" prompt — a run without a WCS now continues to an
     instrumental catalog with a warning instead of stopping to ask.
   - **layout**: the magnitude-distribution section is skipped when the
     catalogue is instrumental-only (`summary["instrumental_only"]`), because
     there are no calibrated magnitudes to plot; the image preview's pixel
     histogram inset was removed (it drew a white box over the panel and its
     colourbar); catalogue tables render without the pandas index; the three
     sky-service links sit in one row.
   - the log is written by the service (including "Processing completed") and is
     therefore identical in the archive and in what the page shows.
   Behavioural specs that used to stub `src.pipeline`/`src.astrometry` now stub
   the same functions on `src.analysis_service` (the new seam); their per-stage
   message assertions read the archived `*.log`, because the messages moved
   there with the code. `tests/test_wcs_integrity.py` still pins the science:
   invalid solution → original WCS kept, no WCS → instrumental catalog with no
   sky queries, offline catalogs → catalog + archive survive.
   (2) still applies: the golden baselines are what prove byte-level agreement
   with the pre-switchover outputs on a real image; the structural and AppTest
   suites only prove behaviour.
5. ~~Optional: systemd/NSSM unit, per-user queue cap as configuration~~ — done:
   `deploy/rpp-api.service` + `deploy/rpp-worker.service`, installed together by
   `deploy/install-systemd.sh` (renders paths/account/port, seeds
   `/etc/rpp/rpp-{api,worker}.env` once, warns about a pre-batch queue schema);
   `deploy/README.md` has the manual and NSSM equivalents. The cap is
   `RPP_MAX_QUEUED_JOBS_PER_USER` in `api/config.py` (default 50, never below
   1). The disk pre-check of design §11 stays in the worker
   (`RPP_MIN_FREE_DISK_BYTES`). The worker drains on `SIGTERM`
   (`TimeoutStopSec=120`), so a restart does not truncate the job in flight.
7. **Commit / push** — nothing is committed or pushed.

---

## 9. Suggested follow-ups (ordered)

Items 2, 5, 7 and 11 are done (see §6); the rest are not started. Priorities assume
the feature is about to meet real users; items 1, 3 and 4 are the ones that can
bite on day one.

**Before the first production batch**

1. **Migrate the production database** (§8.1). Until
   `scripts/migrate_batch_jobs.py` has run there, `POST /api/batches` fails on the
   missing columns. Minutes of work, reversible through the backup the script
   writes.
2. ~~**Send the email for a batch that finishes while the worker is idle.**~~ —
   **done.** `notify_pending_batches()` runs in `run_once()` and on every idle
   poll, selecting batches with `notified_at IS NULL` and no active job, so the
   notification no longer depends on which transition completed the batch;
   `test_a_batch_completed_by_the_stale_sweep_is_emailed` covers the retry-limit
   path and the no-duplicate sweep.
3. **One real-provider email** (§8.3). The transport is proven against a local
   STARTTLS/AUTH relay only. Send one summary through `smtp.mail.ovh.net` to a
   real inbox, then break the password once to watch `notify_failed` on the wire.
4. **Golden baselines** (§8.2) on three real observations. Still the only
   evidence that batch output equals interactive output numerically.

**First month of use (operational)**

5. ~~**Cancel a batch or a job.**~~ — **done.** `CANCELLED` is a terminal job
   state (no migration: the column has no CHECK constraint),
   `POST /api/batches/{id}/cancel` and `POST /api/jobs/{id}/cancel` flip only
   `QUEUED` rows, and `pages/batch.py` exposes both. A claimed image is never
   cancelled mid-run, so the worker needs no extra check.
6. ~~**Retry one failed image.**~~ — **done.** `POST /api/jobs/{id}/retry`
   (failed or cancelled, `409` otherwise) sets `QUEUED`, resets `attempt_count`
   to 0 and clears the error, archive and timing fields, so the stored
   `parameters_json` is reused instead of re-uploading a night; it records a
   `retried` event. No schema change.
7. ~~**Queue visibility for operators.**~~ — **done.** `GET /api/queue/stats`
   returns counts per status, the oldest queued age, the last running heartbeat
   age and `batches_awaiting_notification`; `deploy/README.md` documents the curl
   probe next to the `sqlite3` recipes.
8. **Notification reliability.** Delivery is single-shot by design (§7);
   `notified_at` is set even on failure so a broken server is never retried
   forever. If missed mail becomes a complaint, add a bounded retry with backoff
   and a `notify_attempts` column rather than unbounded resends. Medium, only if
   needed.

**Only if load demands it**

9. **Two workers.** Requires a per-worker heartbeat comparison and a unique
   scratch directory per worker (see `deploy/README.md`, *Why one worker*). Not a
   starting point: analysis is CPU-bound, so a second process mostly adds
   contention and reduces per-job throughput.
10. **Per-image parameters or priorities.** Deliberately out of scope for the
    first version (§7.2); would change the batch schema and the review table.

**Documentation housekeeping**

11. ~~**`docs/_build/html` is a stale committed build**~~ — **done.** Regenerated
    at v1.9.6 with CI's command, `sphinx-build -b html docs docs/_build/html`
    (Sphinx installed into a throwaway `--target` directory, then deleted), so
    `tests/test_version_consistency.py` passes. The rebuild also dropped
    `ERROR_BUDGET_REVIEW.html`, which `docs/conf.py` now excludes, and added
    `batch_analysis.html`.

