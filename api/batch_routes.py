"""Batch queue routes: submit, monitor and collect queued analyses.

Kept in its own module so ``api/main.py`` keeps its account routes readable.
Every route is authenticated with the same ``get_current_user`` dependency and
filters by ``user_id``; another account's ids answer ``404`` rather than
revealing that they exist.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status  # type: ignore[import]
from fastapi.responses import FileResponse  # type: ignore[import]
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from . import storage as api_storage
from .config import MAX_QUEUED_JOBS_PER_USER, RESULTS_ROOT
from .database import get_db
from .models import (
    AnalysisBatch,
    AnalysisJob,
    FitsFile,
    JobEvent,
    JobStatus,
    User,
    ZipArchive,
)
from .schemas import (
    BatchCancelResponse,
    BatchDetail,
    BatchJobSummary,
    BatchListResponse,
    BatchSubmitRequest,
    BatchSubmitResponse,
    BatchSummary,
    JobCancelResponse,
    JobDetail,
    JobEventSummary,
    JobRetryResponse,
    QueueStats,
    ZipArchiveListResponse,
    ZipArchiveSummary,
)
from .security import get_current_user

router = APIRouter()

# Re-exported from ``api.config`` so the ceiling is deployment-configurable
# (``RPP_MAX_QUEUED_JOBS_PER_USER``, default 50); tests rebind this name.
JOB_EVENT_TAIL = 50

# Calibration bands a FILTER header may select on its own: the bands the batch
# page offers. They are resolved through the same table as the interactive
# page, so one image gets the same band whichever way it is submitted; a
# header naming a system this list cannot calibrate keeps the client's band.
HEADER_CALIBRATION_BANDS = frozenset(
    {
        "phot_g_mean_mag",
        "phot_bp_mean_mag",
        "phot_rp_mean_mag",
        "r_jkc_mag",
        "rmag",
    }
)


def _header_calibration_band(record: FitsFile) -> Optional[str]:
    """Return the calibration band named by an image's FILTER header, if any.

    Only consulted when the client leaves ``filter_band`` out of a submission:
    one batch often mixes ``RAPAS_A`` (g) and ``RAPAS_C`` (RP) frames, and the
    header already says which band each image was taken in. Unreadable headers,
    and filters this list cannot calibrate, return ``None`` so the submitted
    default applies.
    """
    from astropy.io import fits

    from src.tools_pipeline import calibration_band_from_header

    path = Path(api_storage.FITS_STORAGE_ROOT, record.stored_relpath)
    try:
        header = fits.getheader(path)
    except Exception:
        return None
    band = calibration_band_from_header(header)
    return band if band in HEADER_CALIBRATION_BANDS else None


def _batch_job_summary(job: AnalysisJob) -> BatchJobSummary:
    """Serialise one queued/running/finished job for the monitor table."""
    return BatchJobSummary(
        id=job.id,
        batch_id=job.batch_id,
        fits_file_id=job.fits_file_id,
        original_filename=(
            job.fits_file.original_filename if job.fits_file is not None else ""
        ),
        status=job.status,
        progress=job.progress,
        current_step=job.current_step,
        error_message=job.error_message,
        archive_id=job.archive_id,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


def _batch_summary(batch: AnalysisBatch) -> BatchSummary:
    """Aggregate a batch's job rows into the counters the page renders."""
    jobs = sorted(batch.jobs, key=lambda job: job.id)
    counts = {state: 0 for state in JobStatus}
    for job in jobs:
        counts[job.status] += 1

    if counts[JobStatus.RUNNING]:
        state = "running"
    elif counts[JobStatus.QUEUED]:
        state = "queued"
    else:
        state = "finished"

    progress = round(sum(job.progress for job in jobs) / len(jobs)) if jobs else 0

    return BatchSummary(
        id=batch.id,
        label=batch.label,
        notify_email=batch.notify_email,
        job_count=batch.job_count,
        created_at=batch.created_at,
        finished_at=batch.finished_at,
        notified_at=batch.notified_at,
        status=state,
        queued=counts[JobStatus.QUEUED],
        running=counts[JobStatus.RUNNING],
        succeeded=counts[JobStatus.SUCCEEDED],
        failed=counts[JobStatus.FAILED],
        cancelled=counts[JobStatus.CANCELLED],
        progress=int(progress),
    )


