# Batch Analysis Design

**Scope:** asynchronous batch upload and queued photometry for the existing
Streamlit application, the FastAPI backend in `api/`, and the persistent FITS
storage under `rpp_data/fits/`.

**Goal:** a logged-in user selects several FITS images at once and submits them.
The images are queued and processed one after another by a background worker,
the user is free to close the page, and an email reports the batch outcome.
Today every image requires a manual upload, a manual **Start Analysis**, and the
tab must stay open for the whole run.

**Method:** every claim below was checked against the code in this repository.
Line references are signposts, not exact anchors.

---

## 1. Why the batch run cannot live in Streamlit

A Streamlit script run is owned by the browser session. When the tab closes, the
user navigates with `st.switch_page`, or the session is reset, the script is
stopped and any Python work in progress dies with it. A serial loop inside
`pages/app.py` would therefore be a demo, not a queue: it would still require
the user to stay on the page, which is exactly the constraint we are removing.

The batch path must be a **separate process** that outlives sessions, reads its
work from the database, and writes results where the UI can find them later.
Streamlit remains the user interface; it stops being the compute owner.

`pages/app.py` additionally holds the whole orchestration inline
(≈ 800 lines, roughly `1350-2200`), so there is no callable entry point today.
Extracting it is the first and largest piece of work, not an afterthought.

---

## 2. What already exists

The queue schema is already in the codebase, unused:

| Component | Location | Status |
|---|---|---|
| `JobStatus` (`queued`/`running`/`succeeded`/`failed`) | `api/models.py:32` | defined, unreferenced |
| `AnalysisJob` (`user_id`, `fits_file_id`, `parameters_json`, `status`, `result_relpath`, `error_message`, timestamps) | `api/models.py:171` | table created, empty |
| `JobEvent` (`job_id`, `event_type`, `message`) | `api/models.py:229` | table created, empty |
| `ZipArchive` | `api/models.py:298` | in use |
| `record_zip_archive()`, `get_zip_archives_for_user()` | `src/db_tracking.py:152,317` | in use |
| `ZipArchiveSummary`, `ZipArchiveListResponse` | `api/schemas.py:116,145` | in use |
| Archive browser in the sidebar | `pages/app.py:571` | in use |
| `@st.fragment(run_every=...)` progress pattern | `pages/showlogs.py:55` | in use |

`Base.metadata.create_all(bind=engine)` at `api/main.py:60` has already created
`analysis_jobs` and `job_events` in the production SQLite file, and
`AnalysisJob`/`JobEvent`/`JobStatus` are referenced nowhere outside
`api/models.py`. The tables are provably empty, which is what makes the schema
change in §6 safe.

The API has 9 routes and none of them touch jobs or archives: health, register,
login, recovery ×2, config ×2, upload/fits, fits.

Reusing this model rather than introducing a second queue is deliberate: the
archive browser, the download path and the ZIP tracking already work, and the
job tables were clearly designed for this feature.

---

## 3. Target architecture

```
Browser (Streamlit)                    FastAPI                       worker
────────────────────                   ───────                       ──────
pages/batch.py
  multi-file uploader
  per-file parameter table  ──POST /api/upload/fits──►  fits_files
                            ──POST /api/batches─────►  analysis_jobs (queued)
  jobs table (fragment, 5 s) ◄──GET /api/batches/{id}──  status/progress
                                                             │
                                                             ▼
                                                     reserve one job (atomic)
                                                     run_analysis()  ← Streamlit-free
                                                     save_fits_with_wcs(user_id=…)
                                                     ZIP → rpp_results/
                                                     record_zip_archive()
                                                             │
                                                            email (1 per batch)
```

The interactive path in `pages/app.py` is **not** moved onto the queue in this
design. It keeps running in-process, and batch is the only queued path. The
reason is that interactive diagnostics do not survive a ZIP: the background
figure, PSF residuals, the colour-term plot and the Aladin view are things the
user inspects while the run is on screen. Queuing them would mean building a
result viewer before the feature is usable. Batch results are consumed as
catalogs (CSV/FITS) and as the archived ZIP, which is what a queue can deliver.

---

## 4. Storage contract

`rpp_data/fits/` is `FITS_STORAGE_ROOT` (`api/config.py`, overridable with
`RPP_FITS_ROOT`, default `<project parent>/rpp_data/fits`). It contains two
layouts:

