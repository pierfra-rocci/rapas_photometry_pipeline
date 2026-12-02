"""FastAPI application exposing RAPAS backend services."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import json
import os
import secrets
import string
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from fastapi import (  # type: ignore[import]
    Depends,
    FastAPI,
    File,
    HTTPException,
    Response,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware  # type: ignore[import]
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from .batch_routes import router as batch_router
from .config import CORS_ALLOW_ORIGINS, MAX_UPLOAD_BYTES
from .database import Base, engine, get_db
from .models import FitsFile, FitsFileStatus, PasswordRecoveryCode, User
from .notifications import EmailDeliveryError, EmailNotConfigured, send_email
from .schemas import (
    ConfigResponse,
    ConfigUpdateRequest,
    FitsFileListResponse,
    FitsFileSummary,
    FitsUploadResponse,
    LoginRequest,
    LoginResponse,
    Message,
    RecoveryConfirmRequest,
    RecoveryRequest,
    RegisterRequest,
)
from .time_utils import utcnow
from .security import find_user_by_identifier, get_current_user
from .storage import build_storage_path
from .user_ids import initialize_user_id_reservations, reserve_user_id
from src.__version__ import version


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize application resources for the FastAPI lifespan."""
    Base.metadata.create_all(bind=engine)
    with engine.begin() as connection:
        initialize_user_id_reservations(connection)
    yield


app = FastAPI(title="RAPAS API", version="0.1.0", lifespan=lifespan)

app.include_router(batch_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _ensure_password_strength(password: str) -> None:
    """Validate minimal password complexity."""
    if len(password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters long.",
        )
    if not any(c.isupper() for c in password):
        raise HTTPException(
            status_code=400,
            detail="Password must contain an uppercase letter.",
        )
    if not any(c.islower() for c in password):
        raise HTTPException(
            status_code=400,
            detail="Password must contain a lowercase letter.",
        )
    if not any(c.isdigit() for c in password):
        raise HTTPException(
            status_code=400,
            detail="Password must contain a digit.",
        )


RECOVERY_CODE_LENGTH = 6
RECOVERY_CODE_LIFETIME_MINUTES = 15
RECOVERY_MAX_FAILED_ATTEMPTS = 5
MAX_CONFIG_BYTES = 256 * 1024

_recovery_failures: dict[str, tuple[int, datetime]] = {}
_recovery_lock = threading.Lock()


def _recovery_is_locked(email: str) -> bool:
    """Return True when too many wrong codes were submitted for *email*."""
    with _recovery_lock:
        entry = _recovery_failures.get(email)
        if entry is None:
            return False
        count, first_seen = entry
        window = timedelta(minutes=RECOVERY_CODE_LIFETIME_MINUTES)
        if utcnow() - first_seen > window:
            del _recovery_failures[email]
            return False
        return count >= RECOVERY_MAX_FAILED_ATTEMPTS


def _recovery_register_failure(email: str) -> None:
    with _recovery_lock:
        count, first_seen = _recovery_failures.get(email, (0, utcnow()))
        _recovery_failures[email] = (count + 1, first_seen)


def _recovery_reset(email: str) -> None:
    with _recovery_lock:
        _recovery_failures.pop(email, None)


def _normalize_email(email: str) -> str:
    """Return the canonical comparison form of an email address."""
    return email.strip().lower()


def _generate_recovery_code() -> str:
    """Return a numeric recovery token."""
    return "".join(secrets.choice(string.digits) for _ in range(RECOVERY_CODE_LENGTH))


def _cleanup_expired_codes(db: Session) -> None:
    """Remove codes that have passed their validity window."""
    cutoff = utcnow()
    db.query(PasswordRecoveryCode).filter(
        PasswordRecoveryCode.expires_at < cutoff
    ).delete(synchronize_session=False)


RECOVERY_EMAIL_SUBJECT = "Password Recovery Code"


def _send_recovery_email(to_email: str, code: str) -> None:
    """Dispatch the recovery code via SMTP, raising on failure.

    The SMTP transport lives in :mod:`api.notifications` so that the batch
    worker can send completion notices without importing this application.
    """
    try:
        send_email(
            to_email,
            RECOVERY_EMAIL_SUBJECT,
            f"Your recovery code is: {code}",
        )
    except EmailNotConfigured as exc:
        raise HTTPException(
            status_code=500,
            detail="Email service is not configured.",
        ) from exc
    except EmailDeliveryError as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to send recovery email.",
        ) from exc


@app.get("/health", response_model=Message)
def health() -> Message:
    """Simple health probe."""
    return Message(message="ok")


