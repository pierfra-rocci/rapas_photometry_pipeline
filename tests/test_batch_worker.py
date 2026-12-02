"""Tests for ``scripts/run_worker.py``.

The worker is the only place that turns a queued row into compute, an archive
row and an email. These tests exercise it against a real SQLite schema with a
stub analysis function, so they cover reservation, retry bookkeeping,
finalisation, cleanup and the once-per-batch notification without running the
science pipeline.
"""

from __future__ import annotations

import threading
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.models import (
    AnalysisBatch,
    AnalysisJob,
    Base,
    FitsFile,
    FitsFileStatus,
    JobEvent,
    JobStatus,
    User,
    ZipArchive,
)
from scripts import run_worker


@pytest.fixture
def worker_env(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """A database, a FITS root with one stored image, and a worker config."""
    db_path = tmp_path / "queue.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    fits_root = tmp_path / "fits"
    fits_root.mkdir()
    results_root = tmp_path / "results"
    results_root.mkdir()

    image = fits_root / "user_1" / "2026" / "11" / "science.fits"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"SIMPLE  =                    T")

    with session_factory() as db:
        user = User(username="alice", password="x", email="alice@example.com")
        db.add(user)
        db.commit()
        fits = FitsFile(
            user_id=user.id,
            original_filename="science.fits",
            stored_relpath="user_1/2026/11/science.fits",
            sha256="a" * 64,
            size_bytes=image.stat().st_size,
            status=FitsFileStatus.STORED,
        )
        db.add(fits)
        db.commit()
        user_id, fits_id = user.id, fits.id

    config = run_worker.WorkerConfig(
        db_path=db_path,
        fits_root=fits_root,
        results_root=results_root,
        worker_id="test-worker",
        job_timeout=0,
        stale_after=60,
        max_attempts=3,
    )
    connection = run_worker.connect(db_path)
    yield {
        "conn": connection,
        "config": config,
        "session_factory": session_factory,
        "user_id": user_id,
        "fits_id": fits_id,
        "fits_root": fits_root,
        "results_root": results_root,
        "db_path": db_path,
    }

    connection.close()
    engine.dispose()


def _queue(session_factory, user_id: int, fits_id: int, batch_id: int | None = None) -> int:
    with session_factory() as db:
        job = AnalysisJob(user_id=user_id, fits_file_id=fits_id, batch_id=batch_id)
        db.add(job)
        db.commit()
        return job.id


# ---------------------------------------------------------------------------
# Reservation and recovery
# ---------------------------------------------------------------------------


def test_reserve_claims_the_oldest_job_and_stamps_it(worker_env) -> None:
    conn = worker_env["conn"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])

    job = run_worker.reserve_job(conn, "worker-A")

    assert job["id"] == job_id
    assert job["status"] == run_worker.RUNNING
    assert job["worker_id"] == "worker-A"
    assert job["attempt_count"] == 1
    assert job["fits_relpath"] == "user_1/2026/11/science.fits"
    assert job["original_filename"] == "science.fits"
    events = conn.execute(
        "SELECT event_type FROM job_events WHERE job_id = ?", (job_id,)
    ).fetchall()
    assert "started" in [row["event_type"] for row in events]


def test_reserve_returns_none_on_an_empty_queue(worker_env) -> None:
    assert run_worker.reserve_job(worker_env["conn"], "worker-A") is None