def _cancel_queued_jobs(
    db: Session, job_ids: list[int], *, username: str
) -> list[int]:
    """Flip still-queued jobs to ``CANCELLED`` and return the ones that flipped.

    The status check is part of the ``UPDATE``, not a prior read: the worker
    claims with ``WHERE id = ? AND status = 'QUEUED'`` while SQLite serialises
    writers, so either this update sees ``QUEUED`` and wins, or the claim does
    and this matches nothing. Assigning ``job.status`` on the ORM object would
    let a cancel overwrite a job that started in between.
    """
    now = datetime.now(timezone.utc)
    cancelled: list[int] = []
    for job_id in job_ids:
        updated = (
            db.query(AnalysisJob)
            .filter(
                AnalysisJob.id == job_id,
                AnalysisJob.status == JobStatus.QUEUED,
            )
            .update(
                {
                    AnalysisJob.status: JobStatus.CANCELLED,
                    AnalysisJob.current_step: "cancelled",
                    AnalysisJob.completed_at: now,
                    AnalysisJob.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        if not updated:
            continue
        cancelled.append(int(job_id))
        db.add(
            JobEvent(
                job_id=int(job_id),
                event_type="cancelled",
                message=f"Cancelled by {username}.",
            )
        )
    return cancelled


# Only a finished image is retryable. A ``QUEUED`` one is already waiting and a
# ``RUNNING`` one belongs to the worker; ``SUCCEEDED`` needs a new submission.
RETRYABLE_STATUSES = (JobStatus.FAILED, JobStatus.CANCELLED)


def _retry_terminal_job(db: Session, job: AnalysisJob, *, username: str) -> bool:
    """Put a failed or cancelled job back in the queue, reusing its parameters.

    The ``status`` condition lives in the ``UPDATE`` for the same reason it does
    in :func:`_cancel_queued_jobs`: a second retry in flight must match nothing
    rather than reset the row twice. ``attempt_count`` restarts at zero, because
    the worker's limit exists to stop a crash loop, not a deliberate retry.

    Reopening the batch is what lets the worker's sweep close and announce it
    again: ``maybe_notify_batch`` only stamps ``finished_at`` when a batch is
    still unannounced, so leaving ``notified_at`` set would leave the batch
    half-finished with no summary.
    """
    batch_id = job.batch_id
    now = datetime.now(timezone.utc)
    updated = (
        db.query(AnalysisJob)
        .filter(
            AnalysisJob.id == job.id,
            AnalysisJob.status.in_(RETRYABLE_STATUSES),
        )
        .update(
            {
                AnalysisJob.status: JobStatus.QUEUED,
                AnalysisJob.progress: 0,
                AnalysisJob.current_step: "retrying",
                AnalysisJob.worker_id: None,
                AnalysisJob.attempt_count: 0,
                AnalysisJob.result_relpath: None,
                AnalysisJob.archive_id: None,
                AnalysisJob.error_message: None,
                AnalysisJob.started_at: None,
                AnalysisJob.heartbeat_at: None,
                AnalysisJob.completed_at: None,
                AnalysisJob.notified_at: None,
                AnalysisJob.updated_at: now,
            },
            synchronize_session=False,
        )
    )
    if not updated:
        return False

    db.add(
        JobEvent(
            job_id=job.id,
            event_type="retried",
            message=f"Retried by {username}.",
        )
    )
    if batch_id is not None:
        db.query(AnalysisBatch).filter(AnalysisBatch.id == batch_id).update(
            {
                AnalysisBatch.finished_at: None,
                AnalysisBatch.notified_at: None,
            },
            synchronize_session=False,
        )
    return True


def _load_batch(db: Session, user_id: int, batch_id: int) -> AnalysisBatch:
    """Return the caller's batch or raise 404 (never reveal another user's id)."""
    batch = (
        db.query(AnalysisBatch)
        .options(selectinload(AnalysisBatch.jobs))
        .filter(AnalysisBatch.id == batch_id, AnalysisBatch.user_id == user_id)
        .first()
    )
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found.")
    return batch


@router.post(
    "/api/batches",
    response_model=BatchSubmitResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_batch(
    payload: BatchSubmitRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchSubmitResponse:
    """Queue one analysis job per requested FITS image.

    Validation happens before anything is written: unknown ids, two images
    whose base filename collides (``save_fits_with_wcs`` would overwrite one),
    invalid parameters and an over-full queue all answer with an error and
    queue nothing.
    """
    from src.analysis_service import AnalysisParameters
    from src.utils import get_base_filename

    # A submission that names no band lets each image's FILTER header choose
    # one; an explicit band is applied to the whole batch as before.
    band_from_header = "filter_band" not in payload.parameters

    try:
        parameters = AnalysisParameters(**payload.parameters)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'parameters'}: "
            f"{error['msg']}"
            for error in exc.errors()
        )
        raise HTTPException(status_code=422, detail=details) from exc

    ordered_ids = list(dict.fromkeys(payload.fits_ids))
    records = (
        db.query(FitsFile)
        .filter(FitsFile.user_id == current_user.id, FitsFile.id.in_(ordered_ids))
        .all()
    )
    by_id = {record.id: record for record in records}
    missing = [fits_id for fits_id in ordered_ids if fits_id not in by_id]
    if missing:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown FITS id(s) for this account: {missing}",
        )

    # save_fits_with_wcs() writes <base>_wcs.fits and overwrites a same-named
    # file within the same month, so a batch must not contain two of them.
    seen_bases: dict[str, str] = {}
    for fits_id in ordered_ids:
        record = by_id[fits_id]
        base = get_base_filename(SimpleNamespace(name=record.original_filename))
        if base in seen_bases:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Two images in this batch share the base filename "
                    f"'{base}' ({seen_bases[base]!r} and "
                    f"{record.original_filename!r}); rename one of them."
                ),
            )
        seen_bases[base] = record.original_filename

    queued_before = (
        db.query(func.count(AnalysisJob.id))
        .filter(
            AnalysisJob.user_id == current_user.id,
            AnalysisJob.status == JobStatus.QUEUED,
        )
        .scalar()
        or 0
    )
    if queued_before + len(ordered_ids) > MAX_QUEUED_JOBS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Queue limit reached: {queued_before} image(s) already waiting "
                f"and at most {MAX_QUEUED_JOBS_PER_USER} may be queued at once."
            ),
        )

    batch = AnalysisBatch(
        user_id=current_user.id,
        label=payload.label,
        notify_email=payload.notify,
        job_count=len(ordered_ids),
    )
    db.add(batch)
    try:
        db.flush()
        job_ids = []
        serialized = parameters.model_dump_json()
        for fits_id in ordered_ids:
            job_parameters = serialized
            if band_from_header:
                header_band = _header_calibration_band(by_id[fits_id])
                if header_band and header_band != parameters.filter_band:
                    job_parameters = parameters.model_copy(
                        update={"filter_band": header_band}
                    ).model_dump_json()
            job = AnalysisJob(
                user_id=current_user.id,
                fits_file_id=fits_id,
                batch_id=batch.id,
                parameters_json=job_parameters,
            )
            db.add(job)
            db.flush()
            db.add(
                JobEvent(
                    job_id=job.id,
                    event_type="queued",
                    message=f"Queued in batch {batch.id}.",
                )
            )
            job_ids.append(job.id)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return BatchSubmitResponse(
        batch_id=batch.id,
        job_ids=job_ids,
        queued=len(job_ids),
        queue_position=int(queued_before) + 1,
    )