| Relpath | Written by | Table | Content |
|---|---|---|---|
| `private_v2/user_<id>/YYYY/MM/<name>_wcs.fits` | pipeline, `save_fits_with_wcs()` (`src/utils.py:658`, called at `pages/app.py:926`) | `wcs_fits_files` | original pixels with the refined WCS header, directories `0700` |
| `user_<id>/YYYY/MM/<timestamp>_<uuid>_<name>.fits` | `POST /api/upload/fits` → `build_storage_path()` (`api/storage.py:24`) | `fits_files` | pristine upload, collision-free name |

The second layout is currently **dead in practice**: the Streamlit application
never calls `/api/upload/fits`, so in production `rpp_data/fits/` only holds
`private_v2/.../_wcs.fits` files. A downstream database/application consuming
`rpp_data/fits/` therefore reads the WCS-solved copies, not pristine originals.

### 4.1 Decision

The worker writes **both** for every successful image:

1. `save_fits_with_wcs(..., user_id=<job owner>)` — unchanged behaviour, so
   batch output is indistinguishable from interactive output for the downstream
   consumer and for `wcs_fits_files`.
2. A `fits_files` row via `build_storage_path()` for the pristine original.

This costs one extra copy per image (acceptable: images are 10–100 MB, batches
are tens of images) and removes the need to know which of the two tables the
downstream application keys on. Writing only the `_wcs` copy risks silently
leaving `fits_files` empty forever; writing only the original would break the
existing `private_v2` integration.

`build_storage_path()` and `resolve_storage_path()` already handle naming and
path containment correctly; the worker must not construct these paths by hand.

### 4.2 Staging

Uploads are staged in `rpp_data/batch_staging/user_<id>/<batch_id>/` and deleted
when the job reaches a terminal state. Originals are kept permanently only in
the `fits_files` copy of §4.1. Staging inside `rpp_data/` (rather than the OS
temp directory) keeps the atomic `os.replace()` possible: staging and final
paths must be on the same filesystem, which a `/tmp` may not be.

### 4.3 Idempotency

`POST /api/upload/fits` used to answer a duplicate SHA-256 with `409` and a
human-readable `detail` (`api/main.py:545`). A batch uploader must not treat
that as a failure: the same file re-submitted should attach to the existing
`fits_files` id.

**Implemented.** The route now hashes the upload first, looks the user's record
up by SHA-256, deletes the temporary copy and returns the existing row with
`200` and `duplicate: true`; `201` still marks a genuinely new file. The same
lookup is repeated on an `IntegrityError` so two concurrent uploads of the same
bytes resolve to one record instead of one `409`. Duplicates stay scoped to the
owning account, and the batch submitter will accept an optional `fits_ids` list
so an image already stored is never re-uploaded.

---

## 5. Service layer: `run_analysis()`

New module `src/analysis_service.py`, importing no Streamlit:

```python
@dataclass
class AnalysisResult:
    status: str              # "succeeded" | "failed"
    zip_path: Path | None
    wcs_fits_relpath: str | None
    summary: dict            # counts, zero point, elapsed
    error: str | None

def run_analysis(
    fits_path: Path,
    parameters: AnalysisParameters,
    output_dir: Path,
    *,
    user_id: int,
    original_filename: str,
    reporter: Callable[[str, int | None], None] | None = None,
) -> AnalysisResult:
    ...
```

`AnalysisParameters` is a Pydantic model mirroring the sidebar. Only three
values are read from session state today, at `src/pipeline.py:152`, `:191`
(`effective_gain`, `systematic_mag_err_floor`) and `src/pipeline.py:2735` plus
`src/psf.py:1068` (`base_filename`); they become explicit fields and a
parameter. `reporter` carries progress into `JobEvent`, replacing the inline
`st.status`/`st.spinner` updates.

The remaining Streamlit coupling is rendering only: 328 `st.*` calls across six
modules (`pipeline`, `psf`, `transient`, `tools_app`, `astrometry`,
`tools_pipeline`), all of which must keep working for the interactive path. The
extraction is therefore **not** "remove Streamlit from `src/`": it is "make the
compute path callable without a session", by injecting a no-op reporter and
never calling `st.*` from inside `run_analysis`.

Module-level mutable state must be handled in the worker:

