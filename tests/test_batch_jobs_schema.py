"""Tests for the batch queue schema and its migration.

Two things must stay true:

1. the ORM model allows what the queue needs — one job per submission even for
   the same image, a batch grouping, progress/heartbeat bookkeeping — and
2. ``scripts/migrate_batch_jobs.py`` turns the pre-batch tables in a production
   database into exactly that schema, refusing to destroy queued work.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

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
from scripts import migrate_batch_jobs

OLD_SCHEMA = """
CREATE TABLE users (
    id INTEGER NOT NULL PRIMARY KEY,
    username VARCHAR(80) UNIQUE NOT NULL,
    password VARCHAR(255) NOT NULL,
    email VARCHAR(120) UNIQUE NOT NULL
);
CREATE TABLE fits_files (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    stored_relpath VARCHAR(1024) NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    size_bytes INTEGER NOT NULL,
    status VARCHAR(7) NOT NULL DEFAULT 'pending',
    upload_started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    upload_completed_at DATETIME,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users (id)
);
CREATE TABLE zip_archives (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    archive_filename VARCHAR(255) NOT NULL,
    stored_relpath VARCHAR(1024) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users (id)
);
CREATE TABLE analysis_jobs (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    fits_file_id INTEGER NOT NULL,
    parameters_json TEXT,
    status VARCHAR(9) NOT NULL DEFAULT 'queued',
    result_relpath VARCHAR(1024),
    error_message TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at DATETIME,
    CONSTRAINT uq_job_file_created UNIQUE (fits_file_id, created_at)
);
CREATE TABLE job_events (
    id INTEGER NOT NULL PRIMARY KEY,
    job_id INTEGER NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    message TEXT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (job_id) REFERENCES analysis_jobs (id)
);
INSERT INTO users (username, password, email)
    VALUES ('alice', 'hashed', 'alice@example.com');