@router.get("/api/batches", response_model=BatchListResponse)
def list_batches(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchListResponse:
    """Return the caller's batches, newest first."""
    batches = (
        db.query(AnalysisBatch)
        .options(selectinload(AnalysisBatch.jobs))
        .filter(AnalysisBatch.user_id == current_user.id)
        .order_by(AnalysisBatch.created_at.desc(), AnalysisBatch.id.desc())
        .limit(50)
        .all()
    )
    return BatchListResponse(batches=[_batch_summary(batch) for batch in batches])


@router.get("/api/batches/{batch_id}", response_model=BatchDetail)
def get_batch(
    batch_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchDetail:
    """Return one batch with per-image state."""
    batch = _load_batch(db, current_user.id, batch_id)
    summary = _batch_summary(batch)
    jobs = [
        _batch_job_summary(job) for job in sorted(batch.jobs, key=lambda j: j.id)
    ]
    return BatchDetail(**summary.model_dump(), jobs=jobs)


@router.post("/api/batches/{batch_id}/cancel", response_model=BatchCancelResponse)
def cancel_batch(
    batch_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> BatchCancelResponse:
    """Cancel every image of a batch that has not started yet.

    A ``RUNNING`` image is left alone: the worker owns it, and interrupting the
    pipeline midway leaves nothing usable. The batch is not closed here — the
    worker's notification sweep stamps ``finished_at`` and sends the summary,
    exactly as it does for a batch that ended on its own.
    """
    batch = _load_batch(db, current_user.id, batch_id)
    queued = [job for job in batch.jobs if job.status == JobStatus.QUEUED]
    if not queued:
        raise HTTPException(
            status_code=409,
            detail=(
                "No queued image to cancel: every image has already started "
                "or finished."
            ),
        )

    cancelled = _cancel_queued_jobs(
        db, [job.id for job in queued], username=current_user.username
    )
    if not cancelled:
        # Every listed image was claimed between the read and the update.
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="No queued image to cancel: the worker claimed them first.",
        )
    db.commit()
    db.refresh(batch)
    return BatchCancelResponse(
        batch_id=batch.id,
        cancelled=len(cancelled),
        status=_batch_summary(batch).status,
    )


@router.get("/api/jobs/{job_id}", response_model=JobDetail)
def get_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobDetail:
    """Return one job, its parameters and the tail of its audit trail."""
    job = (
        db.query(AnalysisJob)
        .filter(AnalysisJob.id == job_id, AnalysisJob.user_id == current_user.id)
        .first()
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")

    events = (
        db.query(JobEvent)
        .filter(JobEvent.job_id == job.id)
        .order_by(JobEvent.id.desc())
        .limit(JOB_EVENT_TAIL)
        .all()
    )
    parameters = None
    if job.parameters_json:
        try:
            parsed = json.loads(job.parameters_json)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            parameters = parsed

    base = _batch_job_summary(job)
    return JobDetail(
        **base.model_dump(),
        attempt_count=job.attempt_count,
        parameters=parameters,
        events=[
            JobEventSummary.model_validate(event, from_attributes=True)
            for event in reversed(events)
        ],
    )


@router.post("/api/jobs/{job_id}/cancel", response_model=JobCancelResponse)
def cancel_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobCancelResponse:
    """Cancel one image that is still waiting in the queue.

    Whatever the batch does next (other images finishing, the rest being
    cancelled), the worker's notification sweep closes the batch and sends the
    one summary, with ``Cancelled: n`` in the body when it applies.
    """
    job = (
        db.query(AnalysisJob)
        .filter(AnalysisJob.id == job_id, AnalysisJob.user_id == current_user.id)
        .first()
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job.status != JobStatus.QUEUED:
        raise HTTPException(
            status_code=409,
            detail=(
                "Only a queued image can be cancelled; this one is "
                f"{job.status.value}."
            ),
        )

    if not _cancel_queued_jobs(db, [job.id], username=current_user.username):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="The worker claimed this image before the cancel landed.",
        )
    db.commit()
    return JobCancelResponse(
        job_id=job.id, cancelled=1, status=JobStatus.CANCELLED.value
    )


@router.post("/api/jobs/{job_id}/retry", response_model=JobRetryResponse)
def retry_job(
    job_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> JobRetryResponse:
    """Queue a failed or cancelled image again with its stored parameters.

    The row is reused rather than duplicated: ``job_count``, the batch counters
    and the event trail all describe the same image, so a retry is the same
    job with a fresh attempt budget, not a new submission. The worker claims it
    like any queued job, and the closing sweep announces the reopened batch
    once it ends.
    """
    job = (
        db.query(AnalysisJob)
        .filter(AnalysisJob.id == job_id, AnalysisJob.user_id == current_user.id)
        .first()
    )
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job.status not in RETRYABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=(
                "Only a failed or cancelled image can be retried; this one is "
                f"{job.status.value}."
            ),
        )

    queued = (
        db.query(func.count(AnalysisJob.id))
        .filter(
            AnalysisJob.user_id == current_user.id,
            AnalysisJob.status == JobStatus.QUEUED,
        )
        .scalar()
        or 0
    )
    if queued >= MAX_QUEUED_JOBS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Queue limit reached: {queued} image(s) already waiting and "
                f"at most {MAX_QUEUED_JOBS_PER_USER} may be queued at once."
            ),
        )

    batch_id = job.batch_id
    if not _retry_terminal_job(db, job, username=current_user.username):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="That image changed state before the retry landed.",
        )
    db.commit()
    return JobRetryResponse(
        job_id=job_id, batch_id=batch_id, status=JobStatus.QUEUED.value
    )


