"""Contract tests for the batch queue routes.

They pin the parts the Streamlit page and the worker rely on:

* submitting creates exactly one queued job per image and answers with ids,
* invalid input is refused *before* anything is queued,
* another account's batch, job or archive is a ``404``,
* a result archive is only served from inside the results root.
"""

from __future__ import annotations

import importlib
import json
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from api import batch_routes, storage as api_storage
from api import config as api_config
from api import main as api_main
from api.database import Base, get_db
from api.main import app
from api.models import AnalysisBatch, AnalysisJob, JobStatus, User, ZipArchive

PASSWORD = "OldPass123"


@pytest.fixture
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Test client with an isolated database, FITS root and results root."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'batch_api.db'}",
        connect_args={"check_same_thread": False},
    )
    testing_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(api_main, "engine", engine)

    fits_root = tmp_path / "fits_root"
    fits_root.mkdir()
    monkeypatch.setattr(api_storage, "FITS_STORAGE_ROOT", fits_root)

    results_root = tmp_path / "results_root"
    results_root.mkdir()
    monkeypatch.setattr(batch_routes, "RESULTS_ROOT", results_root)

    def override_get_db() -> Iterator[Session]:
        db = testing_session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app) as client:
        for username, email in (
            ("alice", "alice@example.com"),
            ("bob", "bob@example.com"),
        ):
            response = client.post(
                "/api/register",
                json={"username": username, "password": PASSWORD, "email": email},
            )
            assert response.status_code == 201
        yield client, testing_session, results_root

    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def _upload(client: TestClient, user: str, name: str, payload: bytes) -> int:
    response = client.post(
        "/api/upload/fits",
        files={"file": (name, payload, "application/fits")},
        auth=(user, PASSWORD),
    )
    assert response.status_code in (200, 201), response.text
    return int(response.json()["id"])


def _fits_bytes(filter_name: str) -> bytes:
    """Minimal FITS image whose FILTER keyword names a band."""
    import io

    import numpy as np
    from astropy.io import fits

    hdu = fits.PrimaryHDU(np.zeros((4, 4), dtype=np.float32))
    hdu.header["FILTER"] = filter_name
    buffer = io.BytesIO()
    hdu.writeto(buffer)
    return buffer.getvalue()


def _submit(
    client: TestClient,
    user: str,
    fits_ids: list[int],
    *,
    parameters: dict[str, Any] | None = None,
    label: str | None = "night 1",
    notify: bool = True,
):
    return client.post(
        "/api/batches",
        json={
            "fits_ids": fits_ids,
            "parameters": parameters or {},
            "label": label,
            "notify": notify,
        },
        auth=(user, PASSWORD),
    )


def test_submit_creates_one_job_per_image(api_env: Any) -> None:
    client, session_factory, _ = api_env
    first = _upload(client, "alice", "science_1.fits", b"one")
    second = _upload(client, "alice", "science_2.fits", b"two")

    response = _submit(client, "alice", [first, second])

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["queued"] == 2
    assert len(body["job_ids"]) == 2
    assert body["queue_position"] == 1

    with session_factory() as db:
        jobs = db.query(AnalysisJob).order_by(AnalysisJob.id).all()
        assert [job.status for job in jobs] == [JobStatus.QUEUED, JobStatus.QUEUED]
        assert all(job.batch_id == body["batch_id"] for job in jobs)
        assert jobs[0].fits_file.original_filename == "science_1.fits"
        # The validated parameter set is stored with the job.
        assert '"seeing"' in (jobs[0].parameters_json or "")

        batch = jobs[0].batch
        assert batch.job_count == 2
        assert batch.notify_email is True
        assert batch.label == "night 1"


def test_omitted_filter_band_follows_each_image_header(api_env: Any) -> None:
    """A mixed RAPAS batch calibrates each image in its own band."""
    client, session_factory, _ = api_env
    g_frame = _upload(client, "alice", "g_frame.fits", _fits_bytes("RAPAS A"))
    rp_frame = _upload(client, "alice", "rp_frame.fits", _fits_bytes("RAPAS C"))

    response = _submit(
        client,
        "alice",
        [g_frame, rp_frame],
        parameters={"astrometry_check": False},
    )
    assert response.status_code == 201, response.text

    with session_factory() as db:
        jobs = db.query(AnalysisJob).order_by(AnalysisJob.id).all()
        stored = [json.loads(job.parameters_json) for job in jobs]

    assert [item["filter_band"] for item in stored] == [
        "phot_g_mean_mag",
        "phot_rp_mean_mag",
    ]
    assert all(item["astrometry_check"] is False for item in stored)


