# RPP — Features and Architecture

A guided tour of the RAPAS Photometry Pipeline (RPP) for someone who has to
understand, operate or modify it, without having to read the code first.

Two questions frame the whole document:

1. **What can the application do?** → [Part 1](#part-1--features)
2. **How is it put together?** → [Part 2](#part-2--architecture)

Astronomical terms are collected in a [glossary](#glossary) at the end, so the
text can use them naturally.

---

## The one-paragraph summary

RPP takes an astronomical image from the RAPAS telescope (a FITS file), finds
the stars in it, works out where the image points on the sky, measures how
bright each star is in a physical magnitude system, annotates the stars with
catalogue data (Gaia, SIMBAD, TNS, …), looks for things that changed since a
survey image was taken, and packs the result — a photometry catalogue, plots,
headers and a log — into one ZIP file.

Around that core, the project is a small multi-user web application: accounts,
per-user storage, an interactive page, and a batch queue that processes many
images in the background while the browser is closed.

---

# Part 1 — Features

## 1.1 Accounts, sessions and isolation

- **Registration and login.** Accounts live in a shared SQLite database. The
  login field accepts either the username or the registration e-mail, so an
  account is still reachable when the username is forgotten. Passwords are
  stored as hashes and must pass a complexity check.
- **Password recovery.** A 6-digit code is mailed through SMTP and expires
  after 15 minutes. Both backends store its expiry in the same way (naive UTC
  in the database), so a code issued by one backend can be redeemed in the
  other.
- **Two backends, one database.** A modern **FastAPI** service is the primary
  interface; a **legacy Flask** backend exists for compatibility. The
  Streamlit frontend probes the API first and falls back to the legacy server
  only when the API is unreachable. Both read the same `users.db`.
- **Per-user isolation.** Every upload, result archive and session work folder
  is namespaced by numeric account ID (`private_v2/user_{id}/…`). The **Reset**
  button clears only the current browser session. Account IDs are reserved so
  they are never re-assigned to a different person, because old files and log
  permissions are attached to them.
- **Saved settings.** The whole sidebar parameter dictionary (plus the
  Astro-Colibri key) is stored per user as one JSON blob, so adding a new
  control needs no database migration.

## 1.2 Image ingestion

- Accepts `.fits`, `.fit`, `.fts`, `.fits.gz` and `.fts.gz`.
- Uploading only *stages* the file: the page shows a raw header preview
  immediately, while the real loading, WCS check and any plate solve start when
  **Start Analysis** is pressed. This keeps a mis-upload cheap.
- For multi-extension files, the first non-empty numeric image HDU is used
  (primary HDU preferred); tables and 1-D arrays are skipped. The same image is
  used for solving.
- A solved copy is written next to the originals without modifying the uploaded
  file.
- FITS metadata drives the run: coordinates, observation time, site
  coordinates, filter name and pixel scale are read from the header. Airmass is
  taken from the header or computed; if inputs are missing the run continues,
  logs a warning and reports airmass as `N/A`.
- The pixel scale is resolved from `PIXSCALE`, the CD matrix, pixel size plus
  focal length, or the celestial WCS itself (including a `PC` matrix with
  `CDELT`). If none of those work and no override is given, the run stops and
  asks for a value instead of guessing.

## 1.3 Astrometry (where the image points)

The pipeline is **local-first**:

1. Detect stars with `photutils`/DAOStarFinder.
2. Blind-solve with `stdpipe` against a local Astrometry.net installation,
   using header hints (scale, approximate position) when available.
3. If local solving fails, optionally submit the **detected source list** (never
   the image) to the online Astrometry.net service, marked private. Needs an
   API key.
4. Validate the solution: finite, reversible celestial transform, an explicit
   non-singular scale, and no conflicting CD/PC matrices.
5. Refine with **SCAMP** against Pan-STARRS DR1 when a WCS exists; a second,
   wider-tolerance attempt runs if too few reference stars match. The refined
   solution is checked against the catalogue and rejected if it is worse.

Useful behaviours to know about:

- **Forced re-solve.** The *Astrometry Check* toggle means "solve again even
  though the header already has a WCS". If that forced attempt fails, RPP keeps
  the original valid WCS.
- **Detection adapts to the field.** 3σ detection is tried first; if it yields
  fewer than 100 sources, 2σ is used. The blind solve aims for at least 20
  stars, lowering the threshold 3 → 2 → 1σ and retrying deeper when the field
  is sparse.
- **Time budget.** Local solving attempts share a 180-second wall-clock budget
  (`RPP_LOCAL_ASTROMETRY_TIMEOUT_SECONDS`), after which the online fallback is
  attempted. A timeout never hangs the service.
- **No WCS is not a crash.** The run continues and exports *instrumental*
  photometry (pixel positions and uncalibrated magnitudes) when a pixel scale
  is usable.

## 1.4 Detection and photometry (how bright each star is)

- **Background:** a 2-D model with the SExtractor algorithm plus a separate RMS
  map, so photometry follows gradients across the frame.
- **Detection:** DAOStarFinder with a configurable sigma threshold and a border
  mask.
- **Seeing:** FWHM measured per image by Gaussian fitting.
- **Aperture photometry:** three circular apertures — 1.1× and 1.3× FWHM, plus
  a user-defined radius (`FWHM Radius Factor`, 0.5–2.0). Each source gets a
  sigma-clipped local annulus background and an empirical aperture correction
  that puts every aperture on a total-flux scale.
- **PSF photometry:** an empirical PSF (ePSF) is built from bright, isolated
  stars with `EPSFBuilder`; a Gaussian model is the fallback. PSF and aperture
  magnitudes are both exported, with their difference, so the two independent
  measurements can be compared.
- **Cosmic-ray removal:** L.A.Cosmic via `astroscrappy`.
- **Errors:** per-pixel error model = background RMS + Poisson source noise
  (added only when the resolved gain matches the frame units), robust
  local-background uncertainty, and zero-point error propagated into every
  calibrated magnitude error. No silent default gain is invented.
- **Quality flags:** per-source, per-aperture flags from S/N and measurement
  sanity checks.

## 1.5 Photometric calibration (turning counts into magnitudes)

- Stars are cross-matched with **Gaia DR3** across the field of view, using the
  astrometric solution and the selected band.
- A **zero point** is fitted robustly (outlier rejection) from those reference
  stars, giving calibrated magnitudes and their uncertainties.
- An optional **first-order colour term** is fitted when catalogue colours are
  available.
- **Bands are versioned and explicit:** `RAPAS_G`, `RAPAS_GBP`, `RAPAS_GRP`,
  plus synthetic systems such as `R (Johnson-Cousins)` and `r (SDSS)` — which
  are different bands, not aliases. Filter-wheel positions `RAPAS A` and
  `RAPAS C` map to G and RP. Header `FILTER`/`FLT` values are normalised, so
  `RAPAS_G`, `RAPAS G` and `RAPASG` select the same band. A batch submitted
  without a band calibrates each image in the band its own header names.
- **Graceful fallback:** if the cross-match, the zero point, or the magnitude
  error cut leaves nothing usable, RPP exports an **instrumental catalogue**
  instead of failing the image, and labels it as uncalibrated.

## 1.6 Multi-catalogue cross-matching (what each star *is*)

After calibration, every source is annotated by querying external services.
Each service contributes a prefix of columns:

| Service | What it adds | Notes |
| --- | --- | --- |
| **Gaia DR3** | astrometry, photometry, proper motions | also the calibration reference |
| **SIMBAD** | main identifier, object type, B/V magnitudes | mirrored |
| **Astro-Colibri** | transient/variable alerts, classification, cutouts | progressive radius up to 30″; needs an API key |
| **TNS** | AT/SN/FRB name, type, coordinates | nearest match wins, progressive radius up to 30″ |
| **SkyBoT** | Solar System objects | used to reject moving objects from transients |
| **AAVSO VSX** | variable-star name, type, period | through VizieR |
| **Milliquas** | quasars and AGN | session-level annotation |
| **10 Parsec Catalog** | nearby stars | session-level annotation |

Two design points matter more than the list:

- **The columns are deterministic.** The full annotation schema is created
  *before* any query, so an unreachable service leaves its columns present but
  empty. The same image therefore exports the same columns on every run.
- **Failures are contained.** Each query has a timeout (30 s), tries documented
  mirrors, and only removes its own annotations. A dead catalogue never removes
  the photometry catalogue.

## 1.7 Transient finding (what changed in the sky)

Optional, and marked *Beta* because it depends on survey availability:

- Sources detected with SExtractor are matched to the pipeline catalogue within
  a seeing-based radius (FWHM clamped to 1–4″). Edge-truncated, deblended or
  bad-aperture detections are discarded.
- Candidate magnitudes come from calibrated PSF photometry, falling back to the
  1.1×FWHM aperture magnitude when PSF values are missing.
- A candidate coincident with a survey or VizieR source is rejected within half
  the seeing FWHM, unless it is a genuine brightness excess (default 2 mag).
- Solar System objects are rejected via SkyBoT.
- The top 20 candidates by S/N get science and template cutouts in the app, and
  are written to `*_transients.csv`.

## 1.8 Outputs

Everything the user downloads is one ZIP named after the input image:

- **Photometry catalogue** — CSV and VOTable, in a curated, fixed column order
  (IDs, sky coordinates, catalogue annotations, S/N, three aperture magnitudes
  each with a quality flag, PSF magnitude, errors, PSF-minus-aperture offsets).
  Magnitudes carry the band prefix when the band defines one.
- **Transient candidates** — `*_transients.csv`, same columns plus the source
  `id`, so each candidate traces back to its catalogue row.
- **Instrumental catalogue** — `*_instrumental_catalog.csv/.vot` when
  calibration was impossible.
- **Headers** — input header always, astrometric (WCS) header when available.
- **Plots** — FWHM, magnitude distributions, zero-point fit, colour term.
- **Log** — the full processing log with timestamps.

FITS products (background model, ePSF model, WCS-solved image) are written to
the per-user results/FITS area and deliberately left **out** of the ZIP: they
are large, and the catalogue is the deliverable.

## 1.9 Visualisation

- **Aladin Lite v3** sky viewer with catalogue overlays and per-source popups
  (filtered by band, with catalogue identifiers). The widget names its failure
  cause (no WebGL2, script unreachable) instead of showing a blank box, retries
  the JavaScript from a second CDN, and offers an offline coordinate table.
- Science-image preview, cutout panels and diagnostic plots rendered in the
  page.
- Source coordinates are always available without Aladin.

## 1.10 Batch analysis (many images, close the tab)

The interactive page computes inside the browser session, so a closed tab ends
the run. Batch mode removes that constraint:

- The **Batch Analysis** page uploads several images, applies one shared
  parameter set and submits them as a batch. A per-user ceiling (default 50
  queued jobs) caps runaway submissions.
- **`scripts/run_worker.py`** is a long-lived process that claims the oldest
  queued job, runs exactly the same `run_analysis()` function as the browser,
  archives the ZIP and deletes its scratch folder.
- **Monitoring**: queue health (waiting, running, oldest wait, worker
  heartbeat), per-batch progress, per-image status and error text, download
  buttons for finished archives.
- **One e-mail per batch**: images, successes, failures, elapsed time, one line
  per failure. A mail outage is recorded as an event and does not fail the
  batch.
- **Control**: cancel one queued image or every not-yet-started image of a
  batch; retry a failed or cancelled image with its stored parameters. A
  running image is never interrupted — the worker cannot safely stop
  mid-pipeline.
- **Safeguards**: free-disk check before claiming, three attempts per job,
  heartbeat requeue of jobs whose worker died, and a `SIGTERM` drain that lets
  the current job finish.

## 1.11 Operations and maintenance

- **Migrations** in `scripts/` (legacy DB import, batch tables, WCS/ZIP tables,
  hash scoping); batch migration writes a timestamped backup first.
- **Deployment** assets in `deploy/`: systemd units and installer, NSSM recipe,
  env templates, health checks.
- **Logs**: service log lines (with version) for logins, an optional in-app
  *Pipeline Logs* page gated by user ID (not username), and a per-run log inside
  every ZIP.
- **Caches**: one daily downloaded TNS catalogue shared by all users (with a
  lock file), cross-match frame caches, and Streamlit data caching.
- **Mirrors**: redundant SIMBAD/VizieR/Gaia endpoints, and CDS-listed HiPS
  mirrors for Aladin.

---

# Part 2 — Architecture

## 2.1 The five design principles

Read the code with these in mind; most decisions follow from them.

1. **One pipeline, two callers.** Interactive and batch runs both call
   `src.analysis_service.run_analysis()`. The function never imports Streamlit,
   takes its parameters explicitly, reports progress through a callback and
   returns paths/counts. That is what guarantees a setting behaves identically
   in the browser and in the queue.
2. **The browser is not the compute engine.** Streamlit renders and submits;
   the worker owns long jobs. Closing a tab cannot kill queued work.
3. **The database is the only queue.** Jobs are rows with a status, claimed
   atomically by SQL. No extra broker, no in-memory queue to lose on restart.
4. **Degrade, don't crash.** Missing WCS → instrumental photometry. Dead
   catalogue → empty annotation columns. No zero point → instrumental catalogue,
   no transient search. Unreachable mail server → batch still closes. Each
   failure is logged and reflected in the output, not thrown at the user.
5. **No invented metadata.** Headers are preserved rather than filled with
   plausible coordinates or scales; a missing pixel scale stops the run and asks
   the user.

## 2.2 The processes at a glance

```
                 ┌──────────────────────────────┐
   browser  ────▶│  Streamlit frontend           │
                 │  frontend.py → pages/login.py │
                 │            → pages/app.py     │
                 │            → pages/batch.py   │
                 └───────┬──────────────┬───────┘
                 HTTP    │              │  HTTP (uploads, queue, downloads)
                         ▼              ▼
        ┌────────────────────┐   ┌──────────────────────┐
        │ FastAPI (api/main) │   │ legacy Flask         │
        │ + batch_routes     │   │ (backend.py)         │
        └─────────┬──────────┘   └───────────┬──────────┘
                  │                          │
                  └──────────┬───────────────┘
                             ▼
                    ┌─────────────────┐
                    │  SQLite users.db│◀──────┐
                    └────────┬────────┘       │
                             │ claim/queue    │ status, events
                             ▼                │
                    ┌─────────────────┐       │
                    │ batch worker    │───────┘
                    │ run_worker.py   │
                    └────────┬────────┘
                             │ calls (in-process)
                             ▼
                    ┌─────────────────────────────┐
                    │ science core (src/)         │
                    │ astrometry, photometry,     │
                    │ calibration, cross-match,   │
                    │ transients, export          │
                    └──────────┬──────────────────┘
                               ▼
             rpp_data/fits/  ·  rpp_results/  ·  external services
```

| Process | Entry point | Responsibility | Lifetime |
| --- | --- | --- | --- |
| Frontend | `frontend.py` → `pages/*` | login, upload, render, submit batches, download | per browser session |
| API | `api/main.py` | accounts, config, uploads, batch/job/archive routes | long-lived service |
| Legacy backend | `backend.py` | same account/config API over Flask | optional service |
| Worker | `scripts/run_worker.py` | claim jobs, run pipeline, archive, notify | long-lived, **one per database** |

Why exactly one worker? The science modules keep process-global caches and
matplotlib's figure registry, so parallel jobs in one process are not safe. The
queue is a single-consumer design by choice, and the deployment docs say so.

## 2.3 Module map

### Frontend (`pages/`)

| Module | Role |
| --- | --- |
| `pages/login.py` | registration, login, password recovery, backend detection |
| `pages/app.py` | the interactive analysis page: parameters, upload, run, results, Aladin |
| `pages/batch.py` | upload several images, submit a batch, monitor, download |
| `pages/api_client.py` | the only HTTP client: endpoints, Basic auth, timeouts, permission checks |
| `pages/showlogs.py` | optional admin log viewer |

### Backend (`api/`, `backend.py`)

| Module | Role |
| --- | --- |
| `api/main.py` | FastAPI app, account/recovery/config/upload routes, lifespan setup |
| `api/batch_routes.py` | batch submit/list/detail/cancel, per-job detail/cancel/retry, archives, queue stats |
| `api/models.py` | SQLAlchemy models and job/file status enums |
| `api/schemas.py` | Pydantic request/response shapes |
| `api/security.py` | HTTP Basic authentication and route dependencies |
| `api/storage.py` | safe, user-scoped storage paths |
| `api/database.py` | engine, sessions, declarative base |
| `api/notifications.py` | SMTP transport shared by API (raises) and worker (never raises) |
| `api/time_utils.py` | shared naive-UTC timestamp helpers |
| `api/user_ids.py` | persistent account-ID reservations |
| `api/config.py` | paths, limits, CORS from the environment |
| `backend.py` | legacy Flask equivalent, same SQLite schema |

### Science core (`src/`)

| Module | Role |
| --- | --- |
| `analysis_service.py` | **the orchestrator**: `run_analysis()` end-to-end, Streamlit-free |
| `tools_pipeline.py` | background model, detection, aperture photometry, zero point, export helpers |
| `psf.py` | ePSF construction and PSF photometry |
| `astrometry.py` | local solve, online fallback, SCAMP refinement, WCS validation |
| `xmatch_catalogs.py` | Gaia, SIMBAD, Astro-Colibri, SkyBoT, AAVSO, quasars, 10 pc; deterministic annotation schema |
| `tns_catalog.py` | TNS staged-catalogue cache, lock, matching, Search API fallback |
| `transient.py` | survey template comparison, candidate filtering, cutouts |
| `catalog_mirrors.py` | mirror selection and retry for catalogue services |
| `pipeline.py`, `tools_app.py` | interactive page support: rendering, plots, Aladin payloads, ZIP creation |
| `db_tracking.py` | archive/WCS bookkeeping written from the frontend |
| `header_utils.py`, `utils.py` | header/WCS safety, naming, shared helpers |

### Scripts (`scripts/`)

`run_worker.py` (queue worker), `migrate_*.py` (schema/storage migrations),
`capture_golden_baselines.py` (regression baselines),
`satellite_trail_detector.py` (standalone ASTRiDE experiment, not wired into the
pipeline).

## 2.4 The interactive run, step by step

`run_analysis()` is a linear sequence of guarded steps. The percentages are the
progress values the page shows.

| Step | % | What happens | If it fails |
| --- | --- | --- | --- |
| loading | 5 | read FITS, pick the science HDU | run fails with a clear message |
| wcs | 10 | parse/validate the header WCS | solve instead |
| astrometry | 20 | local solve (budgeted), online fallback, validation, SCAMP refinement | continue with the original WCS, or without WCS |
| pixel scale | 30 | resolve scale; convert seeing to pixels | stop and ask for an override |
| airmass | 35 | read or compute; set RA/Dec | `N/A`, continue |
| photometry | 40 | background, detection, FWHM, aperture + PSF photometry, CR removal | fail if no source is detected |
| cross-match | 55 | match to Gaia DR3 | export instrumental catalogue |
| zero point | 65 | robust fit, colour term | export instrumental catalogue |
| calibration | 75 | calibrated magnitudes and errors, quality cuts | export instrumental catalogue |
| catalogue enhancement | 85 | SIMBAD, Astro-Colibri, TNS, SkyBoT, AAVSO, quasars, 10 pc | columns present but empty |
| transient search | 88 | survey comparison, filters, cutouts, CSV | skipped, catalogue unaffected |
| saving WCS FITS | 92 | solved copy into results + FITS storage | warning only |
| archiving | 96 | build the ZIP | run fails if the ZIP cannot be written |
| done | 100 | result object with summary and paths | — |

The function **returns** a result object rather than raising for pipeline
problems: `status`, `zip_path`, WCS copy path, a summary dict (WCS present,
zero point, colour term, source counts, elapsed time) and solver notes. Only
unclassifiable programming errors escape.

## 2.5 The batch lifecycle

```
submit ──▶ QUEUED ──claim──▶ RUNNING ──ok──▶ SUCCEEDED
             │                  │
             │                  └──error─▶ FAILED ──retry──┐
             └──cancel──▶ CANCELLED ────────retry─────────┘
                                   (back to QUEUED, same parameters)
```

- The API validates the submission (colliding base filenames, invalid
  parameters, per-user ceiling) and inserts one job per image plus the
  `analysis_batches` row.
- The worker claims atomically, writes a heartbeat, records events, runs the
  job in a scratch folder, moves the ZIP to the user's archive directory, links
  the WCS FITS copy, and when the last image of a batch reaches a terminal state
  sends **one** e-mail and closes the batch.
- `job_events` is the audit trail the UI shows per image.
- Stale `RUNNING` rows (dead worker) are requeued automatically; a retried or
  requeued job gets at most three attempts.

## 2.6 The database

One SQLite file, shared by the API, the legacy backend, the worker and the
frontend (through `RPP_DB_PATH`).

| Table | Holds |
| --- | --- |
| `users` | credentials, e-mail, per-user config JSON |
| `recovery_codes` | hashed reset codes with expiry (naive UTC) |
| `fits_files` | uploaded assets: owner, path, hash, status |
| `analysis_batches` | one row per submission: parameters, counters, notification state |
| `analysis_jobs` | one row per image: status, attempts, heartbeat, error, archive link |
| `job_events` | timestamped progress/failure trail per job |
| `wcs_fits_files` | WCS-solved FITS copies per user |
| `zip_archives` | result archives per user |
| `wcs_fits_zip_assoc` | which WCS copy belongs to which archive |
| `rpp_user_id_reservations` | reserved account IDs, so IDs are never reused |

## 2.7 Files on disk

```
rpp_data/fits/private_v2/user_{id}/YYYY/MM/   uploaded and WCS-solved FITS
rpp_results/private_v2/user_{id}/YYYY/MM/     result ZIP archives
rpp_results/…/work_<id>/                      scratch folder of a live run
/tmp/rpp_private_v2/user_{id}/                staged uploads (stale ones cleaned)
users.db                                      the shared database
```

Paths are stored in the database as relative paths and resolved per root
(`RPP_FITS_ROOT`, `RPP_RESULTS_ROOT`), so moving a volume only changes
configuration. One known inconsistency: uploads use UTC for the `YYYY/MM`
folder while WCS copies and archives use local time — paths come from the
database, so nothing breaks, but one image can span two month folders.

## 2.8 External dependencies and how they fail

| Dependency | Used for | Failure behaviour |
| --- | --- | --- |
| local Astrometry.net (`solve-field`) | blind solving | online fallback; else continue without WCS |
| Astrometry.net API | solve fallback | skipped without a key |
| SCAMP + Pan-STARRS DR1 | WCS refinement | keep the best available WCS |
| Gaia DR3 TAP (+ mirrors) | calibration | instrumental catalogue |
| SIMBAD / VizieR / AAVSO (+ mirrors) | annotations | empty annotation columns |
| SkyBoT | Solar System rejection | candidates not filtered, noted |
| Astro-Colibri API | transient alerts | empty columns; needs a key |
| TNS staged CSV / mirror / API | transient names | previous cached copy; empty columns otherwise |
| PanSTARRS / SkyMapper | transient templates | search skipped |
| CDS HiPS mirrors | Aladin imagery | mirror probe, then second survey |
| SMTP | recovery and batch mail | recovery reports an error; batch records `notify_failed` |

## 2.9 Configuration

Everything is environment-driven; the same variables must be visible to the
API, the worker and the frontend.

| Variable | Purpose |
| --- | --- |
| `RPP_DB_PATH` | shared SQLite database |
| `RPP_FITS_ROOT`, `RPP_RESULTS_ROOT` | storage roots |
| `RPP_API_URL`, `RPP_LEGACY_URL` | frontend endpoints |
| `RPP_CORS_ORIGINS` | allowed frontend origins |
| `RPP_MAX_UPLOAD_MB` (500), `RPP_MAX_QUEUED_JOBS_PER_USER` (50) | limits |
| `RPP_LOCAL_ASTROMETRY_TIMEOUT_SECONDS` (180) | local solve budget |
| `RPP_MIN_FREE_DISK_BYTES` | worker refuses to claim below it (0 disables) |
| `RPP_SCAMP_EXECUTABLE`, `RPP_SCAMP_KEEP_WORKDIR` | refinement binary / debugging |
| `RPP_LOG_ADMIN_USER_IDS` | who may open the log page (IDs, not names) |
| `ASTROMETRY_API_KEY` | online solve fallback |
| `TNS_API_KEY`, `TNS_BOT_ID`/`TNS_BOT_NAME` (or user pair) | TNS API fallback |
| `RPP_TNS_CACHE_DIR`, `RPP_TNS_CATALOG_PATH`, `RPP_TNS_MIRROR_URL` | TNS catalogue source |
| `SMTP_SERVER`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS_ENCODED` | mail |
| `APP_ENV` | selects the development database name |

Deployment templates and the rationale live in `deploy/README.md`.

## 2.10 How the project protects itself

The suite (`tests/`, 38 modules, ~857 tests) is organised by risk rather than
by file:

- **Science correctness**: photometry, background, WCS integrity, header
  safety, golden-baseline byte comparisons on a real image.
- **Network resilience**: every catalogue service stubbed as failing, slow or
  empty; assertions that columns, files and logs stay consistent.
- **Queue and storage**: job schema, worker claim/heartbeat/retry/cancel, batch
  API, per-user storage security, upload idempotency, session isolation.
- **Interface**: UI regressions, batch page, band preselection, verbosity
  policy (only two analysis warnings are allowed; everything else is an info
  note).
- **Contracts and docs**: documentation builds without warnings, code/message
  strings match the user guide, version consistency, runtime compatibility,
  date-independence of time-based expectations.

Two conventions worth knowing when changing the code:

- Analysis behaviour must be identical in both paths, so changes belong in
  `analysis_service.py` and the science modules, never duplicated in
  `pages/app.py`.
- New user-visible strings that the documentation quotes are checked by tests;
  update the guide and the changelog with the code.

---

# Glossary

| Term | Meaning |
| --- | --- |
| **FITS** | standard astronomical image file format; carries pixels plus a text header |
| **HDU** | one header/data block inside a FITS file; multi-extension files hold several |
| **WCS** | World Coordinate System: the header description mapping pixels to sky coordinates |
| **Plate solving** | recovering the WCS by matching detected stars to a reference catalogue |
| **Airmass** | how much atmosphere the light crossed; used in calibration |
| **FWHM** | full width at half maximum: the measured size of a star image ("seeing") |
| **Aperture photometry** | summing pixels inside a circle around a star, minus local background |
| **PSF / ePSF** | point-spread function / empirical PSF: the star's light profile, fitted to measure flux |
| **Zero point** | the constant converting instrumental magnitudes to calibrated ones |
| **Colour term** | first-order correction for the difference between the filter and the catalogue band |
| **Sigma clipping** | iterative outlier rejection based on standard deviations |
| **Cross-match** | pairing detected sources with catalogue entries by sky position |
| **Transient** | an object that appeared, faded or moved since the reference survey image |
| **TNS** | Transient Name Server, the IAU registry of supernovae and other transients |
| **VOTable** | XML table format used by the Virtual Observatory |
| **ZIP archive** | the single downloadable bundle of one run's results |

---

# Where to go next

| If you want to… | Read |
| --- | --- |
| install and run it | `README.md`, `docs/installation.rst` |
| follow a full session | `docs/TUTORIAL.md` (English), `docs/TUTORIAL_FR.md` |
| understand a feature in depth | `docs/features.rst`, `docs/user_guide.rst` |
| operate the queue | `deploy/README.md`, `docs/batch_analysis.rst` |
| see the formulas and error budget | `docs/PHOTOMETRY_FORMULAS.md`, `docs/ERROR_BUDGET_REVIEW.md` |
| know what changed | `changelog.md`, `docs/changelog.rst` |
| fix a problem | `docs/troubleshooting.rst` |
