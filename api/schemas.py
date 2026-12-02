"""Pydantic models for FastAPI requests and responses."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from .models import FitsFileStatus, JobStatus


class Message(BaseModel):
    """Generic response message payload."""

    message: str


class LoginResponse(Message):
    """Login response carrying the canonical account identity."""

    username: Optional[str] = None
    user_id: int


class RegisterRequest(BaseModel):
    """Registration payload."""

    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=8, max_length=256)
    email: EmailStr


class LoginRequest(BaseModel):
    """Login payload."""

    username: str
    password: str


class RecoveryRequest(BaseModel):
    """Initiate password recovery for a user."""

    email: EmailStr


class RecoveryConfirmRequest(BaseModel):
    """Confirm password reset with a code."""

    email: EmailStr
    code: str = Field(min_length=1, max_length=64)
    new_password: str = Field(min_length=8, max_length=256)


class ConfigResponse(BaseModel):
    """User configuration blob."""

    config: Optional[Dict[str, Any]] = None


class ConfigUpdateRequest(BaseModel):
    """Persisted configuration wrapper."""

    config: Dict[str, Any]


class FitsFileSummary(BaseModel):
    """Metadata describing a stored FITS asset."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    original_filename: str
    stored_relpath: str
    sha256: str
    size_bytes: int
    status: FitsFileStatus
    upload_completed_at: Optional[datetime]


class FitsUploadResponse(BaseModel):
    """Response returned after a FITS upload.

    ``duplicate`` is true when the same bytes were already stored for this
    user: the response then describes the existing record and the route answers
    ``200`` instead of ``201``. A batch uploader can attach to ``id`` either
    way, which is what makes re-submitting an unchanged file harmless.
    """

    id: int
    original_filename: str
    stored_relpath: str
    sha256: str
    size_bytes: int
    status: FitsFileStatus
    upload_completed_at: Optional[datetime]
    duplicate: bool = False


class FitsFileListResponse(BaseModel):
    """List of FITS files for the current user."""

    files: List[FitsFileSummary] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# WCS FITS Files and ZIP Archives Tracking Schemas (v1.6.0)
# ---------------------------------------------------------------------------


class WcsFitsFileSummary(BaseModel):
    """Metadata describing a WCS-solved FITS file."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    original_filename: str
    stored_filename: str
    has_wcs: bool
    created_at: datetime


class ZipArchiveSummary(BaseModel):
    """Metadata describing a result ZIP archive."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    archive_filename: str
    stored_relpath: str
    created_at: datetime


class WcsFitsFileWithZips(WcsFitsFileSummary):
    """WCS FITS file with its associated ZIP archives."""

    zip_archives: List[ZipArchiveSummary] = Field(default_factory=list)


class ZipArchiveWithFits(ZipArchiveSummary):
    """ZIP archive with its associated FITS files."""

    fits_files: List[WcsFitsFileSummary] = Field(default_factory=list)


class WcsFitsFileListResponse(BaseModel):
    """List of WCS FITS files for the current user."""

    files: List[WcsFitsFileSummary] = Field(default_factory=list)


class ZipArchiveListResponse(BaseModel):
    """List of ZIP archives for the current user."""

    archives: List[ZipArchiveSummary] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Batch queue schemas
# ---------------------------------------------------------------------------


class BatchSubmitRequest(BaseModel):
    """Submit one queued analysis job per FITS id.

    ``parameters`` is the same flat mapping the interactive sidebar keeps in
    ``st.session_state.analysis_parameters``; the route validates it against
    :class:`src.analysis_service.AnalysisParameters` before queueing anything.
    """

    fits_ids: List[int] = Field(min_length=1, max_length=100)
    parameters: Dict[str, Any] = Field(default_factory=dict)
    label: Optional[str] = Field(default=None, max_length=255)
    notify: bool = True


class BatchSubmitResponse(BaseModel):
    """Identifiers created by :class:`BatchSubmitRequest`."""

    batch_id: int
    job_ids: List[int] = Field(default_factory=list)
    queued: int
    queue_position: int


class BatchJobSummary(BaseModel):
    """One image's state inside a batch."""

    id: int
    batch_id: Optional[int]
    fits_file_id: int
    original_filename: str
    status: JobStatus
    progress: int
    current_step: Optional[str]
    error_message: Optional[str]
    archive_id: Optional[int]
    started_at: Optional[datetime]
    completed_at: Optional[datetime]


class BatchSummary(BaseModel):
    """Batch-level counters used by the monitor table."""

    id: int
    label: Optional[str]
    notify_email: bool
    job_count: int
    created_at: datetime
    finished_at: Optional[datetime]
    notified_at: Optional[datetime]
    status: str
    queued: int
    running: int
    succeeded: int
    failed: int
    cancelled: int
    progress: int


class BatchDetail(BatchSummary):
    """Batch counters plus one row per image."""

    jobs: List[BatchJobSummary] = Field(default_factory=list)


class BatchListResponse(BaseModel):
    """The caller's batches, newest first."""

    batches: List[BatchSummary] = Field(default_factory=list)


class JobEventSummary(BaseModel):
    """One audit-trail entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    event_type: str
    message: Optional[str]
    created_at: datetime


class JobDetail(BatchJobSummary):
    """Single job with its parameters and the tail of its events."""

    attempt_count: int
    parameters: Optional[Dict[str, Any]] = None
    events: List[JobEventSummary] = Field(default_factory=list)


class QueueStats(BaseModel):
    """Deployment-wide queue depth, without account or filename detail.

    A health check reads this instead of opening the SQLite file: a growing
    ``queued`` count together with a stale ``last_heartbeat_age_seconds`` means
    the worker is not draining, and a non-zero
    ``batches_awaiting_notification`` means a finished batch is still waiting
    for its closing sweep.
    """

    queued: int
    running: int
    succeeded: int
    failed: int
    cancelled: int
    total_jobs: int
    oldest_queued_at: Optional[datetime]
    oldest_queued_age_seconds: Optional[int]
    last_heartbeat_at: Optional[datetime]
    last_heartbeat_age_seconds: Optional[int]
    batches_awaiting_notification: int


class BatchCancelResponse(BaseModel):
    """How many not-yet-started images a batch cancel stopped."""

    batch_id: int
    cancelled: int
    status: str


class JobCancelResponse(BaseModel):
    """Outcome of cancelling one queued image."""

    job_id: int
    cancelled: int
    status: str


class JobRetryResponse(BaseModel):
    """Outcome of putting a failed or cancelled image back in the queue."""

    job_id: int
    batch_id: Optional[int]
    status: str
