#!/usr/bin/env python3
"""
Migration script for the batch-analysis job queue schema.

``Base.metadata.create_all()`` creates missing tables but cannot add columns to
an existing one. The production database already contains an ``analysis_jobs``
table built from the pre-batch model, so the queue needs a rebuild:

* ``analysis_batches`` is created (one row per submitted batch),
* ``analysis_jobs`` is dropped and recreated with ``batch_id``, ``progress``,
  ``current_step``, ``worker_id``, ``heartbeat_at``, ``attempt_count``,
  ``archive_id``, ``started_at`` and ``notified_at``, and without the old
  ``uq_job_file_created`` uniqueness constraint (which forbade re-running an
  image),
* ``job_events`` is dropped and recreated unchanged, purely because its foreign
  key points at the table being replaced.

The drop is safe only while both tables are empty. The script refuses to run if
``analysis_jobs`` or ``job_events`` hold rows unless ``--force`` is passed, and
always makes a timestamped backup first unless ``--skip-backup`` is given.

Usage:
    python scripts/migrate_batch_jobs.py [--db-path PATH] [--force] [--skip-backup]

Exit codes:
    0  migrated, or already up to date
    1  error / unsafe state, nothing changed
    2  data present and --force not given, nothing changed
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

# Add parent directory to path to import api modules
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BATCH_COLUMNS = (
    "batch_id",
    "progress",
    "current_step",
    "worker_id",
    "heartbeat_at",
    "attempt_count",
    "archive_id",
    "started_at",
    "notified_at",
)


def get_default_db_path() -> Path:
    """Get the default database path from api/config.py."""
    try:
        from api.config import DB_PATH

        return DB_PATH
    except ImportError:
        return Path(__file__).resolve().parent.parent / "users.db"


def backup_database(db_path: Path) -> Path:
    """Create a timestamped copy of the database next to it."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.parent / f"{db_path.stem}_backup_{timestamp}{db_path.suffix}"
    shutil.copy2(db_path, backup_path)
    return backup_path


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True when *table_name* is present in the database."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the column names of a table (empty set when it does not exist)."""
    if not table_exists(conn, table_name):
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table_name})")}


def count_rows(conn: sqlite3.Connection, table_name: str) -> int:
    """Return the row count of a table, 0 when it does not exist."""
    if not table_exists(conn, table_name):
        return 0
    row = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()  # noqa: S608
    return int(row[0])


def is_up_to_date(conn: sqlite3.Connection) -> bool:
    """Return True when the queue tables already carry the batch schema."""
    return (
        table_exists(conn, "analysis_batches")
        and table_exists(conn, "analysis_jobs")
        and set(BATCH_COLUMNS).issubset(table_columns(conn, "analysis_jobs"))
    )


