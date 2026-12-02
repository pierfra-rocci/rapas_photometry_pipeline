"""``POST /api/upload/fits`` must be safe to repeat.

A batch submission re-sends files after a network failure or a page reload.
Before this change the second upload of identical bytes answered ``409`` with no
id, so the caller could neither attach the image to a batch nor tell "already
there" apart from "rejected". These tests pin the contract: identical bytes are
a ``200`` describing the existing record, and nothing extra is written to disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from api import main as api_main
from api import storage as api_storage
from api.database import Base, get_db
from api.main import app

PASSWORD = "OldPass123"
IMAGE = b"SIMPLE FITS BYTES FOR THE IDEMPOTENCY TEST"


@pytest.fixture
def upload_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A test client with an isolated database and FITS storage root."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'upload.db'}",
        connect_args={"check_same_thread": False},
    )
    testing_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(api_main, "engine", engine)

    fits_root = tmp_path / "fits_root"
    fits_root.mkdir()
    monkeypatch.setattr(api_storage, "FITS_STORAGE_ROOT", fits_root)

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
            registered = client.post(
                "/api/register",
                json={"username": username, "password": PASSWORD, "email": email},
            )
            assert registered.status_code == 201
        yield client, fits_root, testing_session

    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def _upload(client: TestClient, user: str, name: str, payload: bytes):
    return client.post(
        "/api/upload/fits",
        files={"file": (name, payload, "application/fits")},
        auth=(user, PASSWORD),
    )


def _stored_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def test_first_upload_creates_a_record(upload_env: Any) -> None:
    client, root, _ = upload_env

    response = _upload(client, "alice", "science.fits", IMAGE)

    assert response.status_code == 201
    body = response.json()
    assert body["duplicate"] is False
    assert body["id"] > 0
    assert body["original_filename"] == "science.fits"
    assert body["size_bytes"] == len(IMAGE)
    assert len(_stored_files(root)) == 1


def test_repeated_upload_returns_the_existing_record(upload_env: Any) -> None:
    client, root, _ = upload_env

    first = _upload(client, "alice", "science.fits", IMAGE).json()
    second = _upload(client, "alice", "renamed.fits", IMAGE)

    assert second.status_code == 200, "a duplicate must not be reported as an error"
    body = second.json()
    assert body["duplicate"] is True
    assert body["id"] == first["id"]
    # The stored record is unchanged: the caller gets the canonical name back.
    assert body["original_filename"] == "science.fits"
    assert body["stored_relpath"] == first["stored_relpath"]
    assert len(_stored_files(root)) == 1, "the duplicate was written to disk again"


def test_different_bytes_create_a_second_record(upload_env: Any) -> None:
    client, root, _ = upload_env

    first = _upload(client, "alice", "science.fits", IMAGE).json()
    second = _upload(client, "alice", "science2.fits", IMAGE + b"2")

    assert second.status_code == 201
    assert second.json()["duplicate"] is False
    assert second.json()["id"] != first["id"]
    assert len(_stored_files(root)) == 2


def test_duplicates_are_scoped_to_one_account(upload_env: Any) -> None:
    """Another user's identical bytes must not be adopted."""
    client, root, _ = upload_env

    alice = _upload(client, "alice", "science.fits", IMAGE).json()
    bob = _upload(client, "bob", "science.fits", IMAGE)

    assert bob.status_code == 201
    assert bob.json()["duplicate"] is False
    assert bob.json()["id"] != alice["id"]
    assert len(_stored_files(root)) == 2


def test_duplicate_does_not_leave_a_temp_file_behind(upload_env: Any) -> None:
    """The hashed temp copy is removed, not promoted or abandoned."""
    client, root, _ = upload_env

    _upload(client, "alice", "science.fits", IMAGE)
    _upload(client, "alice", "science.fits", IMAGE)

    leftovers = [path.name for path in _stored_files(root) if ".upload_" in path.name]
    assert leftovers == []
