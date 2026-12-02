"""End-to-end smoke test of the queue: submit two images, collect two archives.

The rest of the batch suite is deliberately split and stubbed per layer —
``test_batch_api.py`` checks the routes, ``test_batch_worker.py`` checks the
worker with a stub runner. This test wires the real chain together once, over a
real HTTP client and the real worker entry point::

    POST /api/upload/fits  ->  POST /api/batches  ->  run_worker.run_once()
    -> zip_archives rows  ->  GET /api/archives  ->  GET /api/archives/{id}/download

Only the science is stubbed: ``run_analysis()`` is replaced by a runner that
writes a small ZIP, because real photometry needs a real image, network catalog
access and several minutes. Everything the queue owns — claiming, the job
statuses, the archive naming, the DB rows and the download route — is the real
code path.
"""

from __future__ import annotations

import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from api import batch_routes, storage as api_storage
from api import main as api_main
from api.database import Base, get_db
from api.main import app
from scripts import run_worker
from src.analysis_service import AnalysisResult

PASSWORD = "OldPass123"


@pytest.fixture
def queue_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """One database, one FITS root and one results root shared by API + worker."""
    db_path = tmp_path / "queue.db"
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(api_main, "engine", engine)

    fits_root = tmp_path / "fits_root"
    fits_root.mkdir()
    monkeypatch.setattr(api_storage, "FITS_STORAGE_ROOT", fits_root)

    results_root = tmp_path / "results_root"
    results_root.mkdir()
    # The download route resolves archive paths against this root, and the
    # worker writes into it, so both must see the same value.
    monkeypatch.setattr(batch_routes, "RESULTS_ROOT", results_root)

    def override_get_db() -> Iterator[Session]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    config = run_worker.WorkerConfig(
        db_path=db_path,
        fits_root=fits_root,
        results_root=results_root,
        worker_id="smoke-worker",
        job_timeout=0,
        stale_after=60,
        max_attempts=3,
    )

    with TestClient(app) as client:
        response = client.post(
            "/api/register",
            json={
                "username": "alice",
                "password": PASSWORD,
                "email": "alice@example.com",
            },
        )
        assert response.status_code == 201
        yield {
            "client": client,
            "session_factory": session_factory,
            "conn": run_worker.connect(db_path),
            "config": config,
            "results_root": results_root,
        }

    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def _upload(client: TestClient, name: str) -> int:
    response = client.post(
        "/api/upload/fits",
        files={"file": (name, f"SIMPLE  =                    T  / {name}".encode(), "application/fits")},
        auth=("alice", PASSWORD),
    )
    assert response.status_code in (200, 201), response.text
    return int(response.json()["id"])


def _stub_runner(written: list[str]):
    """Stand-in for ``run_analysis``: one tiny ZIP per job, no science."""

    def runner(fits_path, parameters, output_dir, **kwargs: Any) -> AnalysisResult:
        name = Path(kwargs["original_filename"]).stem
        zip_path = Path(output_dir) / f"{name}_results.zip"
        with zipfile.ZipFile(zip_path, "w") as archive:
            archive.writestr("catalog.csv", "source_id,ra,dec\n1,10.0,20.0\n")
        written.append(name)
        return AnalysisResult(
            status="succeeded",
            zip_path=zip_path,
            # Distinct per image: wcs_fits_files is unique per (user, name).
            wcs_fits_relpath=f"private_v2/user_1/2026/11/{name}_wcs.fits",
            summary={"has_wcs": True, "n_sources": 1},
        )

    return runner


def test_two_images_submitted_then_both_archives_appear(queue_env: dict[str, Any]) -> None:
    client: TestClient = queue_env["client"]
    conn = queue_env["conn"]

    # --- submit -------------------------------------------------------------
    fits_ids = [_upload(client, "science_a.fits"), _upload(client, "science_b.fits")]
    submitted = client.post(
        "/api/batches",
        json={
            "fits_ids": fits_ids,
            "parameters": {"seeing": 2.5},
            "label": "smoke",
            "notify": False,
        },
        auth=("alice", PASSWORD),
    )
    assert submitted.status_code == 201, submitted.text
    body = submitted.json()
    assert body["queued"] == 2
    assert len(body["job_ids"]) == 2

    queued = conn.execute(
        "SELECT status FROM analysis_jobs ORDER BY id"
    ).fetchall()
    assert [row["status"] for row in queued] == [run_worker.QUEUED] * 2

    # --- run the real worker twice -----------------------------------------
    written: list[str] = []
    runner = _stub_runner(written)
    processed = [run_worker.run_once(conn, queue_env["config"], runner=runner)]
    processed.append(run_worker.run_once(conn, queue_env["config"], runner=runner))
    assert all(processed), "the worker claimed nothing"
    assert run_worker.run_once(conn, queue_env["config"], runner=runner) is None

    assert sorted(written) == ["science_a", "science_b"]

    # --- both jobs finished and both archives are rows ----------------------
    jobs = conn.execute(
        "SELECT id, status, progress, archive_id FROM analysis_jobs ORDER BY id"
    ).fetchall()
    assert [row["status"] for row in jobs] == [run_worker.SUCCEEDED] * 2
    assert [row["progress"] for row in jobs] == [100, 100]
    assert all(row["archive_id"] is not None for row in jobs)

    archives = client.get("/api/archives", auth=("alice", PASSWORD))
    assert archives.status_code == 200
    listed = archives.json()["archives"]
    assert len(listed) == 2
    names = {item["archive_filename"] for item in listed}
    assert len(names) == 2, "the two results must not overwrite each other"

    # The files really exist under the results root, one per image. Archives are
    # filed under the current month (``run_worker._archive_dir``), so the expected
    # folder has to follow the calendar rather than a hardcoded date.
    now = datetime.now()
    expected_dir = (
        queue_env["results_root"] / "private_v2" / "user_1" / f"{now:%Y}" / f"{now:%m}"
    )
    for item in listed:
        path = Path(item["stored_relpath"])
        assert path.is_file()
        assert path.parent == expected_dir
        with zipfile.ZipFile(path) as archive:
            assert archive.namelist() == ["catalog.csv"]

    # --- and the download route serves both --------------------------------
    for item in listed:
        download = client.get(
            f"/api/archives/{item['id']}/download", auth=("alice", PASSWORD)
        )
        assert download.status_code == 200
        assert download.content[:2] == b"PK"

    # The scratch directories are cleaned up once a job is terminal.
    batch_dirs = list(
        (queue_env["results_root"] / "private_v2" / "user_1").glob("batch_*")
    )
    assert batch_dirs == [] or all(not any(d.iterdir()) for d in batch_dirs)