def _db_timestamp(value: Any) -> Optional[datetime]:
    """Parse a timestamp the way the queue stores it.

    The worker writes ``YYYY-MM-DD HH:MM:SS`` strings and the ORM writes the
    same format with microseconds, so queries normalise with ``strftime`` and
    this reads the result back.
    """
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _age_seconds(stamp: Optional[datetime], now: datetime) -> Optional[int]:
    """Whole seconds since *stamp*, never negative (clock skew, rounding).

    SQLite returns timestamps without a timezone, so a value read back from the
    database is attached to UTC before it is subtracted from an aware ``now``.
    """
    if stamp is None:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0, int((now - stamp).total_seconds()))


@router.get("/api/queue/stats", response_model=QueueStats)
def queue_stats(
    _current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> QueueStats:
    """Aggregate queue state, for health checks and dashboards.

    The route is authenticated but the answer is deployment-wide by design: it
    carries no account id, filename or batch label, so one account cannot learn
    what another is analysing. Per-account detail stays on the batch routes,
    which filter by ``user_id``.
    """
    counts: dict[str, int] = {job_status.name: 0 for job_status in JobStatus}
    for job_status, total in (
        db.query(AnalysisJob.status, func.count(AnalysisJob.id))
        .group_by(AnalysisJob.status)
        .all()
    ):
        counts[getattr(job_status, "name", str(job_status))] = int(total)

    oldest_queued_text = (
        db.query(
            func.min(func.strftime("%Y-%m-%d %H:%M:%S", AnalysisJob.created_at))
        )
        .filter(AnalysisJob.status == JobStatus.QUEUED)
        .scalar()
    )
    last_heartbeat_text = (
        db.query(
            func.max(func.strftime("%Y-%m-%d %H:%M:%S", AnalysisJob.heartbeat_at))
        )
        .filter(AnalysisJob.status == JobStatus.RUNNING)
        .scalar()
    )

    # A batch whose jobs are all terminal but which was never closed: the
    # notification sweep that stamps ``finished_at`` has not run yet.
    still_active = (
        db.query(AnalysisJob.id)
        .filter(
            AnalysisJob.batch_id == AnalysisBatch.id,
            AnalysisJob.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
        )
        .exists()
    )
    awaiting_notification = (
        db.query(func.count(AnalysisBatch.id))
        .filter(AnalysisBatch.notified_at.is_(None), ~still_active)
        .scalar()
    )

    now = datetime.now(timezone.utc)
    oldest_queued_at = _db_timestamp(oldest_queued_text)
    last_heartbeat_at = _db_timestamp(last_heartbeat_text)
    return QueueStats(
        queued=counts.get("QUEUED", 0),
        running=counts.get("RUNNING", 0),
        succeeded=counts.get("SUCCEEDED", 0),
        failed=counts.get("FAILED", 0),
        cancelled=counts.get("CANCELLED", 0),
        total_jobs=sum(counts.values()),
        oldest_queued_at=oldest_queued_at,
        oldest_queued_age_seconds=_age_seconds(oldest_queued_at, now),
        last_heartbeat_at=last_heartbeat_at,
        last_heartbeat_age_seconds=_age_seconds(last_heartbeat_at, now),
        batches_awaiting_notification=int(awaiting_notification or 0),
    )


@router.get("/api/archives", response_model=ZipArchiveListResponse)
def list_archives(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ZipArchiveListResponse:
    """Return the caller's result archives, newest first."""
    records = (
        db.query(ZipArchive)
        .filter(ZipArchive.user_id == current_user.id)
        .order_by(ZipArchive.created_at.desc(), ZipArchive.id.desc())
        .limit(200)
        .all()
    )
    return ZipArchiveListResponse(
        archives=[
            ZipArchiveSummary.model_validate(record, from_attributes=True)
            for record in records
        ]
    )


def _resolve_archive_path(stored_relpath: str) -> Path:
    """Resolve a stored archive path inside RESULTS_ROOT or raise 404.

    ``zip_archives.stored_relpath`` holds an absolute path today because the
    interactive page passes ``zip_path`` straight from its archive directory.
    Both forms are accepted, but anything that escapes the results root is
    refused rather than served.
    """
    root = Path(RESULTS_ROOT).resolve()
    candidate = Path(stored_relpath)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        candidate = candidate.resolve()
    except OSError as exc:  # pragma: no cover - malformed path
        raise HTTPException(status_code=404, detail="Archive not found.") from exc

    if candidate != root and root not in candidate.parents:
        # Do not disclose that the path exists but is outside the root.
        raise HTTPException(status_code=404, detail="Archive not found.")
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Archive not found.")
    return candidate


@router.get("/api/archives/{archive_id}/download")
def download_archive(
    archive_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Stream one of the caller's result archives."""
    record = (
        db.query(ZipArchive)
        .filter(
            ZipArchive.id == archive_id,
            ZipArchive.user_id == current_user.id,
        )
        .first()
    )
    if record is None:
        raise HTTPException(status_code=404, detail="Archive not found.")

    path = _resolve_archive_path(record.stored_relpath)
    return FileResponse(
        path,
        media_type="application/zip",
        filename=record.archive_filename,
    )