- `_GAIA_MIRROR_CLIENT` (`src/catalog_mirrors.py:155`) and
  `_TNS_WARM_UP_THREAD` (`src/tools_app.py:1798`) are process-global caches.
  With concurrency 1 in a dedicated worker this is harmless; it is the reason
  the worker must not run jobs in threads.
- Matplotlib's global figure registry grows per figure. The worker calls
  `matplotlib.use("Agg")` at startup (today only `tests/conftest.py:28` forces
  it) and closes figures after each job.

---

## 6. Data model changes

`create_all()` cannot add columns to an existing table, so the two empty tables
are dropped and recreated by `scripts/migrate_batch_jobs.py`, following
`scripts/migrate_add_wcs_zip_tables.py`. The script refuses to run while
`analysis_jobs` or `job_events` hold rows unless `--force` is given, and backs
the database up first. Safe only because they hold no rows.

`analysis_jobs` gains:

| Column | Purpose |
|---|---|
| `batch_id` (nullable, indexed) | groups the images submitted together; drives the single summary email |
| `started_at`, `completed_at` | duration reporting |
| `progress` (0–100), `current_step` (text) | live UI without parsing logs |
| `worker_id`, `heartbeat_at`, `attempt_count` | crash detection and requeue |
| `archive_id` (FK `zip_archives.id`) | links a finished job to its downloadable ZIP |
| `notified_at` | prevents double emails after a retry |

The existing `UniqueConstraint("fits_file_id", "created_at")` is removed: it
prevents re-running the same image, which batch users will do after changing a
parameter.

A new `analysis_batches` table holds `id`, `user_id`, `created_at`, `label`,
`notify_email`, `job_count`, `finished_at`, `notified_at`. Batch-level state
does not belong on a per-image row.

`JobEvent` is reused as-is for the audit trail (`queued`, `uploaded`, `started`,
`step:<name>`, `warning`, `failed`, `finished`, `notify_failed`).

---

## 7. Worker

`scripts/run_worker.py`, one process, concurrency 1, started by systemd on the
production Linux host (`gunicorn.conf.py` and `run_all_linux.sh` indicate
Linux; `run_all_cmd.bat` exists for Windows development).

Loop:

1. **Reserve atomically.** `BEGIN IMMEDIATE`, then
   `UPDATE analysis_jobs SET status='running', worker_id=?, started_at=?, heartbeat_at=?
    WHERE id = (SELECT … status='queued' ORDER BY … LIMIT 1) RETURNING id`.
   A plain `SELECT` followed by an `UPDATE` races two workers into one job.
   `RETURNING` needs SQLite ≥ 3.35; enable WAL and `busy_timeout=5000`.
2. **Pick fairly.** FIFO within a user, round-robin across users, so one 100-image
   batch cannot starve everyone else.
3. **Run** `run_analysis()` in the job's output directory, with `heartbeat_at`
   updated on every reporter call and a per-job timeout (~30 min, configurable).
4. **Finalise atomically.** Write the ZIP as `result.zip.part` then
   `os.replace()`; insert `ZipArchive` via `record_zip_archive()`; set
   `archive_id`, `status`, `completed_at`; delete the staging copy.
5. **Notify** once per batch (§8), guarded by `notified_at`.

Crash handling: on startup, jobs whose `heartbeat_at` is older than 3× the
heartbeat interval are set back to `queued` with `attempt_count + 1`; after 3
attempts they become `failed` with an explanatory `JobEvent`.

Resource limits: `nice` + `MemoryMax` on the unit. A single analysis is roughly
2 GB; an 8 GB host already carries several interactive sessions, so the worker
must not be allowed to push the machine into the OOM killer.

---

## 8. Email notification

SMTP is already configured for password recovery: `SMTP_SERVER`, `SMTP_PORT`,
`SMTP_USER`, `SMTP_PASS_ENCODED` (base64) in `config.py`, consumed by
`_send_recovery_email()` at `api/main.py:160` (STARTTLS, 15 s timeout). No new
provider is required.

Extract the transport into `api/notifications.py`:

```python
class EmailNotConfigured(RuntimeError): ...
class EmailDeliveryError(RuntimeError): ...

def send_email(to, subject, body) -> None:      # raises; used by the API
def try_send_email(to, subject, body) -> bool:  # never raises; used by the worker
def is_configured() -> bool:                    # drives the UI warning
```