@app.post(
    "/api/register",
    response_model=Message,
    status_code=status.HTTP_201_CREATED,
)
def register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
) -> Message:
    """Register a new user account."""
    _ensure_password_strength(payload.password)

    username_exists = db.query(User).filter(User.username == payload.username).first()
    if username_exists:
        raise HTTPException(
            status_code=409,
            detail="Username already registered.",
        )

    email_exists = db.query(User).filter(User.email == payload.email).first()
    if email_exists:
        raise HTTPException(
            status_code=409,
            detail="Email already registered.",
        )

    hashed_pw = generate_password_hash(payload.password)
    try:
        user = User(
            id=reserve_user_id(db.connection()),
            username=payload.username,
            password=hashed_pw,
            email=payload.email,
        )
        db.add(user)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="Unable to register user.",
        ) from exc

    return Message(message="Registered successfully.")


@app.post("/api/login", response_model=LoginResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> LoginResponse:
    """Validate credentials for downstream HTTP Basic usage.

    The submitted identifier may be either the account username or the email
    address used at registration.
    """
    user = find_user_by_identifier(db, payload.username)
    if not user or not check_password_hash(user.password, payload.password):
        raise HTTPException(
            status_code=401,
            detail="Invalid username or password.",
        )
    print(
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] RPP v{version} - "
        f"User '{user.username}' logged in successfully (FastAPI backend)."
    )
    return LoginResponse(
        message="Logged in successfully.", username=user.username, user_id=user.id
    )


@app.post("/api/recovery/request", response_model=Message)
def recovery_request(
    payload: RecoveryRequest,
    db: Session = Depends(get_db),
) -> Message:
    """Initiate password recovery by emailing a numeric code."""
    generic_message = "If the email is registered, a recovery code has been sent."

    account_email = _normalize_email(payload.email)
    user = db.query(User).filter(func.lower(User.email) == account_email).first()
    if not user:
        # Do not reveal whether the email is registered.
        return Message(message=generic_message)

    _cleanup_expired_codes(db)
    db.query(PasswordRecoveryCode).filter(
        func.lower(PasswordRecoveryCode.email) == account_email
    ).delete(synchronize_session=False)

    code = _generate_recovery_code()
    hashed_code = generate_password_hash(code)
    expires_at = utcnow() + timedelta(minutes=RECOVERY_CODE_LIFETIME_MINUTES)

    record = PasswordRecoveryCode(
        email=user.email,
        code=hashed_code,
        expires_at=expires_at,
    )

    db.add(record)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to store recovery code.",
        ) from exc

    try:
        _send_recovery_email(user.email, code)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:  # pragma: no cover - unexpected mail failure
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Failed to send recovery email.",
        ) from exc

    db.commit()
    _recovery_reset(account_email)
    return Message(message=generic_message)


@app.post("/api/recovery/confirm", response_model=Message)
def recovery_confirm(
    payload: RecoveryConfirmRequest,
    db: Session = Depends(get_db),
) -> Message:
    """Validate the recovery code and update the password."""
    # Validate the password first so an unknown email cannot be told apart from
    # a known one by the returned error message.
    _ensure_password_strength(payload.new_password)

    account_email = _normalize_email(payload.email)
    user = db.query(User).filter(func.lower(User.email) == account_email).first()
    if not user:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired recovery code.",
        )

    if _recovery_is_locked(account_email):
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired recovery code.",
        )

    _cleanup_expired_codes(db)

    codes = (
        db.query(PasswordRecoveryCode)
        .filter(func.lower(PasswordRecoveryCode.email) == account_email)
        .all()
    )

    now = utcnow()
    valid_code = None
    for candidate in codes:
        if candidate.is_expired(now):
            continue
        if check_password_hash(candidate.code, payload.code):
            valid_code = candidate
            break

    if valid_code is None:
        _recovery_register_failure(account_email)
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired recovery code.",
        )

    user.password = generate_password_hash(payload.new_password)
    db.add(user)
    for stale in codes:
        db.delete(stale)

    try:
        db.commit()
    except Exception as exc:  # pragma: no cover
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to reset password.",
        ) from exc

    _recovery_reset(account_email)
    return Message(message="Password updated successfully.")


@app.get("/api/config", response_model=ConfigResponse)
def get_config(
    current_user: User = Depends(get_current_user),
) -> ConfigResponse:
    """Retrieve persisted configuration for the authenticated user."""
    if not current_user.config_json:
        return ConfigResponse(config=None)
    try:
        data = json.loads(current_user.config_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail="Stored configuration is invalid JSON.",
        ) from exc
    if isinstance(data, dict):
        data.pop("observatory_data", None)
    return ConfigResponse(config=data)