def create_analysis_batches_table(conn: sqlite3.Connection) -> bool:
    """Create ``analysis_batches`` when it is missing."""
    if table_exists(conn, "analysis_batches"):
        print("  Table 'analysis_batches' already exists - skipping")
        return False

    print("  Creating table 'analysis_batches'...")
    conn.execute(
        """
        CREATE TABLE analysis_batches (
            id INTEGER NOT NULL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            label VARCHAR(255),
            notify_email BOOLEAN NOT NULL DEFAULT 0,
            job_count INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at DATETIME,
            notified_at DATETIME,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX ix_analysis_batches_user_id ON analysis_batches (user_id)"
    )
    return True


def recreate_analysis_jobs_table(conn: sqlite3.Connection) -> None:
    """Drop and recreate ``analysis_jobs`` with the batch queue columns."""
    print("  Recreating table 'analysis_jobs'...")
    conn.execute("DROP TABLE IF EXISTS analysis_jobs")
    conn.execute(
        """
        CREATE TABLE analysis_jobs (
            id INTEGER NOT NULL PRIMARY KEY,
            user_id INTEGER NOT NULL,
            fits_file_id INTEGER NOT NULL,
            batch_id INTEGER,
            parameters_json TEXT,
            status VARCHAR(9) NOT NULL DEFAULT 'QUEUED',
            progress INTEGER NOT NULL DEFAULT 0,
            current_step VARCHAR(255),
            worker_id VARCHAR(128),
            attempt_count INTEGER NOT NULL DEFAULT 0,
            result_relpath VARCHAR(1024),
            error_message TEXT,
            started_at DATETIME,
            heartbeat_at DATETIME,
            archive_id INTEGER,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at DATETIME,
            notified_at DATETIME,
            FOREIGN KEY (user_id) REFERENCES users (id),
            FOREIGN KEY (fits_file_id) REFERENCES fits_files (id),
            FOREIGN KEY (batch_id) REFERENCES analysis_batches (id),
            FOREIGN KEY (archive_id) REFERENCES zip_archives (id)
        )
        """
    )
    conn.execute("CREATE INDEX ix_analysis_jobs_user_id ON analysis_jobs (user_id)")
    conn.execute("CREATE INDEX ix_analysis_jobs_batch_id ON analysis_jobs (batch_id)")
    conn.execute("CREATE INDEX ix_analysis_jobs_status ON analysis_jobs (status)")


def recreate_job_events_table(conn: sqlite3.Connection) -> None:
    """Drop and recreate ``job_events`` so its foreign key is valid again."""
    print("  Recreating table 'job_events'...")
    conn.execute("DROP TABLE IF EXISTS job_events")
    conn.execute(
        """
        CREATE TABLE job_events (
            id INTEGER NOT NULL PRIMARY KEY,
            job_id INTEGER NOT NULL,
            event_type VARCHAR(64) NOT NULL,
            message TEXT,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (job_id) REFERENCES analysis_jobs (id)
        )
        """
    )
    conn.execute("CREATE INDEX ix_job_events_job_id ON job_events (job_id)")


def verify_migration(conn: sqlite3.Connection) -> dict[str, dict[str, object]]:
    """Return a summary of the queue tables for the final report."""
    report: dict[str, dict[str, object]] = {}
    for table in ("analysis_batches", "analysis_jobs", "job_events"):
        exists = table_exists(conn, table)
        report[table] = {
            "exists": exists,
            "rows": count_rows(conn, table) if exists else None,
            "batch_columns_ok": (
                set(BATCH_COLUMNS).issubset(table_columns(conn, table))
                if table == "analysis_jobs"
                else None
            ),
        }
    return report


def run_migration(
    db_path: Path, skip_backup: bool = False, force: bool = False
) -> int:
    """Rebuild the queue tables. Returns a process exit code."""
    print(f"\n{'=' * 60}")
    print("Batch Analysis Job Queue Migration")
    print(f"{'=' * 60}\n")
    print(f"Database: {db_path}")

    if not db_path.exists():
        print(f"\nERROR: Database file not found: {db_path}")
        print("Create it first (start the API once) so 'users' exists.")
        return 1

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        if is_up_to_date(conn):
            print("\nQueue tables already use the batch schema - nothing to do.")
            return 0

        pending = {
            table: count_rows(conn, table)
            for table in ("analysis_jobs", "job_events")
        }
        if any(pending.values()) and not force:
            print("\nERROR: the queue tables are not empty, refusing to drop them:")
            for table, rows in pending.items():
                print(f"  {table}: {rows} rows")
            print(
                "\nDrain the queue first, or re-run with --force to discard them "
                "after the backup."
            )
            return 2

        if not skip_backup:
            print("\n[Step 1/3] Creating backup...")
            try:
                backup_path = backup_database(db_path)
            except Exception as exc:
                print(f"  ERROR creating backup: {exc}")
                return 1
            print(f"  Backup created: {backup_path}")
        else:
            print("\n[Step 1/3] Skipping backup (--skip-backup)")

        print("\n[Step 2/3] Rebuilding queue tables...")
        try:
            create_analysis_batches_table(conn)
            recreate_analysis_jobs_table(conn)
            recreate_job_events_table(conn)
            conn.commit()
        except Exception as exc:
            conn.rollback()
            print(f"\n  ERROR during migration: {exc}")
            return 1

        print("\n[Step 3/3] Verifying...")
        report = verify_migration(conn)
        ok = True
        for table, info in report.items():
            if not info["exists"]:
                print(f"    [MISSING] {table}")
                ok = False
                continue
            print(f"    [OK] {table}: {info['rows']} rows")
            if info["batch_columns_ok"] is False:
                print(f"    [MISSING COLUMNS] {table}")
                ok = False
        if not ok:
            print("\n  WARNING: migration did not produce the expected schema.")
            return 1

        print("\n  analysis_jobs columns:")
        for name in sorted(table_columns(conn, "analysis_jobs")):
            print(f"    - {name}")
    finally:
        conn.close()

    print(f"\n{'=' * 60}")
    print("Migration completed successfully!")
    print(f"{'=' * 60}\n")
    return 0


def main() -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(
        description="Rebuild analysis_jobs/job_events and add analysis_batches.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="Path to the SQLite database file (default: from api/config.py)",
    )
    parser.add_argument(
        "--skip-backup",
        action="store_true",
        help="Do not copy the database before changing it",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Discard existing queue rows instead of refusing to run",
    )

    args = parser.parse_args()
    db_path = args.db_path or get_default_db_path()
    return run_migration(db_path, skip_backup=args.skip_backup, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
