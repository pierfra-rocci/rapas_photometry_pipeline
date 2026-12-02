"""Headless batch worker: claim queued jobs, run them, archive and notify.

Why a separate process
----------------------
A Streamlit script run dies with its browser session, so it cannot own the
queue. This worker is an ordinary long-lived process that reads ``analysis_jobs``
from the shared SQLite database, claims one job atomically, executes
:func:`src.analysis_service.run_analysis` (which never touches Streamlit), moves
the result archive into the user's results area and sends one email per batch.

Concurrency is deliberately 1: the science modules keep process-global caches
(``_GAIA_MIRROR_CLIENT``, the TNS warm-up thread) and matplotlib's figure
registry, so parallel jobs in one process are not safe. Run one worker.

Usage
-----
    python scripts/run_worker.py                # loop forever
    python scripts/run_worker.py --once         # process at most one job
    python scripts/run_worker.py --poll-seconds 5 --job-timeout 1800

Before the first run, the queue tables must carry the batch schema:

    python scripts/migrate_batch_jobs.py
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:  # allow ``python scripts/run_worker.py``
    sys.path.insert(0, str(PROJECT_ROOT))

import matplotlib

matplotlib.use("Agg", force=True)

from api.config import DB_PATH, FITS_STORAGE_ROOT, RESULTS_ROOT  # noqa: E402
from api.models import JobStatus  # noqa: E402
from api.notifications import try_send_email  # noqa: E402
from src.analysis_service import (  # noqa: E402
    AnalysisParameters,
    AnalysisResult,
    run_analysis,
)

# A job that has not written a heartbeat for this many poll intervals is
# assumed dead and put back in the queue.
STALE_HEARTBEAT_FACTOR = 3
MAX_ATTEMPTS = 3
JOB_TIMEOUT_SECONDS = 30 * 60
POLL_SECONDS = 5.0
EVENT_MESSAGE_LIMIT = 4000

# Refuse to claim a job when the results volume has less than this much free
# space. A run writes scratch products and a monthly ZIP next to the archive,
# so claiming on a full disk would fail the job (and burn a retry) for a reason
# the user cannot fix. Override with ``RPP_MIN_FREE_DISK_BYTES``; 0 disables.
MIN_FREE_DISK_BYTES = int(os.getenv("RPP_MIN_FREE_DISK_BYTES", str(2 * 1024**3)))
# The loop re-checks on every poll; log the refusal at most this often so a
# full disk does not flood the log.
DISK_WARNING_INTERVAL = 60.0
_disk_warning_at = 0.0

# A service manager stops the worker with SIGTERM. Setting a flag instead of
# exiting inside the handler lets the job in flight finish, so a restart does
# not leave a RUNNING row and a half-written scratch directory behind (the next
# poll would requeue it and re-run the whole analysis).
_stop_requested = threading.Event()


def request_stop(_signum: int = 0, _frame: Any = None) -> None:
    """Ask the loop to exit once the current job (if any) is finished."""
    _stop_requested.set()


def stop_requested() -> bool:
    return _stop_requested.is_set()

# SQLAlchemy's SAEnum persists the enum *name*, not its value, so every raw
# query below must compare against these names. Using the values ('queued')
# silently matches nothing.
QUEUED = JobStatus.QUEUED.name
RUNNING = JobStatus.RUNNING.name
SUCCEEDED = JobStatus.SUCCEEDED.name
FAILED = JobStatus.FAILED.name
CANCELLED = JobStatus.CANCELLED.name


class JobTimeout(RuntimeError):
    """Raised inside a running job when its wall-clock budget is exhausted."""


@dataclass
class WorkerConfig:
    """Settings that tests override and production reads from the environment."""

    db_path: Path = Path(DB_PATH)
    fits_root: Path = Path(FITS_STORAGE_ROOT)
    results_root: Path = Path(RESULTS_ROOT)
    worker_id: str = f"worker-{os.getpid()}"
    job_timeout: float = JOB_TIMEOUT_SECONDS
    stale_after: float = POLL_SECONDS * STALE_HEARTBEAT_FACTOR
    max_attempts: int = MAX_ATTEMPTS
    min_free_disk_bytes: int = MIN_FREE_DISK_BYTES


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    """Return UTC `now` in the format SQLite's CURRENT_TIMESTAMP writes."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def free_disk_bytes(path: Path | str) -> int:
    """Free bytes on the volume that will hold ``path``.

    The results root may not exist yet on a fresh deployment, and
    ``shutil.disk_usage`` needs an existing path, so walk up to the nearest
    ancestor (``Path.anchor`` is the last resort).
    """
    target = Path(path)
    while not target.exists() and target.parent != target:
        target = target.parent
    return int(shutil.disk_usage(str(target)).free)


