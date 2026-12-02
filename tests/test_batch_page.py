"""End-to-end AppTest coverage for ``pages/batch.py``.

The page talks to the FastAPI backend only through ``pages.api_client.ApiClient``,
so replacing that class with an in-memory double lets the test drive the real
Streamlit script: upload two FITS frames, review them, queue the batch, watch the
monitor tables, then prepare and render a ZIP download. No HTTP server, no
worker and no science pipeline is involved.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
from astropy.io import fits
from streamlit.testing.v1 import AppTest

import api.notifications as notifications
import pages.api_client as api_client

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "pages" / "batch.py"


def _fits_bytes(filter_name: str, instrument: str = "SYNTHCAM") -> bytes:
    """Return a minimal FITS file whose header the review table can read."""
    hdu = fits.PrimaryHDU()
    hdu.header["FILTER"] = filter_name
    hdu.header["INSTRUME"] = instrument
    buffer = io.BytesIO()
    fits.HDUList([hdu]).writeto(buffer)
    return buffer.getvalue()


def _zip_bytes(name: str = "m31.csv", text: str = "id,flux\n1,42\n") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, text)
    return buffer.getvalue()


def _batch_summary(batch_id: int, images: int, status: str = "queued") -> dict[str, Any]:
    finished = status == "finished"
    return {
        "id": batch_id,
        "label": None,
        "status": status,
        "job_count": images,
        "progress": 100 if finished else 0,
        "queued": 0 if finished else images,
        "running": 0,
        "succeeded": images - 1 if finished else 0,
        "failed": 1 if finished else 0,
        "cancelled": 0,
        "created_at": "2026-11-27T22:00:00",
        "finished_at": "2026-11-27T22:05:00" if finished else None,
    }


class FakeBackend:
    """State the stub client mutates, readable by the assertions."""

    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes]] = []
        self.submissions: list[dict[str, Any]] = []
        self.downloads: list[int] = []
        self.batches: list[dict[str, Any]] = []
        self.details: dict[int, dict[str, Any]] = {}
        self.cancelled_batches: list[int] = []
        self.cancelled_jobs: list[int] = []
        self.retried_jobs: list[int] = []
        self.queue: dict[str, Any] = {
            "queued": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
            "total_jobs": 0,
            "oldest_queued_at": None,
            "oldest_queued_age_seconds": None,
            "last_heartbeat_at": None,
            "last_heartbeat_age_seconds": None,
            "batches_awaiting_notification": 0,
        }
        self.archive = _zip_bytes()
        self.next_fits_id = 1
        self.next_batch_id = 1


class StubApiClient:
    """Stand-in for ``pages.api_client.ApiClient`` (same methods)."""

    backend: FakeBackend

    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = base_url

    def upload_fits(
        self, username: str, password: str, filename: str, content: bytes
    ) -> dict[str, Any]:
        record = {
            "id": self.backend.next_fits_id,
            "original_filename": filename,
            "duplicate": False,
        }
        self.backend.next_fits_id += 1
        self.backend.uploads.append((filename, content))
        return record

    def submit_batch(
        self,
        username: str,
        password: str,
        fits_ids: list[int],
        parameters: dict[str, Any],
        label: str | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        batch_id = self.backend.next_batch_id
        self.backend.next_batch_id += 1
        self.backend.submissions.append(
            {
                "fits_ids": list(fits_ids),
                "parameters": dict(parameters),
                "label": label,
                "notify": notify,
                "username": username,
                "password": password,
            }
        )
        self.backend.batches.insert(0, _batch_summary(batch_id, len(fits_ids)))
        self.backend.details[batch_id] = {"id": batch_id, "jobs": []}
        return {
            "batch_id": batch_id,
            "job_ids": list(fits_ids),
            "queued": len(fits_ids),
        }

    def list_batches(self, username: str, password: str) -> list[dict[str, Any]]:
        return list(self.backend.batches)

    def get_batch(
        self, username: str, password: str, batch_id: int
    ) -> dict[str, Any]:
        return self.backend.details[int(batch_id)]

    def download_archive(self, username: str, password: str, archive_id: int) -> bytes:
        self.backend.downloads.append(int(archive_id))
        return self.backend.archive

    def cancel_batch(
        self, username: str, password: str, batch_id: int
    ) -> dict[str, Any]:
        self.backend.cancelled_batches.append(int(batch_id))
        return {"batch_id": int(batch_id), "cancelled": 1, "status": "queued"}

    def cancel_job(self, username: str, password: str, job_id: int) -> dict[str, Any]:
        self.backend.cancelled_jobs.append(int(job_id))
        return {"job_id": int(job_id), "cancelled": 1, "status": "cancelled"}

    def retry_job(self, username: str, password: str, job_id: int) -> dict[str, Any]:
        self.backend.retried_jobs.append(int(job_id))
        return {"job_id": int(job_id), "batch_id": 1, "status": "queued"}

    def queue_stats(self, username: str, password: str) -> dict[str, Any]:
        return dict(self.backend.queue)


def test_batch_page_shows_queue_health_and_cancels_queued_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeBackend()
    backend.batches = [_batch_summary(1, 2)]
    backend.details[1] = {
        "id": 1,
        "jobs": [
            {
                "id": 101,
                "original_filename": "m31.fits",
                "status": "queued",
                "progress": 0,
                "error_message": None,
                "archive_id": None,
            },
            {
                "id": 102,
                "original_filename": "m42.fits",
                "status": "queued",
                "progress": 0,
                "error_message": None,
                "archive_id": None,
            },
        ],
    }
    backend.queue.update(
        {
            "queued": 2,
            "running": 1,
            "total_jobs": 3,
            "oldest_queued_age_seconds": 240,
            "last_heartbeat_age_seconds": 12,
            "batches_awaiting_notification": 1,
        }
    )
    StubApiClient.backend = backend
    monkeypatch.setattr(api_client, "ApiClient", StubApiClient)
    monkeypatch.setattr(notifications, "is_configured", lambda: True)

    page = AppTest.from_file(str(PAGE))
    page.session_state["logged_in"] = True
    page.session_state["api_credentials"] = {
        "base_url": "http://stub.invalid",
        "username": "alice",
        "password": "secret",
    }
    page.run(timeout=60)

    assert not page.exception
    metrics = {metric.label: metric.value for metric in page.get("metric")}
    assert metrics["Waiting"] == "2"
    assert metrics["Running"] == "1"
    assert metrics["Oldest wait"] == "4 min"
    assert metrics["Worker heartbeat"] == "12 s"
    assert any("waiting for its summary email" in item.value for item in page.info)
    assert not page.warning

    assert any("Batch 1 — 2 image(s) still queued" in e.label for e in page.expander)

    page.button(key="batch_cancel_job_1").click().run(timeout=60)
    assert not page.exception
    assert backend.cancelled_jobs == [101]

    page.button(key="batch_cancel_batch_1").click().run(timeout=60)
    assert not page.exception
    assert backend.cancelled_batches == [1]


def test_batch_page_uploads_queues_monitors_and_downloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeBackend()
    StubApiClient.backend = backend
    monkeypatch.setattr(api_client, "ApiClient", StubApiClient)
    monkeypatch.setattr(notifications, "is_configured", lambda: True)

    page = AppTest.from_file(str(PAGE))
    page.session_state["logged_in"] = True
    page.session_state["api_credentials"] = {
        "base_url": "http://stub.invalid",
        "username": "alice",
        "password": "secret",
    }
    page.run(timeout=60)
    assert not page.exception
    assert page.title[0].value == "Batch Analysis"

    red = _fits_bytes("R")
    visual = _fits_bytes("V")
    page.file_uploader[0].set_value(
        [
            ("m31.fits", red, "application/fits"),
            ("m42.fits", visual, "application/fits"),
        ]
    ).run(timeout=60)
    assert not page.exception
    assert not page.error

    review = page.dataframe[0].value
    assert list(review["filename"]) == ["m31.fits", "m42.fits"]
    assert list(review["FILTER"]) == ["R", "V"]
    assert list(review["INSTRUME"]) == ["SYNTHCAM", "SYNTHCAM"]

    page.text_input(key="batch_label").set_value("night 2026-11-27")
    page.button(key="batch_submit").click().run(timeout=60)
    assert not page.exception
    assert not page.error

    assert backend.uploads == [("m31.fits", red), ("m42.fits", visual)]
    submission = backend.submissions[0]
    assert submission["fits_ids"] == [1, 2]
    assert submission["label"] == "night 2026-11-27"
    assert submission["notify"] is True
    assert submission["username"] == "alice"
    assert submission["password"] == "secret"
    assert submission["parameters"]["seeing"] == 3.0
    assert submission["parameters"]["filter_band"] == "phot_g_mean_mag"
    assert submission["parameters"]["astrometry_check"] is True
    assert any("Batch 1 queued with 2 image(s)" in item.value for item in page.success)
    assert page.session_state["batch_last_submitted"] == 1

    monitor = page.dataframe[1].value
    assert list(monitor["status"]) == ["queued"]
    assert list(monitor["images"]) == [2]

    # The worker finishes the batch (asynchronously, outside the page).
    backend.batches[0].update(_batch_summary(1, 2, status="finished"))
    backend.details[1] = {
        "id": 1,
        "jobs": [
            {
                "id": 101,
                "original_filename": "m31.fits",
                "status": "succeeded",
                "progress": 100,
                "error_message": None,
                "archive_id": 3,
            },
            {
                "id": 102,
                "original_filename": "m42.fits",
                "status": "failed",
                "progress": 100,
                "error_message": "no WCS solution",
                "archive_id": None,
            },
        ],
    }
    page.run(timeout=60)
    assert not page.exception
    assert any("Batch 1 results" in item.label for item in page.expander)

    detail = page.dataframe[-1].value
    assert list(detail["image"]) == ["m31.fits", "m42.fits"]
    assert list(detail["status"]) == ["succeeded", "failed"]
    assert list(detail["error"]) == ["", "no WCS solution"]

    page.button(key="batch_prepare_101").click().run(timeout=60)
    assert not page.exception
    assert backend.downloads == [3]
    assert page.session_state["batch_zip_101"] == backend.archive
    download = page.download_button(key="batch_download_101")
    assert download.label == "Download m31.fits.zip"
    # The failed image has no archive, so it offers no download button.
    assert [item.key for item in page.download_button] == ["batch_download_101"]

    # The failed image can be queued again without re-uploading it.
    page.button(key="batch_retry_102").click().run(timeout=60)
    assert not page.exception
    assert backend.retried_jobs == [102]
    assert any("m42.fits queued again" in item.value for item in page.success)


def test_batch_page_preselects_band_from_uploaded_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reference band follows the FILTER headers of the chosen files."""
    backend = FakeBackend()
    StubApiClient.backend = backend
    monkeypatch.setattr(api_client, "ApiClient", StubApiClient)
    monkeypatch.setattr(notifications, "is_configured", lambda: False)

    page = AppTest.from_file(str(PAGE))
    page.session_state["logged_in"] = True
    page.session_state["api_credentials"] = {
        "base_url": "http://stub.invalid",
        "username": "alice",
        "password": "secret",
    }
    page.run(timeout=60)
    assert not page.exception

    # RAPAS wheel position A is the g band.
    page.file_uploader[0].set_value(
        [
            ("g1.fits", _fits_bytes("RAPAS A"), "application/fits"),
            ("g2.fits", _fits_bytes("RAPAS A"), "application/fits"),
        ]
    ).run(timeout=60)
    assert not page.exception
    assert page.selectbox[0].value == "RAPAS_G"

    # A plain R frame names Johnson-Cousins R, the same band the interactive
    # page selects, not SDSS r.
    page.file_uploader[0].set_value(
        [("r1.fits", _fits_bytes("R"), "application/fits")]
    ).run(timeout=60)
    assert not page.exception
    assert page.selectbox[0].value == "R (Johnson-Cousins)"

    # Compact SDSS r spellings reach the SDSS r calibration.
    page.file_uploader[0].set_value(
        [("rs1.fits", _fits_bytes("rsdss"), "application/fits")]
    ).run(timeout=60)
    assert not page.exception
    assert page.selectbox[0].value == "r (SDSS)"

    # The menu now covers every band, so a V frame preselects Johnson-Cousins V.
    page.file_uploader[0].set_value(
        [("v1.fits", _fits_bytes("V"), "application/fits")]
    ).run(timeout=60)
    assert not page.exception
    assert page.selectbox[0].value == "V (Johnson-Cousins)"

    # Different filters must not silently pick one band for the batch.
    page.file_uploader[0].set_value(
        [
            ("g1.fits", _fits_bytes("RAPAS A"), "application/fits"),
            ("rp1.fits", _fits_bytes("RAPAS C"), "application/fits"),
        ]
    ).run(timeout=60)
    assert not page.exception
    assert any("different filters" in item.value for item in page.warning)