INSERT INTO fits_files (
    user_id, original_filename, stored_relpath, sha256, size_bytes, status
) VALUES (1, 'science.fits', 'user_1/2026/11/science.fits', 'abc', 10, 'stored');
"""


@pytest.fixture
def legacy_db(tmp_path: Path) -> Path:
    """A database with the pre-batch queue tables and no queued work."""
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(OLD_SCHEMA)
    connection.commit()
    connection.close()
    return path


# ---------------------------------------------------------------------------
# ORM model
# ---------------------------------------------------------------------------


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    db = factory()
    yield db
    db.close()
    engine.dispose()


def _user_and_file(db) -> tuple[User, FitsFile]:
    user = User(username="alice", password="x", email="alice@example.com")
    db.add(user)
    db.commit()
    fits = FitsFile(
        user_id=user.id,
        original_filename="science.fits",
        stored_relpath="user_1/2026/11/science.fits",
        sha256="a" * 64,
        size_bytes=10,
        status=FitsFileStatus.STORED,
    )
    db.add(fits)
    db.commit()
    return user, fits


def test_batch_defaults(session) -> None:
    user, _ = _user_and_file(session)

    batch = AnalysisBatch(user_id=user.id, label="night 1")
    session.add(batch)
    session.commit()

    assert batch.id is not None
    assert batch.notify_email is False
    assert batch.job_count == 0
    assert batch.created_at is not None
    assert batch.finished_at is None
    assert batch.notified_at is None


def test_job_defaults_and_batch_link(session) -> None:
    user, fits = _user_and_file(session)
    batch = AnalysisBatch(user_id=user.id, notify_email=True, job_count=1)
    session.add(batch)
    session.commit()

    job = AnalysisJob(user_id=user.id, fits_file_id=fits.id, batch_id=batch.id)
    session.add(job)
    session.commit()
    session.refresh(job)

    assert job.status is JobStatus.QUEUED
    assert job.progress == 0
    assert job.attempt_count == 0
    assert job.current_step is None
    assert job.worker_id is None
    assert job.heartbeat_at is None
    assert job.archive_id is None
    assert job.notified_at is None
    assert job.batch.id == batch.id
    assert batch.jobs == [job]


def test_same_image_can_be_queued_twice(session) -> None:
    """The old ``(fits_file_id, created_at)`` constraint forbade a re-run."""
    user, fits = _user_and_file(session)

    first = AnalysisJob(user_id=user.id, fits_file_id=fits.id)
    second = AnalysisJob(user_id=user.id, fits_file_id=fits.id)
    session.add_all([first, second])
    session.commit()

    assert first.id != second.id


def test_worker_bookkeeping_fields_round_trip(session) -> None:
    user, fits = _user_and_file(session)
    archive = ZipArchive(
        user_id=user.id,
        archive_filename="science.zip",
        stored_relpath="rpp_results/user_1/science.zip",
    )
    session.add(archive)
    session.commit()

    now = datetime.now(timezone.utc)
    job = AnalysisJob(
        user_id=user.id,
        fits_file_id=fits.id,
        status=JobStatus.RUNNING,
        progress=42,
        current_step="cross-match",
        worker_id="worker-1",
        attempt_count=2,
        started_at=now,
        heartbeat_at=now,
        archive_id=archive.id,
        notified_at=now,
        error_message="nothing yet",
    )
    session.add(job)
    session.commit()
    session.refresh(job)

    assert job.progress == 42
    assert job.current_step == "cross-match"
    assert job.worker_id == "worker-1"
    assert job.attempt_count == 2
    assert job.archive_id == archive.id
    assert job.started_at is not None


def test_job_events_still_attach_to_a_job(session) -> None:
    user, fits = _user_and_file(session)
    job = AnalysisJob(user_id=user.id, fits_file_id=fits.id)
    session.add(job)
    session.commit()

    session.add(
        JobEvent(job_id=job.id, event_type="queued", message="waiting for a worker")
    )
    session.commit()
    session.refresh(job)

    assert [event.event_type for event in job.events] == ["queued"]


# ---------------------------------------------------------------------------
# Migration script
# ---------------------------------------------------------------------------


def test_migration_adds_batch_columns(legacy_db: Path) -> None:
    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 0

    connection = sqlite3.connect(legacy_db)
    columns = migrate_batch_jobs.table_columns(connection, "analysis_jobs")
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    connection.close()

    assert {"batch_id", "progress", "current_step", "worker_id"} <= columns
    assert {"heartbeat_at", "attempt_count", "archive_id", "notified_at"} <= columns
    assert "analysis_batches" in tables
    assert "job_events" in tables
    assert "users" in tables


def test_migration_preserves_unrelated_data(legacy_db: Path) -> None:
    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 0

    connection = sqlite3.connect(legacy_db)
    users = connection.execute("SELECT username, email FROM users").fetchall()
    fits = connection.execute("SELECT original_filename FROM fits_files").fetchall()
    connection.close()

    assert users == [("alice", "alice@example.com")]
    assert fits == [("science.fits",)]


def test_migration_refuses_to_drop_queued_jobs(legacy_db: Path) -> None:
    connection = sqlite3.connect(legacy_db)
    connection.execute(
        "INSERT INTO analysis_jobs (user_id, fits_file_id, status) "
        "VALUES (1, 1, 'queued')"
    )
    connection.execute(
        "INSERT INTO job_events (job_id, event_type) VALUES (1, 'queued')"
    )
    connection.commit()
    connection.close()

    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 2

    connection = sqlite3.connect(legacy_db)
    assert migrate_batch_jobs.count_rows(connection, "analysis_jobs") == 1
    assert not migrate_batch_jobs.table_exists(connection, "analysis_batches")
    connection.close()


def test_migration_force_discards_queued_jobs(legacy_db: Path) -> None:
    connection = sqlite3.connect(legacy_db)
    connection.execute(
        "INSERT INTO analysis_jobs (user_id, fits_file_id, status) "
        "VALUES (1, 1, 'queued')"
    )
    connection.commit()
    connection.close()

    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True, force=True) == 0

    connection = sqlite3.connect(legacy_db)
    assert migrate_batch_jobs.count_rows(connection, "analysis_jobs") == 0
    assert migrate_batch_jobs.is_up_to_date(connection) is True
    connection.close()


def test_migration_is_idempotent(legacy_db: Path) -> None:
    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 0
    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 0


def test_migrated_legacy_database_works_with_the_orm(legacy_db: Path) -> None:
    """Rehearsal for the production upgrade: migrate, then use the queue.

    The migrated file was not built by ``create_all``, so exercising it through
    the ORM is what proves the rebuilt DDL matches the model: enum names, server
    defaults, the new nullable columns and the removed uniqueness constraint
    that used to forbid a second analysis of the same image. Only the queue
    entities are touched, because ``users`` and ``fits_files`` are intentionally
    left alone by the script.
    """
    assert migrate_batch_jobs.run_migration(legacy_db, skip_backup=True) == 0

    engine = create_engine(f"sqlite:///{legacy_db}")
    db = sessionmaker(bind=engine)()
    try:
        batch = AnalysisBatch(
            user_id=1, label="night 1", notify_email=True, job_count=2
        )
        db.add(batch)
        db.commit()

        jobs = [
            AnalysisJob(user_id=1, fits_file_id=1, batch_id=batch.id)
            for _ in range(2)
        ]
        db.add_all(jobs)
        db.commit()
        for job in jobs:
            db.refresh(job)

        # Two jobs for one image, inserted in the same second: the old
        # UNIQUE(fits_file_id, created_at) would have rejected the second one.
        assert jobs[0].id != jobs[1].id
        assert [job.status for job in jobs] == [JobStatus.QUEUED, JobStatus.QUEUED]
        assert [job.progress for job in jobs] == [0, 0]
        assert [job.attempt_count for job in jobs] == [0, 0]

        job = jobs[0]
        job.status = JobStatus.RUNNING
        job.progress = 40
        job.current_step = "photometry"
        job.worker_id = "worker-1"
        job.started_at = datetime.now(timezone.utc)
        db.add(JobEvent(job_id=job.id, event_type="claimed", message="worker-1"))
        db.commit()
        db.refresh(job)

        assert job.status is JobStatus.RUNNING
        assert job.progress == 40
        assert [event.event_type for event in job.events] == ["claimed"]
        assert sorted(queued.id for queued in batch.jobs) == sorted(
            queued_job.id for queued_job in jobs
        )
    finally:
        db.close()
        engine.dispose()


def test_migration_matches_the_orm_schema(tmp_path: Path) -> None:
    """A database created by ``create_all`` must already satisfy the script."""
    db_path = tmp_path / "fresh.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    engine.dispose()

    connection = sqlite3.connect(db_path)
    assert migrate_batch_jobs.is_up_to_date(connection) is True
    connection.close()

    assert migrate_batch_jobs.run_migration(db_path, skip_backup=True) == 0


def test_migration_reports_missing_database(tmp_path: Path) -> None:
    assert migrate_batch_jobs.run_migration(tmp_path / "nope.db", skip_backup=True) == 1