def check_disk_space(config: WorkerConfig) -> tuple[bool, int]:
    """Return ``(enough, free_bytes)`` for the results volume."""
    free = free_disk_bytes(config.results_root)
    return free >= max(config.min_free_disk_bytes, 0), free


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open the shared database with the pragmas the queue needs.

    ``busy_timeout`` matters because interactive Streamlit sessions write to
    the same file; WAL keeps a reader (the API) from blocking the worker's
    short write transactions.
    """
    connection = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def add_event(
    conn: sqlite3.Connection, job_id: int, event_type: str, message: str
) -> None:
    """Append one audit-trail row, trimming runaway messages."""
    text = message if len(message) <= EVENT_MESSAGE_LIMIT else message[-EVENT_MESSAGE_LIMIT:]
    conn.execute(
        "INSERT INTO job_events (job_id, event_type, message) VALUES (?, ?, ?)",
        (job_id, event_type, text),
    )


def requeue_stale(
    conn: sqlite3.Connection,
    stale_after: float,
    max_attempts: int = MAX_ATTEMPTS,
) -> int:
    """Put silent ``running`` jobs back in the queue (or fail them).

    Called at startup and on every idle poll: a worker killed mid-job leaves the
    row in ``running`` forever otherwise, and the batch would never finish.

    Failing the last job of a batch here is a terminal transition like any
    other; it owes the user an email, which the caller sends through
    :func:`notify_pending_batches`.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(seconds=stale_after)
    ).strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        f"""
        SELECT id, batch_id, attempt_count
        FROM analysis_jobs
        WHERE status = '{RUNNING}'
          AND (heartbeat_at IS NULL OR heartbeat_at < ?)
        """,
        (cutoff,),
    ).fetchall()

    touched = 0
    for row in rows:
        touched += 1
        if int(row["attempt_count"] or 0) >= max_attempts:
            message = (
                "Worker stopped responding and the retry limit "
                f"({max_attempts}) was reached."
            )
            conn.execute(
                f"""
                UPDATE analysis_jobs
                SET status = '{FAILED}',
                    error_message = ?,
                    current_step = 'failed',
                    completed_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (message, _now(), _now(), row["id"]),
            )
            add_event(conn, row["id"], "failed", message)
        else:
            conn.execute(
                f"""
                UPDATE analysis_jobs
                SET status = '{QUEUED}',
                    worker_id = NULL,
                    heartbeat_at = NULL,
                    current_step = 'requeued',
                    updated_at = ?
                WHERE id = ?
                """,
                (_now(), row["id"]),
            )
            add_event(
                conn,
                row["id"],
                "requeued",
                "The worker running this image stopped responding; requeued.",
            )
    return touched


# Fair ordering: oldest queued job per user, then the user with the fewest
# processed jobs. A 30-image batch therefore cannot starve a one-image batch
# submitted by somebody else.
CANDIDATE_SQL = f"""
SELECT j.id AS id
FROM analysis_jobs j
WHERE j.status = '{QUEUED}'
  AND j.id = (
      SELECT MIN(x.id) FROM analysis_jobs x
      WHERE x.user_id = j.user_id AND x.status = '{QUEUED}'
  )
ORDER BY (
    SELECT COUNT(*) FROM analysis_jobs y
    WHERE y.user_id = j.user_id
      AND y.status IN ('{RUNNING}', '{SUCCEEDED}', '{FAILED}')
) ASC, j.id ASC
LIMIT 1
"""


def reserve_job(
    conn: sqlite3.Connection, worker_id: str
) -> Optional[sqlite3.Row]:
    """Atomically claim the next queued job and return its joined row.

    ``BEGIN IMMEDIATE`` takes SQLite's write lock before the candidate is read,
    so a second worker cannot read the same row: it blocks until this
    transaction commits and then finds the job already ``running``. The
    ``AND status = 'queued'`` guard in the UPDATE is a second line of defence.

    (An ``UPDATE … RETURNING`` with a CTE over the same table was tried and is
    wrong: SQLite may evaluate the CTE against the already-updated rows, so the
    candidate becomes invisible and the claim silently matches nothing.)
    """
    now = _now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidate = conn.execute(CANDIDATE_SQL).fetchone()
        if candidate is None:
            conn.execute("COMMIT")
            return None
        cursor = conn.execute(
            f"""
            UPDATE analysis_jobs
            SET status = '{RUNNING}',
                worker_id = ?,
                started_at = ?,
                heartbeat_at = ?,
                attempt_count = attempt_count + 1,
                progress = 0,
                current_step = 'starting',
                updated_at = ?
            WHERE id = ? AND status = '{QUEUED}'
            """,
            (worker_id, now, now, now, candidate["id"]),
        )
        if cursor.rowcount != 1:  # pragma: no cover - guarded by IMMEDIATE
            conn.execute("ROLLBACK")
            return None
        job_id = int(candidate["id"])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    add_event(conn, job_id, "started", f"Claimed by {worker_id}.")
    return conn.execute(
        """
        SELECT j.*, f.stored_relpath AS fits_relpath,
               f.original_filename AS original_filename,
               u.username AS username, u.email AS email,
               b.label AS batch_label, b.notify_email AS notify_email
        FROM analysis_jobs j
        JOIN fits_files f ON f.id = j.fits_file_id
        JOIN users u ON u.id = j.user_id
        LEFT JOIN analysis_batches b ON b.id = j.batch_id
        WHERE j.id = ?
        """,
        (job_id,),
    ).fetchone()


def heartbeat(
    conn: sqlite3.Connection, job_id: int, progress: int, step: str
) -> None:
    """Publish progress and the liveness stamp the requeue check reads."""
    conn.execute(
        """
        UPDATE analysis_jobs
        SET progress = ?, current_step = ?, heartbeat_at = ?, updated_at = ?
        WHERE id = ?
        """,
        (max(0, min(100, int(progress))), step[:255], _now(), _now(), job_id),
    )


def _record_archive(
    conn: sqlite3.Connection, user_id: int, filename: str, relpath: str
) -> int:
    """Insert (or reuse) the ``zip_archives`` row for a finished job."""
    existing = conn.execute(
        "SELECT id FROM zip_archives WHERE user_id = ? AND stored_relpath = ?",
        (user_id, relpath),
    ).fetchone()
    if existing is not None:
        return int(existing["id"])
    cursor = conn.execute(
        """
        INSERT INTO zip_archives (user_id, archive_filename, stored_relpath)
        VALUES (?, ?, ?)
        """,
        (user_id, filename, relpath),
    )
    return int(cursor.lastrowid)


def _record_wcs_fits(
    conn: sqlite3.Connection,
    user_id: int,
    original_filename: str,
    stored_filename: str,
    has_wcs: bool,
) -> Optional[int]:
    """Insert (or reuse) the ``wcs_fits_files`` row for the stored copy."""
    if not stored_filename:
        return None
    existing = conn.execute(
        "SELECT id FROM wcs_fits_files WHERE user_id = ? AND stored_filename = ?",
        (user_id, stored_filename),
    ).fetchone()
    if existing is not None:
        return int(existing["id"])
    cursor = conn.execute(
        """
        INSERT INTO wcs_fits_files
            (user_id, original_filename, stored_filename, has_wcs)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, original_filename, stored_filename, 1 if has_wcs else 0),
    )
    return int(cursor.lastrowid)


