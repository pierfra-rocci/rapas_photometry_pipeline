Batch Analysis
==============

The **Batch Analysis** page (``pages/batch.py``) queues several FITS images at
once and lets the browser go. One parameter set applies to the whole batch, a
background worker processes the images one after another, every image is
archived like an interactive run, and one email can report the outcome.

Use it for a night of frames from the same instrument and filter. For a single
image, or to inspect intermediate plots while the run happens, use the
interactive page instead: both paths call the same ``run_analysis()`` from
``src/analysis_service.py``, so the science is identical.

How the queue works
-------------------

1. The page uploads each file through the normal FITS endpoint
   (``POST /api/upload/fits``), so duplicates and the storage layout behave as
   in the interactive flow.
2. ``POST /api/batches`` validates the parameters, the FITS ids, the filenames
   and the per-user queue ceiling before writing anything, then creates one
   ``analysis_jobs`` row per image, all sharing the batch's serialized
   parameters.
3. The worker (``scripts/run_worker.py``) claims the oldest queued job with a
   single ``BEGIN IMMEDIATE`` transaction, runs the analysis into a scratch
   directory, moves the ZIP into the user's monthly archive, records the
   archive rows, and deletes the scratch directory.
4. When the last job of a batch reaches a terminal state the worker closes the
   batch and sends the completion email, once.

Nothing about the run depends on the Streamlit session: closing the tab, losing
the connection or restarting Streamlit does not affect queued work. Restarting
the *worker* is safe too — it finishes the job in flight on ``SIGTERM`` and
requeues a job whose heartbeat went stale.

Submitting a batch
------------------

Prerequisites:

- the FastAPI backend is running (the legacy Flask backend does not serve the
  batch routes);
- one worker is running against the same database;
- on a database created before the batch feature, ``scripts/migrate_batch_jobs.py``
  has been run (see `Upgrading an existing database`_).

On the page:

1. Set the shared parameters in the sidebar. They are the same controls the
   interactive page uses, except the coordinate override, which a batch cannot
   supply per image: **Estimated seeing**, **Detection threshold**, **Aperture
   radius (× FWHM)**, **Edge mask**, **Maximum magnitude error**, **Effective
   gain** (0 = from header), **Reference catalogue band**, **Catalogue magnitude
   limit**, **Astrometry check**, **Enable Transient Finder** and **Pixel scale
   override** (0 = from header).
2. Drop the FITS files on **FITS images** (``.fits``, ``.fit``, ``.fts``,
   ``.fits.gz``, ``.fz``). A review table lists each file with its size, FILTER
   and INSTRUME; it is deliberately read-only, because one parameter set applies
   to the whole batch.
3. Optionally give the batch a **label** (for example ``night 2026-11-27``); it
   appears in the batch table and in the email.
4. Leave **Email me when the batch finishes** ticked to receive a summary. The
   box is disabled when the API reports that SMTP is not configured.
5. Click **Queue batch analysis**. Files are uploaded one by one with a progress
   bar; if some uploads fail, the rest are still submitted and the failures are
   listed. The confirmation names the batch id and the number of images queued.

**Reference catalogue band** offers the same list as the interactive sidebar
(the versioned RAPAS bands, Johnson-Cousins UBVRI and SDSS ugriz). While the
files are reviewed the page preselects the band the
headers name, using the same table as the interactive page: ``RAPAS A`` →
Gaia G, ``RAPAS C`` → Gaia RP, ``R``/``Cousins R`` → Johnson-Cousins R, and
``r_sdss``/``rsdss`` → SDSS r. A manual choice made afterwards is kept and
replaces the preselect caption. When the uploaded headers name different
filters the selection is left alone and a warning points out that one band
covers the whole batch.

Johnson-Cousins R and SDSS r are different bands, so the two menu entries are
labelled with their system rather than with a bare letter.

Because the band is one setting for the whole batch, the page cannot mix g and
RP frames in one submission. A client that leaves
``filter_band`` out of ``POST /api/batches`` gets the band named by each
image's own ``FILTER`` header instead (``RAPAS A`` selects Gaia G, ``RAPAS C``
selects Gaia RP, ``RAPAS_G``/``RAPAS_GRP`` likewise, ``R`` Johnson-Cousins R and
``rsdss`` SDSS r). Unreadable headers, and filters the batch menu cannot
calibrate, keep the band the client submitted (Gaia G when it sends none). An explicit ``filter_band`` is stored with every
image of the batch, as before.