def test_batch_page_keeps_manual_band_choice_for_the_same_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A band chosen after the preselect is kept until the upload set changes."""
    backend = FakeBackend()
    StubApiClient.backend = backend
    monkeypatch.setattr(api_client, "ApiClient", StubApiClient)
    monkeypatch.setattr(notifications, "is_configured", lambda: False)

    page = AppTest.from_file(str(PAGE))
    page.session_state["logged_in"] = True
    page.session_state["api_credentials"] = {
        "base_url": "http://stub.invalid",
        "username": "alice",
        "password": "secret",
    }
    page.run(timeout=60)
    assert not page.exception

    page.file_uploader[0].set_value(
        [("g1.fits", _fits_bytes("RAPAS A"), "application/fits")]
    ).run(timeout=60)
    band = page.selectbox(key="batch_filter_band")
    assert band.value == "RAPAS_G"
    assert any(
        "preselected from the FITS header" in item.value for item in page.caption
    )

    band.set_value("r (SDSS)").run(timeout=60)
    assert not page.exception
    assert page.selectbox(key="batch_filter_band").value == "r (SDSS)"
    # The caption describes the choice still in force, not the header band.
    assert not any(
        "preselected from the FITS header" in item.value for item in page.caption
    )

    # A plain rerun must not snap the choice back to the header band.
    page.run(timeout=60)
    assert not page.exception
    assert page.selectbox(key="batch_filter_band").value == "r (SDSS)"

    # A new upload set preselects its own band again.
    page.file_uploader[0].set_value(
        [("rp1.fits", _fits_bytes("RAPAS C"), "application/fits")]
    ).run(timeout=60)
    assert not page.exception
    assert page.selectbox(key="batch_filter_band").value == "RAPAS_GRP"