def _link_fits_to_zip(
    conn: sqlite3.Connection, wcs_fits_id: int, archive_id: int
) -> None:
    """Create the association the existing archive browser reads."""
    exists = conn.execute(
        """
        SELECT id FROM wcs_fits_zip_assoc
        WHERE wcs_fits_id = ? AND zip_archive_id = ?
        """,
        (wcs_fits_id, archive_id),
    ).fetchone()
    if exists is None:
        conn.execute(
            """
            INSERT INTO wcs_fits_zip_assoc (wcs_fits_id, zip_archive_id)
            VALUES (?, ?)
            """,
            (wcs_fits_id, archive_id),
        )


def _resolve_fits_path(relpath: str, fits_root: Path) -> Path:
    """Resolve a stored FITS relpath, refusing anything outside the root."""
    root = Path(fits_root).resolve()
    candidate = Path(relpath)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError(f"Refusing to read outside the FITS root: {relpath!r}")
    return candidate


def _run_with_timeout(
    seconds: float, func: Callable[[], AnalysisResult]
) -> AnalysisResult:
    """Run *func* under a wall-clock budget where the platform allows it.

    ``SIGALRM`` only exists on POSIX and only fires on the main thread. On
    Windows the budget is skipped and a warning is printed once per job; the
    heartbeat/requeue path still recovers a genuinely hung job.
    """
    if (
        seconds <= 0
        or not hasattr(signal, "SIGALRM")
        or threading.current_thread() is not threading.main_thread()
    ):
        return func()

    def _handler(_signum: int, _frame: Any) -> None:
        raise JobTimeout(f"Job exceeded its {int(seconds)} s time budget.")

    previous = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(int(seconds))
    try:
        return func()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