def test_omitted_filter_band_keeps_the_header_filter_system(api_env: Any) -> None:
    """Johnson-Cousins R and SDSS r headers do not fall back to Gaia G."""
    client, session_factory, _ = api_env
    cousins = _upload(client, "alice", "cousins_r.fits", _fits_bytes("R"))
    sdss = _upload(client, "alice", "sdss_r.fits", _fits_bytes("rsdss"))
    unknown = _upload(client, "alice", "mystery.fits", _fits_bytes("MYSTERY"))

    response = _submit(
        client,
        "alice",
        [cousins, sdss, unknown],
        parameters={"astrometry_check": False},
    )
    assert response.status_code == 201, response.text

    with session_factory() as db:
        jobs = db.query(AnalysisJob).order_by(AnalysisJob.id).all()
        stored = [json.loads(job.parameters_json) for job in jobs]

    assert [item["filter_band"] for item in stored] == [
        "r_jkc_mag",
        "rmag",
        "phot_g_mean_mag",
    ]


def test_explicit_filter_band_applies_to_the_whole_batch(api_env: Any) -> None:
    client, session_factory, _ = api_env
    g_frame = _upload(client, "alice", "g_frame.fits", _fits_bytes("RAPAS A"))
    rp_frame = _upload(client, "alice", "rp_frame.fits", _fits_bytes("RAPAS C"))

    response = _submit(
        client,
        "alice",
        [g_frame, rp_frame],
        parameters={"filter_band": "phot_g_mean_mag"},
    )
    assert response.status_code == 201, response.text

    with session_factory() as db:
        jobs = db.query(AnalysisJob).order_by(AnalysisJob.id).all()
        bands = [json.loads(job.parameters_json)["filter_band"] for job in jobs]

    assert bands == ["phot_g_mean_mag", "phot_g_mean_mag"]