The per-user ceiling on waiting images is ``RPP_MAX_QUEUED_JOBS_PER_USER``
(default 50). Submitting above it answers ``429`` and queues nothing; wait for
the queue to drain or raise the limit deliberately.

Monitoring
----------

**Your batches** refreshes every five seconds without rerunning the page:

- a queue-health row (waiting, running, oldest wait, worker heartbeat) from
  ``GET /api/queue/stats`` above the table, with a warning when images are
  waiting but the worker has not reported recently;
- the batch table shows id, label, status, image count, progress, queued /
  running / succeeded / failed / cancelled counts and the submission and finish
  times;
- every batch has a **Batch N results** expander with one row per image (name,
  status, progress, error message), a **Retry** button for each failed or
  cancelled image and, for each succeeded archive, a **Prepare … ZIP** button
  followed by a **Download ….zip** button.

A failed image keeps its diagnostic trail in ``job_events``: the validation
message, the step it reached, and the tail of its log. ``GET /api/jobs/{id}``
returns that trail; the archive of a failed image does not exist, so there is
nothing to download for it.

Cancelling queued work
----------------------

Every batch that still has waiting images gets an expander under **Your
batches**, with two controls:

- **Cancel selected image** stops the image chosen in the list;
- **Cancel whole batch** stops every image of that batch that has not started.

Only ``queued`` images can be cancelled. An image the worker has already claimed
is ``running`` and finishes normally: interrupting the pipeline midway would
leave nothing usable. Cancelled images get a ``cancelled`` event in their audit
trail, produce no archive, and are counted in the batch's **cancelled** column.

When the last active image of a batch is cancelled the batch is complete, but
no second email is sent for that: the worker's next poll closes the batch and
sends the one summary (with ``Cancelled: n``) if one was requested. That is why
``GET /api/queue/stats`` can briefly report ``batches_awaiting_notification``.

A running image cannot be stopped from the page at all. If a worker must be
stopped, ``systemctl stop rpp-worker`` finishes the image in flight first; a
kill that skips that path leaves the row ``running`` and the heartbeat requeue
re-runs it.

Retrying a failed or cancelled image
------------------------------------

A failed or cancelled image can be queued again without re-uploading it: open
its batch under **Your batches** and press **Retry …** next to the image. The
same job row goes back to ``queued`` with its stored parameters, an empty error
field and a fresh attempt budget, so the worker picks it up like any other
queued image. The audit trail keeps the failure that preceded the retry, and
the batch becomes active again: when the retried image ends, the worker closes
the batch once more and sends the summary again (with the final counts) if the
batch asked for email.

Only ``failed`` and ``cancelled`` images can be retried. A ``queued`` one is
already waiting, a ``running`` one belongs to the worker, and a ``succeeded``
one would be a new submission. Retrying counts against
``RPP_MAX_QUEUED_JOBS_PER_USER`` like any other queued image (``429`` when the
queue is full). Nothing is retried automatically.

Results and storage
-------------------

Each succeeded image produces its own ZIP, exactly like an interactive run
(catalogues, VOTable, log, plots, header copy). Cancelled and failed images
produce none; their audit trail stays in ``job_events``. The worker moves it to
``private_v2/user_<id>/YYYY/MM/`` under ``RPP_RESULTS_ROOT`` and records it in
``zip_archives`` / ``wcs_fits_files``, so it also appears in the archive browser.

Configuration
-------------

The API and the worker read the same settings; keep the two service
environments in sync.

- ``RPP_DB_PATH``: the SQLite file shared with the API and the queue.
- ``RPP_FITS_ROOT``: pristine uploads the worker reads.
- ``RPP_RESULTS_ROOT``: archives, scratch directories and ZIP rows.
- ``RPP_MAX_QUEUED_JOBS_PER_USER`` (API): waiting-image ceiling, default 50.
- ``RPP_MIN_FREE_DISK_BYTES`` (worker): free space required before claiming a
  job, default 2 GiB, ``0`` disables. With too little space the jobs stay
  ``QUEUED`` instead of failing one by one.