def test_reservation_prefers_the_user_with_fewer_processed_jobs(worker_env) -> None:
    """A 30-image batch must not starve somebody else's single image."""
    session_factory = worker_env["session_factory"]
    user_id = worker_env["user_id"]
    fits_id = worker_env["fits_id"]

    with session_factory() as db:
        bob = User(username="bob", password="x", email="bob@example.com")
        db.add(bob)
        db.commit()
        bob_fits = FitsFile(
            user_id=bob.id,
            original_filename="bob.fits",
            stored_relpath="user_2/2026/11/bob.fits",
            sha256="b" * 64,
            size_bytes=1,
            status=FitsFileStatus.STORED,
        )
        db.add(bob_fits)
        db.commit()
        bob_id, bob_fits_id = bob.id, bob_fits.id

        # Alice already had one job processed, then queued two more (oldest ids).
        done = AnalysisJob(
            user_id=user_id, fits_file_id=fits_id, status=JobStatus.SUCCEEDED
        )
        db.add(done)
        db.commit()
        alice_first = _queue(session_factory, user_id, fits_id)
        _queue(session_factory, user_id, fits_id)
        bob_job = _queue(session_factory, bob_id, bob_fits_id)

    assert alice_first < bob_job
    job = run_worker.reserve_job(worker_env["conn"], "worker-A")
    assert job["id"] == bob_job