def test_batch_listing_and_detail_report_counts(api_env: Any) -> None:
    client, _, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    created = _submit(client, "alice", [fits_id]).json()

    listing = client.get("/api/batches", auth=("alice", PASSWORD))
    assert listing.status_code == 200
    batches = listing.json()["batches"]
    assert [batch["id"] for batch in batches] == [created["batch_id"]]
    assert batches[0]["status"] == "queued"
    assert batches[0]["queued"] == 1
    assert batches[0]["progress"] == 0

    detail = client.get(
        f"/api/batches/{created['batch_id']}", auth=("alice", PASSWORD)
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["job_count"] == 1
    assert payload["jobs"][0]["original_filename"] == "science.fits"
    assert payload["jobs"][0]["status"] == "queued"


def test_job_detail_includes_events_and_parameters(api_env: Any) -> None:
    client, _, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    job_id = _submit(client, "alice", [fits_id]).json()["job_ids"][0]

    response = client.get(f"/api/jobs/{job_id}", auth=("alice", PASSWORD))

    assert response.status_code == 200
    body = response.json()
    assert body["original_filename"] == "science.fits"
    assert body["attempt_count"] == 0
    assert body["parameters"]["seeing"] == 3.0
    assert [event["event_type"] for event in body["events"]] == ["queued"]


def test_another_account_cannot_read_the_batch_or_job(api_env: Any) -> None:
    client, _, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    created = _submit(client, "alice", [fits_id]).json()

    assert (
        client.get(
            f"/api/batches/{created['batch_id']}", auth=("bob", PASSWORD)
        ).status_code
        == 404
    )
    assert (
        client.get(f"/api/jobs/{created['job_ids'][0]}", auth=("bob", PASSWORD)).status_code
        == 404
    )


def test_unknown_fits_id_is_refused(api_env: Any) -> None:
    client, _, _ = api_env

    response = _submit(client, "alice", [9999])

    assert response.status_code == 404
    assert "Unknown FITS id" in response.json()["detail"]


def test_two_images_with_the_same_base_name_are_refused(api_env: Any) -> None:
    """save_fits_with_wcs would silently overwrite one of them."""
    client, _, _ = api_env
    first = _upload(client, "alice", "science.fits", b"one")
    second = _upload(client, "alice", "science.fit", b"two")

    response = _submit(client, "alice", [first, second])

    assert response.status_code == 400
    assert "share the base filename" in response.json()["detail"]


def test_invalid_parameters_queue_nothing(api_env: Any) -> None:
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")

    response = _submit(client, "alice", [fits_id], parameters={"fwhm_radius_factor": 1.1})

    assert response.status_code == 422
    assert "reserved" in response.json()["detail"]
    with session_factory() as db:
        assert db.query(AnalysisJob).count() == 0


def test_unknown_parameter_name_is_refused(api_env: Any) -> None:
    client, _, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")

    response = _submit(client, "alice", [fits_id], parameters={"not_a_setting": 1})

    assert response.status_code == 422


def test_queue_cap_is_enforced(api_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, _, _ = api_env
    monkeypatch.setattr(batch_routes, "MAX_QUEUED_JOBS_PER_USER", 1)
    fits_id = _upload(client, "alice", "science.fits", b"x")

    assert _submit(client, "alice", [fits_id]).status_code == 201
    overflow = _submit(client, "alice", [fits_id])

    assert overflow.status_code == 429
    assert "Queue limit" in overflow.json()["detail"]


def test_queue_cap_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ceiling is a deployment setting, not a literal in the route module."""
    preset = str(api_config.MAX_QUEUED_JOBS_PER_USER)
    monkeypatch.setenv("RPP_MAX_QUEUED_JOBS_PER_USER", "7")
    try:
        importlib.reload(api_config)
        assert api_config.MAX_QUEUED_JOBS_PER_USER == 7
    finally:
        monkeypatch.delenv("RPP_MAX_QUEUED_JOBS_PER_USER")
        importlib.reload(api_config)
    assert str(api_config.MAX_QUEUED_JOBS_PER_USER) == preset


def test_queue_cap_defaults_to_fifty_and_is_shared() -> None:
    assert api_config.MAX_QUEUED_JOBS_PER_USER == 50
    assert batch_routes.MAX_QUEUED_JOBS_PER_USER == 50


def test_queue_stats_reports_counts_and_worker_health(api_env: Any) -> None:
    """Operators get depths and heartbeat age without reading SQLite."""
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    _submit(client, "alice", [fits_id])
    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.status = JobStatus.RUNNING
        job.heartbeat_at = datetime.utcnow() - timedelta(seconds=30)
        db.commit()

    response = client.get("/api/queue/stats", auth=("alice", PASSWORD))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["queued"] == 0
    assert body["running"] == 1
    assert body["succeeded"] == 0
    assert body["failed"] == 0
    assert body["total_jobs"] == 1
    assert body["oldest_queued_at"] is None
    assert body["oldest_queued_age_seconds"] is None
    assert body["last_heartbeat_at"] is not None
    assert 25 <= body["last_heartbeat_age_seconds"] <= 120
    # A running job keeps its batch open, so nothing is awaiting notification.
    assert body["batches_awaiting_notification"] == 0

    with session_factory() as db:
        db.query(AnalysisJob).one().status = JobStatus.SUCCEEDED
        db.commit()

    body = client.get("/api/queue/stats", auth=("alice", PASSWORD)).json()

    assert (body["queued"], body["running"], body["succeeded"]) == (0, 0, 1)
    assert body["last_heartbeat_at"] is None
    assert body["last_heartbeat_age_seconds"] is None
    # Every job is terminal but the batch was never closed by a notify sweep.
    assert body["batches_awaiting_notification"] == 1


def test_queue_stats_reports_the_oldest_queued_job(api_env: Any) -> None:
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    _submit(client, "alice", [fits_id])
    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.created_at = datetime.utcnow() - timedelta(hours=2)
        db.commit()

    body = client.get("/api/queue/stats", auth=("alice", PASSWORD)).json()

    assert body["queued"] == 1
    assert body["oldest_queued_at"] is not None
    assert 7000 <= body["oldest_queued_age_seconds"] <= 7400


def test_queue_stats_requires_authentication(api_env: Any) -> None:
    client, _, _ = api_env

    assert client.get("/api/queue/stats").status_code == 401


def test_cancel_batch_stops_only_images_that_have_not_started(api_env: Any) -> None:
    client, session_factory, _ = api_env
    first = _upload(client, "alice", "scan_1.fits", b"one")
    second = _upload(client, "alice", "scan_2.fits", b"two")
    created = _submit(client, "alice", [first, second]).json()
    with session_factory() as db:
        running = db.query(AnalysisJob).order_by(AnalysisJob.id).first()
        running.status = JobStatus.RUNNING
        running.heartbeat_at = datetime.utcnow()
        db.commit()
        running_id = running.id

    response = client.post(
        f"/api/batches/{created['batch_id']}/cancel", auth=("alice", PASSWORD)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cancelled"] == 1
    # One image is still running, so the batch itself is not finished yet.
    assert body["status"] == "running"
    with session_factory() as db:
        jobs = db.query(AnalysisJob).order_by(AnalysisJob.id).all()
        assert [job.status for job in jobs] == [
            JobStatus.RUNNING,
            JobStatus.CANCELLED,
        ]
        assert jobs[0].id == running_id
        assert jobs[1].current_step == "cancelled"
        assert jobs[1].completed_at is not None
        assert any(event.event_type == "cancelled" for event in jobs[1].events)

    listing = client.get("/api/batches", auth=("alice", PASSWORD)).json()
    assert listing["batches"][0]["cancelled"] == 1
    assert listing["batches"][0]["queued"] == 0
    assert listing["batches"][0]["running"] == 1


def test_the_cancel_update_never_overwrites_a_claimed_job(api_env: Any) -> None:
    """The ``status = 'QUEUED'`` guard lives in the UPDATE, not a prior read."""
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    job_id = _submit(client, "alice", [fits_id]).json()["job_ids"][0]
    with session_factory() as db:
        # The worker claimed the job after the route would have read it.
        db.query(AnalysisJob).filter(AnalysisJob.id == job_id).update(
            {AnalysisJob.status: JobStatus.RUNNING}, synchronize_session=False
        )
        db.commit()

        flipped = batch_routes._cancel_queued_jobs(
            db, [job_id], username="alice"
        )

        assert flipped == []
        db.rollback()
    with session_factory() as db:
        assert db.query(AnalysisJob).one().status == JobStatus.RUNNING


def test_cancel_batch_with_nothing_queued_is_a_conflict(api_env: Any) -> None:
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    created = _submit(client, "alice", [fits_id]).json()
    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.status = JobStatus.RUNNING
        db.commit()

    response = client.post(
        f"/api/batches/{created['batch_id']}/cancel", auth=("alice", PASSWORD)
    )

    assert response.status_code == 409
    assert "No queued image to cancel" in response.json()["detail"]


def test_cancel_one_queued_image(api_env: Any) -> None:
    client, _, _ = api_env
    first = _upload(client, "alice", "scan_1.fits", b"one")
    second = _upload(client, "alice", "scan_2.fits", b"two")
    created = _submit(client, "alice", [first, second]).json()
    job_id = created["job_ids"][0]

    response = client.post(f"/api/jobs/{job_id}/cancel", auth=("alice", PASSWORD))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "job_id": job_id,
        "cancelled": 1,
        "status": "cancelled",
    }
    # Cancelling twice is a conflict, not a second cancellation.
    again = client.post(f"/api/jobs/{job_id}/cancel", auth=("alice", PASSWORD))
    assert again.status_code == 409
    assert "Only a queued image can be cancelled" in again.json()["detail"]
    # Another account cannot touch the queue at all.
    assert (
        client.post(
            f"/api/jobs/{created['job_ids'][1]}/cancel", auth=("bob", PASSWORD)
        ).status_code
        == 404
    )


def test_retry_a_failed_image_requeues_it_and_reopens_the_batch(api_env: Any) -> None:
    client, session_factory, _ = api_env
    first = _upload(client, "alice", "scan_1.fits", b"one")
    second = _upload(client, "alice", "scan_2.fits", b"two")
    created = _submit(client, "alice", [first, second]).json()
    done_id, failed_id = created["job_ids"]
    with session_factory() as db:
        done = db.query(AnalysisJob).filter(AnalysisJob.id == done_id).one()
        done.status = JobStatus.SUCCEEDED
        done.progress = 100
        done.completed_at = datetime.utcnow()
        failed = db.query(AnalysisJob).filter(AnalysisJob.id == failed_id).one()
        failed.status = JobStatus.FAILED
        failed.progress = 60
        failed.current_step = "failed"
        failed.error_message = "no WCS solution"
        failed.attempt_count = 3
        failed.completed_at = datetime.utcnow()
        db.commit()
        stored_parameters = failed.parameters_json
        batch = (
            db.query(AnalysisBatch)
            .filter(AnalysisBatch.id == created["batch_id"])
            .one()
        )
        # The worker's sweep has already closed and announced the batch.
        batch.finished_at = datetime.utcnow()
        batch.notified_at = datetime.utcnow()
        db.commit()

    response = client.post(f"/api/jobs/{failed_id}/retry", auth=("alice", PASSWORD))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "job_id": failed_id,
        "batch_id": created["batch_id"],
        "status": "queued",
    }
    with session_factory() as db:
        job = db.query(AnalysisJob).filter(AnalysisJob.id == failed_id).one()
        assert job.status == JobStatus.QUEUED
        assert job.progress == 0
        assert job.error_message is None
        assert job.current_step == "retrying"
        assert job.started_at is None
        assert job.completed_at is None
        assert job.attempt_count == 0
        # The stored parameters are reused: a retry never re-uploads the frame.
        assert job.parameters_json == stored_parameters
        assert any(event.event_type == "retried" for event in job.events)
        batch = (
            db.query(AnalysisBatch)
            .filter(AnalysisBatch.id == created["batch_id"])
            .one()
        )
        assert batch.finished_at is None
        assert batch.notified_at is None

    stats = client.get("/api/queue/stats", auth=("alice", PASSWORD)).json()
    assert stats["queued"] == 1
    assert stats["failed"] == 0
    assert stats["batches_awaiting_notification"] == 0


def test_retry_refuses_anything_but_a_finished_image(api_env: Any) -> None:
    client, session_factory, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    created = _submit(client, "alice", [fits_id]).json()
    job_id = created["job_ids"][0]

    queued = client.post(f"/api/jobs/{job_id}/retry", auth=("alice", PASSWORD))
    assert queued.status_code == 409
    assert "Only a failed or cancelled image can be retried" in queued.json()["detail"]

    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.status = JobStatus.RUNNING
        db.commit()
    assert (
        client.post(f"/api/jobs/{job_id}/retry", auth=("alice", PASSWORD)).status_code
        == 409
    )

    # A cancelled image is retryable: cancelling by mistake is recoverable.
    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.status = JobStatus.CANCELLED
        db.commit()
    retried = client.post(f"/api/jobs/{job_id}/retry", auth=("alice", PASSWORD))
    assert retried.status_code == 200, retried.text

    with session_factory() as db:
        job = db.query(AnalysisJob).one()
        job.status = JobStatus.SUCCEEDED
        db.commit()
    assert (
        client.post(f"/api/jobs/{job_id}/retry", auth=("alice", PASSWORD)).status_code
        == 409
    )
    # Another account cannot retry this image at all.
    assert (
        client.post(f"/api/jobs/{job_id}/retry", auth=("bob", PASSWORD)).status_code
        == 404
    )


def test_retry_respects_the_queue_limit(
    api_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, session_factory, _ = api_env
    first = _upload(client, "alice", "scan_1.fits", b"one")
    second = _upload(client, "alice", "scan_2.fits", b"two")
    created = _submit(client, "alice", [first, second]).json()
    failed_id = created["job_ids"][1]
    # The first image is still waiting, so only one more may be queued.
    monkeypatch.setattr(batch_routes, "MAX_QUEUED_JOBS_PER_USER", 1)
    with session_factory() as db:
        job = db.query(AnalysisJob).filter(AnalysisJob.id == failed_id).one()
        job.status = JobStatus.FAILED
        db.commit()

    response = client.post(f"/api/jobs/{failed_id}/retry", auth=("alice", PASSWORD))

    assert response.status_code == 429
    assert "Queue limit" in response.json()["detail"]
    with session_factory() as db:
        unchanged = (
            db.query(AnalysisJob).filter(AnalysisJob.id == failed_id).one()
        )
        assert unchanged.status == JobStatus.FAILED


def test_cancelled_batch_await_notification_and_appear_in_queue_stats(
    api_env: Any,
) -> None:
    client, _, _ = api_env
    fits_id = _upload(client, "alice", "science.fits", b"x")
    job_id = _submit(client, "alice", [fits_id]).json()["job_ids"][0]
    assert client.get(
        "/api/queue/stats", auth=("alice", PASSWORD)
    ).json()["batches_awaiting_notification"] == 0

    client.post(f"/api/jobs/{job_id}/cancel", auth=("alice", PASSWORD))

    stats = client.get("/api/queue/stats", auth=("alice", PASSWORD)).json()
    assert stats["queued"] == 0
    assert stats["running"] == 0
    assert stats["cancelled"] == 1
    assert stats["total_jobs"] == 1
    # The batch is complete but unannounced: the worker's sweep closes it.
    assert stats["batches_awaiting_notification"] == 1


def _make_archive(results_root: Path, name: str = "science.zip") -> Path:
    path = results_root / "private_v2" / "user_1" / "2026" / "11" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("catalog.csv", "id,ra\n1,2\n")
    return path


def test_archive_list_and_download(api_env: Any) -> None:
    client, session_factory, results_root = api_env
    path = _make_archive(results_root)
    with session_factory() as db:
        alice = db.query(User).filter(User.username == "alice").one()
        archive = ZipArchive(
            user_id=alice.id,
            archive_filename=path.name,
            stored_relpath=str(path),
        )
        db.add(archive)
        db.commit()
        archive_id = archive.id

    listing = client.get("/api/archives", auth=("alice", PASSWORD))
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()["archives"]] == [archive_id]

    download = client.get(
        f"/api/archives/{archive_id}/download", auth=("alice", PASSWORD)
    )
    assert download.status_code == 200
    assert download.content.startswith(b"PK")
    assert download.headers["content-type"] == "application/zip"

    # Another account must not see or fetch it.
    assert client.get("/api/archives", auth=("bob", PASSWORD)).json()["archives"] == []
    assert (
        client.get(
            f"/api/archives/{archive_id}/download", auth=("bob", PASSWORD)
        ).status_code
        == 404
    )


def test_archive_outside_the_results_root_is_not_served(api_env: Any) -> None:
    client, session_factory, results_root = api_env
    outside = results_root.parent / "outside.zip"
    with zipfile.ZipFile(outside, "w") as archive:
        archive.writestr("secret.txt", "no")
    with session_factory() as db:
        alice = db.query(User).filter(User.username == "alice").one()
        record = ZipArchive(
            user_id=alice.id,
            archive_filename="outside.zip",
            stored_relpath=str(outside),
        )
        db.add(record)
        db.commit()
        archive_id = record.id

    response = client.get(
        f"/api/archives/{archive_id}/download", auth=("alice", PASSWORD)
    )

    assert response.status_code == 404


def test_relative_archive_path_is_resolved_against_the_root(api_env: Any) -> None:
    client, session_factory, results_root = api_env
    path = _make_archive(results_root, "relative.zip")
    relative = path.relative_to(results_root).as_posix()
    with session_factory() as db:
        alice = db.query(User).filter(User.username == "alice").one()
        record = ZipArchive(
            user_id=alice.id,
            archive_filename=path.name,
            stored_relpath=relative,
        )
        db.add(record)
        db.commit()
        archive_id = record.id

    response = client.get(
        f"/api/archives/{archive_id}/download", auth=("alice", PASSWORD)
    )

    assert response.status_code == 200