- ``RPP_APP_URL`` (worker): adds a "Details" link to the email.
- ``SMTP_SERVER``, ``SMTP_PORT``, ``SMTP_USER`` and ``SMTP_PASS_ENCODED``:
  completion mail and password recovery; the last one is the base64 password.

Worker flags: ``--db``, ``--once`` (process at most one job), ``--poll-seconds``
(default 5), ``--job-timeout`` (default 1800, ``0`` disables) and
``--max-attempts`` (default 3).

Run **one** worker per database. Claiming itself is safe, but the heartbeat
requeue assumes a known poll interval, a job's scratch directory is
deterministic, and analysis is CPU-bound, so a second process adds contention
rather than throughput.

.. code-block:: bash

   python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
   python scripts/run_worker.py
   streamlit run frontend.py

A monitoring probe can poll ``GET /api/queue/stats`` (authenticated) for the
job counts per status, the oldest queued age, the last worker heartbeat age and
the number of finished batches still awaiting their closing sweep. The payload
is deployment-wide and carries no account, filename or label detail. A growing
``queued`` count with no recent heartbeat means the worker is not draining;
``batches_awaiting_notification`` should return to zero within one poll
interval.

For systemd units, an NSSM recipe, environment-file examples and health checks,
see ``deploy/README.md`` in the repository; the implementation notes are in
``docs/batch_resume.md``.

The completion email
--------------------

With ``SMTP_SERVER``, ``SMTP_PORT``, ``SMTP_USER`` and ``SMTP_PASS_ENCODED``
set, ``api.notifications.is_configured()`` is true and the checkbox is
available. The message is plain text and contains:

- the batch id and label, and the number of images;
- succeeded and failed counts and the elapsed wall-clock time;
- one line per failed image with its error message;
- an optional *Details* link when ``RPP_APP_URL`` is set.

The send is best effort by design: an unreachable server records a
``notify_failed`` event and the batch still finishes. ``notified_at`` is set even
when delivery fails, so a batch is never retried forever for a mail problem —
check the job events if a message does not arrive.

Upgrading an existing database
------------------------------

The batch feature added ``analysis_batches``, the batch columns on
``analysis_jobs`` and ``job_events``. On a database created by an older release,
run:

.. code-block:: bash

   python scripts/migrate_batch_jobs.py --db-path users.db

The script writes ``<stem>_backup_<YYYYmmdd_HHMMSS>.db`` next to the database
before touching it, refuses to rebuild non-empty queue tables without
``--force``, and is a no-op on an already migrated database. It rebuilds only
the queue tables; ``users``, ``fits_files`` and ``zip_archives`` are left
untouched.

Troubleshooting
---------------

**Jobs stay** ``QUEUED``.
   No worker is running, the worker and the API point at different
   ``RPP_DB_PATH`` files, or the results volume is below
   ``RPP_MIN_FREE_DISK_BYTES`` (the worker logs one line per minute instead of
   claiming). ``GET /api/queue/stats`` distinguishes them: a long
   ``oldest_queued_age_seconds`` with no running job and a stale
   ``last_heartbeat_age_seconds`` points at a missing worker.

**The batch never sends email.**
   The checkbox is disabled when SMTP is not configured; if it was submitted
   with the box ticked and no message arrived, look for ``notified`` or
   ``notify_failed`` in the job events.

**``429 Queue limit reached``.**
   ``RPP_MAX_QUEUED_JOBS_PER_USER`` waiting images already exist for the
   account.

**An image failed.**
   Open its row in the batch expander or ``GET /api/jobs/{id}``; the failure
   message is in ``error_message`` and the log tail in the events. Common causes
   are an unsolvable field, a corrupt file and a missing index set for
   ``solve-field``.

**The worker restarted mid-job.**
   The job is requeued and re-run; the attempt counter and a ``requeued`` event
   record it. After ``--max-attempts`` the job is failed with an explanatory
   message instead of looping.

**Windows loses the per-job timeout.**
   ``SIGALRM`` does not exist there, so ``--job-timeout`` is not enforced; a
   hung job is recovered by the heartbeat requeue.