def test_requeue_stale_returns_silent_jobs_to_the_queue(worker_env) -> None:
    conn = worker_env["conn"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    old = (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE analysis_jobs SET status = ?, heartbeat_at = ?, "
        "attempt_count = 1 WHERE id = ?",
        (run_worker.RUNNING, old, job_id),
    )

    assert run_worker.requeue_stale(conn, stale_after=60) == 1

    row = conn.execute(
        "SELECT status, worker_id, current_step FROM analysis_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    assert row["status"] == run_worker.QUEUED
    assert row["worker_id"] is None
    assert row["current_step"] == "requeued"


def test_requeue_stale_fails_a_job_that_exhausted_its_retries(worker_env) -> None:
    conn = worker_env["conn"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    old = (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE analysis_jobs SET status = ?, heartbeat_at = ?, "
        "attempt_count = 3 WHERE id = ?",
        (run_worker.RUNNING, old, job_id),
    )

    sweep = run_worker.requeue_stale(conn, stale_after=60, max_attempts=3)

    row = conn.execute(
        "SELECT status, error_message FROM analysis_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert row["status"] == run_worker.FAILED
    assert "retry limit" in row["error_message"]


def test_a_cancelled_batch_is_closed_and_emailed(worker_env, monkeypatch) -> None:
    """A cancel leaves the batch complete; the worker owes it a summary."""
    conn = worker_env["conn"]
    with worker_env["session_factory"]() as db:
        batch = AnalysisBatch(
            user_id=worker_env["user_id"], job_count=2, notify_email=True
        )
        db.add(batch)
        db.commit()
        db.add_all(
            [
                AnalysisJob(
                    user_id=worker_env["user_id"],
                    fits_file_id=worker_env["fits_id"],
                    batch_id=batch.id,
                    status=JobStatus.SUCCEEDED,
                    progress=100,
                ),
                AnalysisJob(
                    user_id=worker_env["user_id"],
                    fits_file_id=worker_env["fits_id"],
                    batch_id=batch.id,
                    status=JobStatus.CANCELLED,
                    current_step="cancelled",
                ),
            ]
        )
        db.commit()
        batch_id = batch.id
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        run_worker,
        "try_send_email",
        lambda to_email, subject, body: sent.append((to_email, subject, body))
        or True,
    )

    # No job is queued: only the closing sweep can announce this batch.
    assert run_worker.run_once(conn, worker_env["config"]) is None

    assert len(sent) == 1
    to_email, subject, body = sent[0]
    assert to_email == "alice@example.com"
    assert "1 succeeded" in subject
    assert "1 cancelled" in subject
    assert "Cancelled: 1" in body
    assert "Failures:" not in body
    row = conn.execute(
        "SELECT finished_at, notified_at FROM analysis_batches WHERE id = ?",
        (batch_id,),
    ).fetchone()
    assert row["finished_at"] is not None
    assert row["notified_at"] is not None


def test_a_batch_completed_by_the_stale_sweep_is_emailed(
    worker_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep alone can finish a batch, so it must send the summary too.

    Regression: a job whose worker died and that exhausted its retries is failed
    by ``requeue_stale`` from the idle loop, where no job is claimed and the
    ``finally`` notify of ``run_once`` never runs. The batch used to sit closed
    but unannounced until some unrelated job was processed.
    """
    conn = worker_env["conn"]
    with worker_env["session_factory"]() as db:
        batch = AnalysisBatch(
            user_id=worker_env["user_id"], job_count=1, notify_email=True
        )
        db.add(batch)
        db.commit()
        job = AnalysisJob(
            user_id=worker_env["user_id"],
            fits_file_id=worker_env["fits_id"],
            batch_id=batch.id,
            status=JobStatus.RUNNING,
            attempt_count=3,
        )
        db.add(job)
        db.commit()
        batch_id, job_id = batch.id, job.id
    old = (datetime.utcnow() - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE analysis_jobs SET heartbeat_at = ? WHERE id = ?", (old, job_id)
    )
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        run_worker,
        "try_send_email",
        lambda to_email, subject, body: sent.append(
            (to_email, subject, body)
        )
        or True,
    )

    # Nothing is queued: the sweep fails the job and there is no claim.
    assert run_worker.run_once(conn, worker_env["config"]) is None

    assert len(sent) == 1
    assert sent[0][0] == "alice@example.com"
    row = conn.execute(
        "SELECT finished_at, notified_at FROM analysis_batches WHERE id = ?",
        (batch_id,),
    ).fetchone()
    assert row["finished_at"] is not None
    assert row["notified_at"] is not None
    event_types = [
        event["event_type"]
        for event in conn.execute(
            "SELECT event_type FROM job_events WHERE job_id = ?", (job_id,)
        )
    ]
    assert "failed" in event_types
    assert "notified" in event_types

    # A later sweep of the same batch must not send a second message.
    assert run_worker.notify_finished_batches(conn, [batch_id, batch_id]) == 0
    assert len(sent) == 1


def test_fresh_running_jobs_are_left_alone(worker_env) -> None:
    conn = worker_env["conn"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    conn.execute(
        "UPDATE analysis_jobs SET status = 'running', heartbeat_at = ? WHERE id = ?",
        (run_worker._now(), job_id),
    )

    assert run_worker.requeue_stale(conn, stale_after=60) == 0


# ---------------------------------------------------------------------------
# Running a job
# ---------------------------------------------------------------------------


def _successful_runner(calls: list[dict[str, Any]]):
    def runner(
        fits_path: Path,
        parameters: Any,
        output_dir: Path,
        **kwargs: Any,
    ) -> Any:
        calls.append(
            {
                "fits_path": Path(fits_path),
                "parameters": parameters,
                "output_dir": Path(output_dir),
                "kwargs": kwargs,
            }
        )
        kwargs["reporter"]("loading", 5)
        kwargs["reporter"]("photometry", 40)
        zip_path = Path(output_dir) / "science_20260101_120000.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("science_catalog.csv", "id,ra\n1,2\n")
        from src.analysis_service import AnalysisResult

        return AnalysisResult(
            status="succeeded",
            zip_path=zip_path,
            wcs_fits_relpath="private_v2/user_1/2026/11/science_wcs.fits",
            summary={"has_wcs": True, "n_sources": 1},
        )

    return runner


def test_process_job_moves_the_archive_and_records_it(worker_env) -> None:
    conn = worker_env["conn"]
    config = worker_env["config"]
    _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    job = run_worker.reserve_job(conn, config.worker_id)
    calls: list[dict[str, Any]] = []

    result = run_worker.process_job(
        conn, config, job, runner=_successful_runner(calls)
    )

    assert result.status == "succeeded"
    assert calls and calls[0]["fits_path"].name == "science.fits"
    assert calls[0]["kwargs"]["user_id"] == worker_env["user_id"]

    row = conn.execute(
        "SELECT status, progress, archive_id, result_relpath, error_message "
        "FROM analysis_jobs WHERE id = ?",
        (job["id"],),
    ).fetchone()
    assert row["status"] == run_worker.SUCCEEDED
    assert row["progress"] == 100
    assert row["archive_id"] is not None
    assert row["error_message"] is None
    stored = Path(row["result_relpath"])
    assert stored.is_file() and "private_v2" in stored.parts

    archive = conn.execute(
        "SELECT * FROM zip_archives WHERE id = ?", (row["archive_id"],)
    ).fetchone()
    assert archive["archive_filename"] == stored.name
    assert archive["stored_relpath"] == str(stored)

    wcs = conn.execute(
        "SELECT stored_filename FROM wcs_fits_files WHERE user_id = ?",
        (worker_env["user_id"],),
    ).fetchone()
    assert wcs["stored_filename"] == "private_v2/user_1/2026/11/science_wcs.fits"
    link = conn.execute(
        "SELECT COUNT(*) AS n FROM wcs_fits_zip_assoc WHERE zip_archive_id = ?",
        (row["archive_id"],),
    ).fetchone()
    assert link["n"] == 1

    # The scratch directory is gone once the job is terminal.
    assert not (Path(config.results_root) / "private_v2" / f"user_{worker_env['user_id']}" / f"batch_manual").joinpath(
        f"job_{job['id']}"
    ).exists()

    step_events = conn.execute(
        "SELECT event_type FROM job_events WHERE job_id = ?", (job["id"],)
    ).fetchall()
    assert "step:photometry" in [event["event_type"] for event in step_events]
    assert "finished" in [event["event_type"] for event in step_events]


def test_process_job_marks_failures_and_keeps_the_log_tail(worker_env) -> None:
    conn = worker_env["conn"]
    config = worker_env["config"]
    _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    job = run_worker.reserve_job(conn, config.worker_id)

    def failing_runner(fits_path, parameters, output_dir, **kwargs):
        (Path(output_dir) / "science.log").write_text(
            "stage one\nstage two: bad fit\n", encoding="utf-8"
        )
        from src.analysis_service import AnalysisResult

        return AnalysisResult(status="failed", error="No sources were detected.")

    result = run_worker.process_job(conn, config, job, runner=failing_runner)

    assert result.status == "failed"
    row = conn.execute(
        "SELECT status, error_message, completed_at FROM analysis_jobs WHERE id = ?",
        (job["id"],),
    ).fetchone()
    assert row["status"] == run_worker.FAILED
    assert row["error_message"] == "No sources were detected."
    assert row["completed_at"] is not None

    events = conn.execute(
        "SELECT event_type, message FROM job_events WHERE job_id = ?", (job["id"],)
    ).fetchall()
    kinds = {event["event_type"]: event["message"] for event in events}
    assert kinds["failed"] == "No sources were detected."
    assert "stage two: bad fit" in kinds["log"]


def test_a_runner_that_raises_fails_the_job_instead_of_the_loop(worker_env) -> None:
    conn = worker_env["conn"]
    config = worker_env["config"]
    _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    job = run_worker.reserve_job(conn, config.worker_id)

    def exploding_runner(*args, **kwargs):
        raise RuntimeError("plate solver crashed")

    run_worker.process_job(conn, config, job, runner=exploding_runner)

    row = conn.execute(
        "SELECT status, error_message FROM analysis_jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    assert row["status"] == run_worker.FAILED
    assert "plate solver crashed" in row["error_message"]


def test_invalid_stored_parameters_fail_before_any_compute(worker_env) -> None:
    conn = worker_env["conn"]
    config = worker_env["config"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    conn.execute(
        "UPDATE analysis_jobs SET parameters_json = ? WHERE id = ?",
        ('{"seeing": "not a number"}', job_id),
    )
    job = run_worker.reserve_job(conn, config.worker_id)
    assert job["id"] == job_id

    called = []

    def runner(*args, **kwargs):  # pragma: no cover - must not be reached
        called.append(True)

    run_worker.process_job(conn, config, job, runner=runner)

    row = conn.execute(
        "SELECT status, error_message FROM analysis_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert row["status"] == run_worker.FAILED
    assert "Stored parameters are invalid" in row["error_message"]
    assert called == []


def test_archive_name_collision_gets_a_job_suffix(worker_env, tmp_path: Path) -> None:
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    source = tmp_path / "scratch" / "science_20260101.zip"
    source.parent.mkdir()
    source.write_bytes(b"new")
    (archive_dir / source.name).write_bytes(b"old")

    target = run_worker._move_archive(source, archive_dir, job_id=7)

    assert target.name == "science_20260101_job7.zip"
    assert target.read_bytes() == b"new"


# ---------------------------------------------------------------------------
# Notification
# ---------------------------------------------------------------------------


def _finished_batch(session_factory, user_id: int, fits_id: int, **batch_kwargs):
    with session_factory() as db:
        batch = AnalysisBatch(user_id=user_id, job_count=1, **batch_kwargs)
        db.add(batch)
        db.commit()
        job = AnalysisJob(
            user_id=user_id,
            fits_file_id=fits_id,
            batch_id=batch.id,
            status=JobStatus.SUCCEEDED,
            progress=100,
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
        )
        db.add(job)
        db.commit()
        return batch.id, job.id


def test_batch_email_is_sent_once(worker_env, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = worker_env["conn"]
    batch_id, job_id = _finished_batch(
        worker_env["session_factory"],
        worker_env["user_id"],
        worker_env["fits_id"],
        notify_email=True,
        label="night 1",
    )
    sent: list[tuple[str, str, str]] = []

    def fake_send(to_email, subject, body):
        sent.append((to_email, subject, body))
        return True

    monkeypatch.setattr(run_worker, "try_send_email", fake_send)

    assert run_worker.maybe_notify_batch(conn, batch_id) is True
    assert len(sent) == 1
    to_email, subject, body = sent[0]
    assert to_email == "alice@example.com"
    assert "Batch 1" in subject or f"batch {batch_id}" in subject
    assert "night 1" in body
    assert "Succeeded: 1" in body

    batch = conn.execute(
        "SELECT finished_at, notified_at FROM analysis_batches WHERE id = ?",
        (batch_id,),
    ).fetchone()
    assert batch["finished_at"] is not None
    assert batch["notified_at"] is not None

    # A second sweep (e.g. after a requeue) must not send again.
    assert run_worker.maybe_notify_batch(conn, batch_id) is False
    assert len(sent) == 1

    event_types = [
        row["event_type"]
        for row in conn.execute(
            "SELECT event_type FROM job_events WHERE job_id = ?", (job_id,)
        )
    ]
    assert "notified" in event_types


def test_notification_waits_until_every_job_is_terminal(worker_env) -> None:
    conn = worker_env["conn"]
    session_factory = worker_env["session_factory"]
    with session_factory() as db:
        batch = AnalysisBatch(user_id=worker_env["user_id"], job_count=2, notify_email=True)
        db.add(batch)
        db.commit()
        db.add_all(
            [
                AnalysisJob(
                    user_id=worker_env["user_id"],
                    fits_file_id=worker_env["fits_id"],
                    batch_id=batch.id,
                    status=JobStatus.SUCCEEDED,
                ),
                AnalysisJob(
                    user_id=worker_env["user_id"],
                    fits_file_id=worker_env["fits_id"],
                    batch_id=batch.id,
                    status=JobStatus.QUEUED,
                ),
            ]
        )
        db.commit()
        batch_id = batch.id

    assert run_worker.maybe_notify_batch(conn, batch_id) is False
    batch = conn.execute(
        "SELECT notified_at, finished_at FROM analysis_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    assert batch["notified_at"] is None
    assert batch["finished_at"] is None


def test_opted_out_batch_is_closed_without_email(
    worker_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = worker_env["conn"]
    batch_id, _ = _finished_batch(
        worker_env["session_factory"],
        worker_env["user_id"],
        worker_env["fits_id"],
        notify_email=False,
    )
    sent: list[Any] = []
    monkeypatch.setattr(
        run_worker, "try_send_email", lambda *a, **k: sent.append(a) or True
    )

    assert run_worker.maybe_notify_batch(conn, batch_id) is False
    assert sent == []
    row = conn.execute(
        "SELECT notified_at FROM analysis_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    assert row["notified_at"] is not None


def test_a_broken_smtp_server_does_not_raise(worker_env, monkeypatch) -> None:
    conn = worker_env["conn"]
    batch_id, job_id = _finished_batch(
        worker_env["session_factory"],
        worker_env["user_id"],
        worker_env["fits_id"],
        notify_email=True,
    )
    monkeypatch.setattr(run_worker, "try_send_email", lambda *a, **k: False)

    assert run_worker.maybe_notify_batch(conn, batch_id) is True

    kinds = [
        row["event_type"]
        for row in conn.execute(
            "SELECT event_type FROM job_events WHERE job_id = ?", (job_id,)
        )
    ]
    assert "notify_failed" in kinds


# ---------------------------------------------------------------------------
# Paths and the loop
# ---------------------------------------------------------------------------


def test_fits_path_outside_the_root_is_refused(worker_env) -> None:
    with pytest.raises(ValueError):
        run_worker._resolve_fits_path("../../etc/passwd", worker_env["fits_root"])


def test_run_once_returns_none_when_nothing_is_queued(worker_env) -> None:
    assert run_worker.run_once(worker_env["conn"], worker_env["config"]) is None


def test_free_disk_bytes_falls_back_to_the_nearest_existing_ancestor(
    worker_env,
) -> None:
    missing = worker_env["results_root"] / "not" / "created" / "yet"
    assert run_worker.free_disk_bytes(missing) > 0


def test_run_once_leaves_the_queue_alone_when_disk_space_is_low(worker_env) -> None:
    """A full results volume must not claim (and fail) a job."""
    conn = worker_env["conn"]
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    cramped = replace(worker_env["config"], min_free_disk_bytes=1 << 62)

    processed = run_worker.run_once(conn, cramped, runner=_successful_runner([]))

    assert processed is None
    row = conn.execute(
        "SELECT status, worker_id, attempt_count FROM analysis_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    assert row["status"] == run_worker.QUEUED
    assert row["worker_id"] is None
    assert row["attempt_count"] == 0


def test_run_once_claims_when_the_disk_floor_is_disabled(worker_env) -> None:
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])
    config = replace(worker_env["config"], min_free_disk_bytes=0)

    assert run_worker.run_once(
        worker_env["conn"], config, runner=_successful_runner([])
    ) == job_id


def test_run_once_processes_one_job(worker_env) -> None:
    job_id = _queue(worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"])

    processed = run_worker.run_once(
        worker_env["conn"],
        worker_env["config"],
        runner=_successful_runner([]),
    )

    assert processed == job_id
    row = worker_env["conn"].execute(
        "SELECT status FROM analysis_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert row["status"] == run_worker.SUCCEEDED


def test_stop_request_ends_the_loop_without_claiming(
    worker_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`systemctl stop` (SIGTERM) leaves the queue untouched.

    The handler only sets a flag, so a stop between polls exits at the top of
    the loop instead of interrupting a claim or a job mid-write.
    """
    monkeypatch.setattr(run_worker, "_stop_requested", threading.Event())
    job_id = _queue(
        worker_env["session_factory"], worker_env["user_id"], worker_env["fits_id"]
    )

    run_worker.request_stop()
    exit_code = run_worker.main(["--db", str(worker_env["db_path"])])

    assert exit_code == 0
    row = worker_env["conn"].execute(
        "SELECT status FROM analysis_jobs WHERE id = ?", (job_id,)
    ).fetchone()
    assert row["status"] == run_worker.QUEUED