In the API, `_send_recovery_email` becomes a thin wrapper mapping the two
exceptions onto the `HTTPException` details it already returned, so recovery
behaviour is unchanged. The separate module exists because **the worker sends
the notification**: it must not import `api.main` (application object and route
registration) and must not raise HTTP exceptions into the queue loop.

Rules:

- **One email per batch, not per image.** A 30-image batch produces one message:
  batch label, succeeded/failed counts, elapsed time, one line per failure with
  its reason, and a link to the batch page. Thirty messages would train users to
  ignore them.
- **Send after the terminal state is committed**, never before, and never from
  inside the transaction.
- **A failure to send must never fail or stall a job.** `send_email` returns a
  boolean, the outcome is recorded as a `notify_failed` `JobEvent`, and the loop
  continues. `notified_at` is set even on failure so a requeue does not retry
  a broken SMTP server forever.
- **Opt-out.** The batch page has an "Email me when finished" checkbox (default
  on). The live jobs table via `@st.fragment(run_every=5)` remains for users who
  keep the tab open.
- **Configuration is optional.** When `config.py` is missing or incomplete the
  application already degrades gracefully; the batch page must say so at submit
  time ("notifications disabled") rather than promise an email that cannot be
  sent.

This is the part that makes the whole feature worthwhile: without it, "you may
close the page" is a statement the user cannot verify.

---

## 9. API surface

| Route | Purpose |
|---|---|
| `POST /api/upload/fits` | unchanged, except duplicate returns the existing record with `200` (§4.3) |
| `POST /api/batches` | `{fits_ids: [...], parameters: {...}, label, notify: bool}` → `batch_id`; creates one `analysis_jobs` row per image |
| `GET /api/batches` | the caller's batches, newest first |
| `GET /api/batches/{id}` | batch + per-job status, progress, current step, error |
| `GET /api/jobs/{id}` | single job detail and its `JobEvent` tail |
| `GET /api/archives` | already covered by `ZipArchiveListResponse`; add the route |
| `GET /api/archives/{id}/download` | streamed download, ownership-checked |

All routes require `get_current_user` and filter by `user_id`. The ownership and
path-containment patterns to copy are those in `tests/test_user_storage_security.py`,
including `resolve_storage_path()` for anything read from disk.

Schemas go into `api/schemas.py` next to the existing archive models. No job
Pydantic schema exists today.

---

## 10. Batch page

New `pages/batch.py`, added to the existing navigation:

1. **Upload.** `st.file_uploader(..., accept_multiple_files=True)`. Each file is
   read for `FILTER`/`INSTRUME`/`NAXIS` to pre-fill its row.
2. **Review.** An editable table (`st.data_editor`), one row per image: filename,
   filter band, include/exclude, and a per-file note. Parameters that are common
   to the whole batch (aperture, FWHM guess, zero-point options) stay in the
   sidebar and are stored once per batch.
3. **Submit.** Uploads run in a loop with a progress bar, then
   `POST /api/batches`. The confirmation states the batch id, the number of
   queued images, the position in the queue, and "you may close this page".
4. **Monitor.** A `@st.fragment(run_every=5)` table of the user's batches:
   status, progress, elapsed, per-job download links for finished images.
5. **Collect.** Download links come from `/api/archives/{id}/download`; the
   existing sidebar archive browser keeps working unchanged.

Rejected alternative: a single "upload everything then run" button that reuses
the interactive page. It would keep the run inside the session (defeating the
purpose) and there is no per-image parameter table in the current UI.

---

## 11. Fairness and capacity

- One worker, FIFO inside a user, round-robin across users.
- Per-user queue cap (~50 jobs) and per-job timeout (~30 min).
- Disk check before accepting a batch: refuse if free space is below
  `2 × sum(upload sizes)`, since the original and the `_wcs` copy both persist.
- Do **not** add a global concurrency limiter in front of interactive sessions
  yet. Measure first: if three interactive sessions plus the worker push the VM
  into swap, the fix is a lock row (`BEGIN IMMEDIATE`) around the compute section
  shared by both paths, not a guess.
- Expectation to state in the UI: 2–5 minutes per image, so 30 images is 1–2
  hours. The queue is not a way to get results faster, it is a way to stop
  babysitting the browser.

---

## 12. Testing strategy