@app.post("/api/config", response_model=Message)
def save_config(
    payload: ConfigUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Message:
    """Persist configuration blob for the authenticated user."""
    config = payload.config.copy()
    config.pop("observatory_data", None)
    serialized = json.dumps(config)
    if len(serialized.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Configuration is too large.",
        )
    current_user.config_json = serialized
    db.add(current_user)
    db.commit()
    return Message(message="Config saved.")


async def _write_temp_file(upload: UploadFile) -> tuple[Path, str, int]:
    """Stream upload contents to a temp file while computing SHA256."""
    sha = hashlib.sha256()
    size = 0
    too_large = False
    from . import storage as _storage

    tmp_dir = _storage.FITS_STORAGE_ROOT
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        delete=False, dir=tmp_dir, prefix=".upload_"
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                tmp.write(chunk)
                sha.update(chunk)
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    too_large = True
                    break
        finally:
            await upload.close()
    if too_large:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Uploaded file exceeds the maximum allowed size.",
        )
    if size == 0:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    return tmp_path, sha.hexdigest(), size


def _upload_response(
    record: FitsFile, *, duplicate: bool = False
) -> FitsUploadResponse:
    """Serialise a stored FITS record for the upload route."""
    return FitsUploadResponse(
        id=record.id,
        original_filename=record.original_filename,
        stored_relpath=record.stored_relpath,
        sha256=record.sha256,
        size_bytes=record.size_bytes,
        status=record.status,
        upload_completed_at=record.upload_completed_at,
        duplicate=duplicate,
    )


def _find_fits_by_hash(db: Session, user_id: int, sha_hex: str) -> "FitsFile | None":
    """Return the user's stored record for these exact bytes, if any."""
    return (
        db.query(FitsFile)
        .filter(FitsFile.user_id == user_id, FitsFile.sha256 == sha_hex)
        .first()
    )


@app.post(
    "/api/upload/fits",
    response_model=FitsUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_fits(
    response: Response,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FitsUploadResponse:
    """Persist a FITS upload to disk and store metadata.

    Uploading the same bytes twice is not an error: the existing record is
    returned with ``200`` and ``duplicate=true``. A batch submission re-sends
    files after a network failure, and a client that has to special-case a
    ``409`` would either abort the batch or upload a second copy.
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="Filename is required.")

    tmp_path, sha_hex, size_bytes = await _write_temp_file(file)

    existing = _find_fits_by_hash(db, current_user.id, sha_hex)
    if existing is not None:
        # Nothing to store: the exact bytes are already on disk for this user.
        tmp_path.unlink(missing_ok=True)
        response.status_code = status.HTTP_200_OK
        return _upload_response(existing, duplicate=True)

    started_at = datetime.now(timezone.utc)

    final_path, rel_path = build_storage_path(current_user.id, file.filename)

    try:
        os.replace(tmp_path, final_path)
    except Exception as exc:  # pragma: no cover - unexpected filesystem error
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to store uploaded file.",
        ) from exc

    completed_at = datetime.now(timezone.utc)

    fits_record = FitsFile(
        user_id=current_user.id,
        original_filename=file.filename,
        stored_relpath=rel_path,
        sha256=sha_hex,
        size_bytes=size_bytes,
        status=FitsFileStatus.STORED,
        upload_started_at=started_at,
        upload_completed_at=completed_at,
    )

    db.add(fits_record)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # Clean up stored file to keep disk in sync with DB
        final_path.unlink(missing_ok=True)
        # Two concurrent uploads of the same bytes race past the check above;
        # the loser adopts the winner's record instead of failing the batch.
        existing = _find_fits_by_hash(db, current_user.id, sha_hex)
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return _upload_response(existing, duplicate=True)
        raise HTTPException(
            status_code=409,
            detail="A file with the same hash already exists.",
        ) from exc

    db.refresh(fits_record)
    return _upload_response(fits_record)


@app.get("/api/fits", response_model=FitsFileListResponse)
def list_fits_files(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FitsFileListResponse:
    """Return all FITS files belonging to the authenticated user."""
    records = (
        db.query(FitsFile)
        .filter(FitsFile.user_id == current_user.id)
        .order_by(FitsFile.upload_completed_at.desc())
        .all()
    )
    summaries = [
        FitsFileSummary.model_validate(rec, from_attributes=True) for rec in records
    ]
    return FitsFileListResponse(files=summaries)