# ---------------------------------------------------------------------------
# One job
# ---------------------------------------------------------------------------


def _output_dir(config: WorkerConfig, job: sqlite3.Row) -> Path:
    """Scratch directory for a single run, deleted when the job ends."""
    batch_part = f"batch_{job['batch_id']}" if job["batch_id"] else "batch_manual"
    return (
        Path(config.results_root)
        / "private_v2"
        / f"user_{int(job['user_id'])}"
        / batch_part
        / f"job_{int(job['id'])}"
    )


def _archive_dir(config: WorkerConfig, user_id: int) -> Path:
    """Monthly archive directory, matching ``ensure_user_archive_directory``."""
    now = datetime.now()
    path = (
        Path(config.results_root)
        / "private_v2"
        / f"user_{int(user_id)}"
        / f"{now:%Y}"
        / f"{now:%m}"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def _move_archive(zip_path: Path, archive_dir: Path, job_id: int) -> Path:
    """Move the ZIP into the archive directory without a partial file window.

    ``run_analysis`` writes the ZIP in the scratch directory; ``os.replace``
    makes it appear complete in its final location or not at all.
    """
    target = archive_dir / zip_path.name
    if target.exists():
        target = archive_dir / f"{zip_path.stem}_job{job_id}{zip_path.suffix}"
    os.replace(zip_path, target)
    return target


def process_job(
    conn: sqlite3.Connection,
    config: WorkerConfig,
    job: sqlite3.Row,
    *,
    runner: Callable[..., AnalysisResult] = run_analysis,
) -> AnalysisResult:
    """Execute, finalise and clean up one reserved job."""
    job_id = int(job["id"])
    user_id = int(job["user_id"])
    output_dir = _output_dir(config, job)
    output_dir.mkdir(parents=True, exist_ok=True)

    parameters = AnalysisParameters()
    if job["parameters_json"]:
        try:
            parameters = AnalysisParameters(**json_loads(job["parameters_json"]))
        except Exception as exc:  # noqa: BLE001 - stored payload is untrusted
            result = AnalysisResult(
                status="failed",
                error=f"Stored parameters are invalid: {exc}",
            )
            _fail(conn, job_id, result.error or "Invalid parameters", output_dir)
            return result

    last_step = {"name": ""}

    def reporter(step: str, percent: Optional[int] = None) -> None:
        value = percent if percent is not None else 0
        heartbeat(conn, job_id, value, step)
        if step != last_step["name"]:
            last_step["name"] = step
            add_event(conn, job_id, f"step:{step}", f"{step} ({value}%)")

    try:
        fits_path = _resolve_fits_path(job["fits_relpath"], config.fits_root)
        result = _run_with_timeout(
            config.job_timeout,
            lambda: runner(
                fits_path,
                parameters,
                output_dir,
                user_id=user_id,
                original_filename=job["original_filename"],
                username=job["username"],
                reporter=reporter,
                archive_dir=output_dir,
            ),
        )
    except JobTimeout as exc:
        result = AnalysisResult(status="failed", error=str(exc))
    except Exception as exc:  # noqa: BLE001 - never let one job kill the loop
        traceback.print_exc()
        result = AnalysisResult(
            status="failed", error=f"{type(exc).__name__}: {exc}"
        )

    if result.status == "succeeded" and result.zip_path is not None:
        try:
            archive_dir = _archive_dir(config, user_id)
            target = _move_archive(Path(result.zip_path), archive_dir, job_id)
            archive_id = _record_archive(conn, user_id, target.name, str(target))
            wcs_id = _record_wcs_fits(
                conn,
                user_id,
                job["original_filename"],
                result.wcs_fits_relpath or "",
                bool(result.summary.get("has_wcs", True)),
            )
            if wcs_id is not None and archive_id:
                _link_fits_to_zip(conn, wcs_id, archive_id)

            conn.execute(
                f"""
                UPDATE analysis_jobs
                SET status = '{SUCCEEDED}',
                    progress = 100,
                    current_step = 'done',
                    result_relpath = ?,
                    archive_id = ?,
                    error_message = NULL,
                    completed_at = ?,
                    heartbeat_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (str(target), archive_id, _now(), _now(), _now(), job_id),
            )
            add_event(conn, job_id, "finished", f"Archive stored as {target.name}.")
        except Exception as exc:  # noqa: BLE001 - finalisation must not crash
            traceback.print_exc()
            _fail(conn, job_id, f"Could not store the result archive: {exc}", output_dir)
            result = AnalysisResult(status="failed", error=str(exc))
        else:
            _remove_tree(output_dir)
            return result
    else:
        _fail(
            conn,
            job_id,
            result.error or "Analysis failed without a message.",
            output_dir,
        )
        return result

    _remove_tree(output_dir)
    return result


def json_loads(text: str) -> Any:
    """Small indirection so tests can exercise the failure branch."""
    import json

    return json.loads(text)


def _fail(
    conn: sqlite3.Connection, job_id: int, message: str, output_dir: Path
) -> None:
    """Mark a job failed and keep the log tail in its audit trail."""
    log_tail = ""
    try:
        logs = sorted(Path(output_dir).glob("*.log"))
        if logs:
            log_tail = logs[0].read_text(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover - diagnostics only
        log_tail = ""

    conn.execute(
        f"""
        UPDATE analysis_jobs
        SET status = '{FAILED}',
            current_step = 'failed',
            error_message = ?,
            completed_at = ?,
            heartbeat_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (message, _now(), _now(), _now(), job_id),
    )
    add_event(conn, job_id, "failed", message)
    if log_tail:
        add_event(conn, job_id, "log", log_tail)


def _remove_tree(path: Path) -> None:
    """Delete a scratch directory, ignoring anything already gone."""
    import shutil

    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:  # pragma: no cover - cleanup must not fail a job
        pass


# ---------------------------------------------------------------------------
# Batch completion and the single notification email
# ---------------------------------------------------------------------------


def _batch_body(batch: sqlite3.Row, jobs: list[sqlite3.Row], elapsed: str) -> str:
    """Plain-text summary: counts, elapsed time and one line per failure."""
    succeeded = sum(1 for job in jobs if job["status"] == SUCCEEDED)
    failed = [job for job in jobs if job["status"] == FAILED]
    cancelled = sum(1 for job in jobs if job["status"] == CANCELLED)
    lines = [
        f"Batch {batch['id']}"
        + (f" ({batch['label']})" if batch["label"] else "")
        + " finished.",
        "",
        f"Images: {len(jobs)}",
        f"Succeeded: {succeeded}",
        f"Failed: {len(failed)}",
    ]
    if cancelled:
        lines.append(f"Cancelled: {cancelled}")
    lines.append(f"Elapsed: {elapsed}")
    if failed:
        lines.append("")
        lines.append("Failures:")
        for job in failed:
            lines.append(
                f"- {job['original_filename']}: "
                f"{job['error_message'] or 'no message'}"
            )
    app_url = os.getenv("RPP_APP_URL", "").strip()
    if app_url:
        lines.extend(["", f"Details: {app_url.rstrip('/')}/batch"])
    lines.extend(
        [
            "",
            "You can close this page: the results are stored in your RAPAS "
            "archive.",
        ]
    )
    return "\n".join(lines)


# How many closed-but-unannounced batches one poll will email before leaving the
# rest for the next poll: a mail backlog must not delay claiming jobs.
NOTIFY_SWEEP_LIMIT = 10


def pending_batch_notifications(
    conn: sqlite3.Connection, limit: int = NOTIFY_SWEEP_LIMIT
) -> list[int]:
    """Batches with no active job whose summary was never attempted.

    This is the single trigger for the closing email. It covers every way a
    batch can end — a processed job, a job failed by the stale sweep, a batch
    cancelled from the page — and also heals a crash between a batch completing
    and its notification. ``notified_at`` is what makes it safe to run on every
    poll: a batch is attempted once and then leaves this query.
    """
    rows = conn.execute(
        f"""
        SELECT b.id AS id
        FROM analysis_batches b
        WHERE b.notified_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM analysis_jobs j
              WHERE j.batch_id = b.id AND j.status IN ('{QUEUED}', '{RUNNING}')
          )
        ORDER BY b.id
        LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()
    return [int(row["id"]) for row in rows]


def notify_pending_batches(conn: sqlite3.Connection) -> int:
    """Close and announce every finished batch that was never announced."""
    return notify_finished_batches(conn, pending_batch_notifications(conn))


def notify_finished_batches(
    conn: sqlite3.Connection, batch_ids: Iterable[int]
) -> int:
    """Send the summary for batches that may have just become complete.

    Every terminal-state transition must be followed by this sweep, not only the
    ones that happen inside a claimed job. Duplicates are folded, and
    :func:`maybe_notify_batch` is idempotent (``notified_at``), so listing a
    batch that is still running costs one query and no mail.
    """
    attempted = 0
    for batch_id in dict.fromkeys(batch_ids):
        if maybe_notify_batch(conn, batch_id):
            attempted += 1
    return attempted


def maybe_notify_batch(conn: sqlite3.Connection, batch_id: Optional[int]) -> bool:
    """Send the batch email once all its jobs are terminal.

    Returns True when a message was attempted (sent or failed). ``notified_at``
    is set either way: a broken SMTP server must not be retried forever by a
    requeued job. The terminal job states are already committed when this runs.
    """
    if batch_id is None:
        return False

    batch = conn.execute(
        """
        SELECT b.*, u.email AS email, u.username AS username
        FROM analysis_batches b JOIN users u ON u.id = b.user_id
        WHERE b.id = ?
        """,
        (batch_id,),
    ).fetchone()
    if batch is None or batch["notified_at"] is not None:
        return False

    jobs = conn.execute(
        """
        SELECT j.id AS id, j.status, j.error_message, f.original_filename,
               j.started_at, j.completed_at
        FROM analysis_jobs j JOIN fits_files f ON f.id = j.fits_file_id
        WHERE j.batch_id = ? ORDER BY j.id
        """,
        (batch_id,),
    ).fetchall()
    if not jobs or any(job["status"] in (QUEUED, RUNNING) for job in jobs):
        return False

    # Batch-level completion is committed before the email is attempted.
    if batch["finished_at"] is None:
        conn.execute(
            "UPDATE analysis_batches SET finished_at = ? WHERE id = ?",
            (_now(), batch_id),
        )

    started = [job["started_at"] for job in jobs if job["started_at"]]
    elapsed = "unknown"
    if started:
        try:
            first = datetime.fromisoformat(str(min(started)))
            if first.tzinfo is None:
                first = first.replace(tzinfo=timezone.utc)
            elapsed = str(datetime.now(timezone.utc) - first).split(".")[0]
        except ValueError:
            pass

    attempted = False
    if batch["notify_email"] and batch["email"]:
        outcome = (
            f"{sum(1 for job in jobs if job['status'] == SUCCEEDED)} succeeded, "
            f"{sum(1 for job in jobs if job['status'] == FAILED)} failed"
        )
        cancelled_total = sum(1 for job in jobs if job["status"] == CANCELLED)
        if cancelled_total:
            outcome += f", {cancelled_total} cancelled"
        subject = f"RAPAS batch {batch_id} finished: {outcome}"
        attempted = True
        sent = try_send_email(
            batch["email"], subject, _batch_body(batch, jobs, elapsed)
        )
        if sent:
            add_event(
                conn,
                int(jobs[0]["id"]),
                "notified",
                f"Batch summary sent to {batch['email']}.",
            )
        else:
            add_event(
                conn,
                int(jobs[0]["id"]),
                "notify_failed",
                "The batch summary email could not be sent; the results are "
                "still available in your archive.",
            )

    conn.execute(
        "UPDATE analysis_batches SET notified_at = ? WHERE id = ?",
        (_now(), batch_id),
    )
    return attempted


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------


def run_once(
    conn: sqlite3.Connection,
    config: WorkerConfig,
    *,
    runner: Callable[..., AnalysisResult] = run_analysis,
) -> Optional[int]:
    """Reserve and process at most one job; return its id or None."""
    global _disk_warning_at

    requeue_stale(conn, config.stale_after, config.max_attempts)
    # A batch can be complete without any job being claimed here: the sweep just
    # failed its last job, or the user cancelled the queued remainder. Close and
    # announce those before touching the disk or the queue.
    notify_pending_batches(conn)

    # Recovery above is pure bookkeeping; claiming is not. Check before the
    # claim so a full disk leaves jobs QUEUED rather than failing them.
    enough, free = check_disk_space(config)
    if not enough:
        now = time.monotonic()
        if now - _disk_warning_at >= DISK_WARNING_INTERVAL:
            _disk_warning_at = now
            required = max(config.min_free_disk_bytes, 0) / 1024**3
            print(
                f"[WARN] Only {free / 1024**3:.2f} GiB free on "
                f"{config.results_root} (minimum {required:.2f} GiB); "
                "not claiming jobs."
            )
        return None

    job = reserve_job(conn, config.worker_id)
    if job is None:
        return None

    try:
        process_job(conn, config, job, runner=runner)
    finally:
        # Even a crash inside process_job must release the batch email check.
        maybe_notify_batch(conn, job["batch_id"])
    return int(job["id"])


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="RAPAS batch analysis worker")
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite database path")
    parser.add_argument("--once", action="store_true", help="process one job and exit")
    parser.add_argument(
        "--poll-seconds", type=float, default=POLL_SECONDS, help="idle poll interval"
    )
    parser.add_argument(
        "--job-timeout",
        type=float,
        default=JOB_TIMEOUT_SECONDS,
        help="wall-clock budget per job in seconds (0 disables)",
    )
    parser.add_argument("--worker-id", default=None, help="identifier in job rows")
    parser.add_argument(
        "--max-attempts", type=int, default=MAX_ATTEMPTS, help="retries per job"
    )
    args = parser.parse_args(argv)

    config = WorkerConfig(
        db_path=Path(args.db),
        worker_id=args.worker_id or f"worker-{os.getpid()}",
        job_timeout=args.job_timeout,
        stale_after=max(args.poll_seconds, 1.0) * STALE_HEARTBEAT_FACTOR,
        max_attempts=args.max_attempts,
    )

    if not Path(config.db_path).exists():
        print(f"[FAIL] Database not found: {config.db_path}")
        return 1

    if config.job_timeout > 0 and not hasattr(signal, "SIGALRM"):
        print(
            "[WARN] Per-job timeout is unavailable on this platform; a hung job "
            "is only recovered through the heartbeat requeue."
        )

    if (
        hasattr(signal, "SIGTERM")
        and threading.current_thread() is threading.main_thread()
    ):
        signal.signal(signal.SIGTERM, request_stop)

    conn = connect(config.db_path)
    print(f"[OK] Worker {config.worker_id} started on {config.db_path}")

    try:
        while not stop_requested():
            processed = run_once(conn, config)
            if processed is not None:
                print(f"[OK] Processed job {processed}")
                if args.once:
                    return 0
                continue
            if args.once:
                print("[OK] No job claimed")
                return 0
            # Idle: still sweep running jobs whose worker died, and announce
            # batches that became complete through a cancel or the sweep.
            requeue_stale(conn, config.stale_after, config.max_attempts)
            notify_pending_batches(conn)
            time.sleep(max(args.poll_seconds, 0.5))
        print("[OK] Worker stopped")
        return 0
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        print("[OK] Worker stopped")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