1. **Golden files first.** Run three representative FITS images through the
   current application and capture a baseline of the CSV outputs, the WCS FITS
   structure and the archived artifacts. Everything after this step is a
   refactor, and without baselines no one can prove the batch result equals the
   interactive result. This must be done **before** `run_analysis()` is
   extracted.

   The harness is `scripts/capture_golden_baselines.py`. It compares FITS files
   structurally (header cards, ignoring `DATE`/`CHECKSUM`/`DATASUM`, plus the
   raw pixel bytes), compares catalogs cell by cell with an optional numeric
   tolerance, and masks timestamps, absolute paths, durations and the pipeline
   version in text artifacts.

   ```
   python scripts/capture_golden_baselines.py capture --label <name> \
       --results rpp_results --fits rpp_data/fits/private_v2/user_<id>/YYYY/MM/<name>_wcs.fits
   python scripts/capture_golden_baselines.py verify \
       --baseline tests/baselines/<name>.json --results rpp_results
   python scripts/capture_golden_baselines.py compare --a <interactive_dir> \
       --b <batch_dir> --rtol 1e-6
   ```

   The repository contains no FITS images, so the three baselines must be
   produced from real data on the deployment host. Until they exist, phase 2 has
   no acceptance test and should not start.
2. **Unit.** Reservation atomicity under two concurrent claimers; requeue after a
   stale heartbeat; `notified_at` guard; staging cleanup on failure.
3. **Integration.** Upload two files, submit a batch, run the worker for one
   iteration, assert two `_wcs.fits` files under `private_v2/user_<id>/`, two
   `fits_files` rows, two archives, one email call (mocked transport).
4. **Storage security.** A second user's batch id and archive id must return
   `404`, and traversal in `stored_relpath` must raise, following
   `tests/test_user_storage_security.py`.
5. **Regression.** The existing interactive flow must still pass untouched; the
   extraction is only acceptable if `tests/test_fits_science_image.py` and the
   pipeline tests keep passing.

---

## 13. Phased plan

| Phase | Work | Effort |
|---|---|---|
| 1 | Golden-file baselines (before any refactor) | 2–3 d |
| 2 | `src/analysis_service.py`: extract `run_analysis()`, `AnalysisParameters`, reporter; no-op Streamlit rendering | 2–4 wk |
| 3 | Schema: drop-and-recreate script, `analysis_batches`, extended `analysis_jobs` | 1–2 d |
| 4 | Worker: atomic reservation, heartbeat, timeout, atomic ZIP, Agg | 4–5 d |
| 5 | Routes + schemas + idempotent upload | 3–5 d |
| 6 | `api/notifications.py` + batch summary email | 1–2 d |
| 7 | `pages/batch.py`: upload, table, submit, monitor | 3–5 d |

Total ≈ **5–6 weeks**. Phase 2 dominates and cannot be compressed: it is 800
lines of session-coupled orchestration, and every later phase assumes it works.

---

## 14. Risks and open questions

- **Which table does the downstream application consume?** `wcs_fits_files`
  (populated today) or `fits_files` (empty today). Mitigated by writing both
  (§4.1); confirm with the owner of that application so the extra copy can be
  dropped later if it is redundant.
- **`private_v2` overwrite semantics.** `save_fits_with_wcs()` overwrites a
  same-named file within the same month. A batch containing two files with the
  same base name in one month would lose one silently. The submit step must
  reject duplicate base names per batch, or the worker must de-duplicate.
- **Production OS.** Linux is likely given `gunicorn.conf.py` and
  `run_all_linux.sh`. If the host is Windows, systemd becomes NSSM or a scheduled
  task and the `nice`/`MemoryMax` limits need equivalents.
- **Streamlit version drift.** `pyproject.toml:76` declares `1.67.0` while
  `requirements.txt:109` pins `1.57.0`. `st.fragment(run_every=...)` works in
  both, but the two files should agree before the batch page depends on it.
- **Memory.** ~2 GB per analysis; the worker is a new permanent consumer on a
  host that already runs interactive sessions.

## 15. Out of scope

- Storage of the final original images in the downstream database (owned by the
  other application).
- Moving the interactive path onto the queue, and any result viewer for
  non-ZIP diagnostics.
- Multi-worker scaling, distributed queues, priority classes.
- Retrying failed scientific steps automatically (a failure is reported, not
  healed).
