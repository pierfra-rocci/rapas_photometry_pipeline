"""Batch analysis page: upload several images, queue them, close the tab.

The interactive page in ``pages/app.py`` runs a photometry analysis inside the
browser session, so it stops when the tab closes. This page only *submits*:
each image is uploaded, one queued ``analysis_jobs`` row is created per image
by ``POST /api/batches``, and ``scripts/run_worker.py`` does the compute in a
separate process. One email reports the batch outcome.

The page never runs the pipeline itself, and it shares no session-state keys
with ``pages/app.py`` (all its widgets are ``batch_*``) so the interactive flow
is untouched.
"""

from __future__ import annotations

import io
from pathlib import PurePosixPath
from typing import Any, Dict, List

import pandas as pd
import streamlit as st

from api.notifications import is_configured as email_is_configured
from pages.api_client import ApiClient, ApiError
from src.analysis_service import AnalysisParameters
from src.tools_app import initialize_session_state
from src.tools_pipeline import GAIA_BANDS

# The batch page offers the same bands as the interactive page, labels included,
# so a V, B or SDSS i frame preselects its own band instead of leaving the batch
# to be calibrated in whatever band was selected before.
FILTER_OPTIONS = {label: field for label, field in GAIA_BANDS}

initialize_session_state()

if not st.session_state.get("logged_in"):
    st.warning("You must log in to access this page.")
    try:
        st.switch_page("pages/login.py")
    except Exception:
        st.warning(
            "Automatic redirect is not available in this launch mode. "
            "Open the login page directly."
        )
    st.stop()

credentials = st.session_state.get("api_credentials")
if not credentials:
    st.error(
        "Batch analysis needs the FastAPI backend. Log in again while the API "
        "is reachable."
    )
    st.stop()

client = ApiClient(credentials.get("base_url"))
username = credentials["username"]
password = credentials["password"]


def _base_name(filename: str) -> str:
    """Base filename without extension, mirroring ``get_base_filename``."""
    return PurePosixPath(filename).stem


def _file_summaries(files: List[Any]) -> Dict[str, Dict[str, str]]:
    """Read FILTER/INSTRUME once per uploaded file set.

    Reading a FITS header means transferring the whole upload through the
    script, so the result is cached under the (name, size) key and recomputed
    only when the selection changes.
    """
    from astropy.io import fits

    summaries: Dict[str, Dict[str, str]] = {}
    for uploaded in files:
        info = {"FILTER": "", "INSTRUME": ""}
        try:
            with fits.open(io.BytesIO(uploaded.getvalue()), memmap=False) as hdul:
                header = hdul[0].header
                for key in info:
                    value = header.get(key)
                    if value is not None:
                        info[key] = str(value)
        except Exception:
            info["FILTER"] = "unreadable"
        summaries[uploaded.name] = info
    return summaries


def _offerable_band(filter_value: str) -> str | None:
    """Map a FILTER header value to one of the bands this page offers.

    The header is resolved through the same table as the interactive page, so
    a given image preselects the same band on both: ``RAPAS A``/``RAPAS C``,
    ``R``/``Cousins R`` and the SDSS spellings all land on their own system.
    A filter this menu cannot calibrate returns None and leaves the choice to
    the user.
    """
    if not filter_value or filter_value == "unreadable":
        return None

    from src.tools_pipeline import calibration_band_from_header

    band = calibration_band_from_header({"FILTER": filter_value})
    return band if band in FILTER_OPTIONS.values() else None


def _band_label(band: str | None) -> str:
    """Menu label of a calibration band field."""
    for label, field in FILTER_OPTIONS.items():
        if field == band:
            return label
    return str(band) if band else "Unknown"


st.title("Batch Analysis")
st.caption(
    "Upload several FITS images, submit them once, and close this page. A "
    "background worker processes them in turn and one email reports the batch."
)

# ---------------------------------------------------------------------------
# Upload and header review
# ---------------------------------------------------------------------------
# The uploader is read before the sidebar so the calibration band can be
# preselected from the FITS headers before the selectbox is created (a widget
# key cannot be changed after its widget exists in the same run).
uploaded_files = st.file_uploader(
    "FITS images",
    type=["fits", "fit", "fts", "fits.gz", "fz"],
    accept_multiple_files=True,
    key="batch_uploader",
)

files: List[Any] = list(uploaded_files or [])
summaries: Dict[str, Dict[str, str]] = {}
header_map: Dict[str, str] = {}
preselected_band: str | None = None
if files:
    cache_key = tuple((f.name, f.size) for f in files)
    cached = st.session_state.get("batch_summary_cache")
    if not cached or cached.get("key") != cache_key:
        st.session_state["batch_summary_cache"] = {
            "key": cache_key,
            "data": _file_summaries(files),
        }
        cached = st.session_state["batch_summary_cache"]
    summaries = cached["data"]

    from src.tools_pipeline import extract_filter_from_header

    for info in summaries.values():
        raw_filter = (info.get("FILTER") or "").strip()
        if raw_filter and raw_filter != "unreadable":
            header_map[raw_filter] = extract_filter_from_header(
                {"FILTER": raw_filter}
            )[1]

    # Preselect only when every header names the same band, and only when
    # this upload set is new, so a manual choice survives later reruns.
    if len(set(header_map.values())) == 1:
        offered = {
            band for raw_filter in header_map if (band := _offerable_band(raw_filter))
        }
        if len(offered) == 1:
            preselected_band = offered.pop()

    if st.session_state.get("batch_band_signature") != cache_key:
        st.session_state["batch_band_signature"] = cache_key
        if preselected_band is not None:
            st.session_state["batch_filter_band"] = _band_label(preselected_band)

# ---------------------------------------------------------------------------
# Sidebar: parameters shared by the whole batch
# ---------------------------------------------------------------------------
with st.sidebar:
    st.header("Batch Parameters")
    seeing = st.number_input(
        "Seeing FWHM guess (arcsec)",
        min_value=0.1,
        max_value=60.0,
        value=3.0,
        step=0.1,
        key="batch_seeing",
    )
    threshold_sigma = st.number_input(
        "Detection threshold (sigma)",
        min_value=0.1,
        max_value=50.0,
        value=3.0,
        step=0.1,
        key="batch_threshold_sigma",
    )
    fwhm_radius_factor = st.number_input(
        "Aperture radius (× FWHM)",
        min_value=0.2,
        max_value=10.0,
        value=1.5,
        step=0.1,
        key="batch_fwhm_radius_factor",
    )
    detection_mask = st.number_input(
        "Edge mask (pixels)",
        min_value=0,
        max_value=200,
        value=10,
        step=1,
        key="batch_detection_mask",
    )
    mag_err_max = st.number_input(
        "Maximum magnitude error",
        min_value=0.0,
        max_value=10.0,
        value=2.0,
        step=0.1,
        key="batch_mag_err_max",
    )
    effective_gain = st.number_input(
        "Effective gain (e-/ADU, 0 = from header)",
        min_value=0.0,
        max_value=100.0,
        value=0.0,
        step=0.1,
        key="batch_effective_gain",
    )
    filter_label = st.selectbox(
        "Reference catalogue band",
        options=list(FILTER_OPTIONS),
        key="batch_filter_band",
    )
    if (
        preselected_band is not None
        and FILTER_OPTIONS.get(filter_label) == preselected_band
    ):
        st.caption(
            "Band preselected from the FITS header: "
            f"{_band_label(preselected_band)}."
        )
    elif len(set(header_map.values())) > 1:
        st.warning(
            "Uploaded images name different filters ("
            + ", ".join(sorted(header_map))
            + "). The batch uses the band above for every image; submit one "
            "batch per band."
        )
    filter_max_mag = st.number_input(
        "Catalogue magnitude limit",
        min_value=1.0,
        max_value=30.0,
        value=21.0,
        step=0.1,
        key="batch_filter_max_mag",
    )
    astrometry_check = st.checkbox(
        "Astrometry check (re-solve even with a WCS in the header)",
        value=True,
        key="batch_astrometry_check",
    )
    run_transient_finder = st.checkbox(
        "Enable Transient Finder",
        value=False,
        key="batch_run_transient_finder",
    )
    pixel_scale_override = st.number_input(
        "Pixel scale override (arcsec/pixel, 0 = from header)",
        min_value=0.0,
        max_value=60.0,
        value=0.0,
        step=0.1,
        key="batch_pixel_scale_override",
    )

parameters_payload: Dict[str, Any] = {
    "seeing": float(seeing),
    "threshold_sigma": float(threshold_sigma),
    "fwhm_radius_factor": float(fwhm_radius_factor),
    "detection_mask": int(detection_mask),
    "mag_err_max": float(mag_err_max),
    "effective_gain": float(effective_gain),
    "filter_band": FILTER_OPTIONS[filter_label],
    "filter_max_mag": float(filter_max_mag),
    "astrometry_check": bool(astrometry_check),
    "run_transient_finder": bool(run_transient_finder),
    "pixel_scale_override": float(pixel_scale_override),
}

parameters_error = None
try:
    AnalysisParameters(**parameters_payload)
except Exception as exc:  # pydantic ValidationError, shown as text
    parameters_error = str(exc)

# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------
notify_available = email_is_configured()
label = st.text_input(
    "Batch label (optional)",
    value="",
    key="batch_label",
    placeholder="e.g. night 2026-11-27",
)
notify = st.checkbox(
    "Email me when the batch finishes",
    value=notify_available,
    disabled=not notify_available,
    key="batch_notify",
)
if not notify_available:
    st.info(
        "Email notification is not configured on this server; the results are "
        "still available in your archive when the batch finishes."
    )

if files:
    rows = []
    for uploaded in files:
        info = summaries.get(uploaded.name, {})
        rows.append(
            {
                "filename": uploaded.name,
                "size (MB)": round(uploaded.size / (1024 * 1024), 2),
                "FILTER": info.get("FILTER", ""),
                "INSTRUME": info.get("INSTRUME", ""),
            }
        )
    st.subheader("Review")
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

    bases = [_base_name(uploaded.name) for uploaded in files]
    duplicates = sorted({base for base in bases if bases.count(base) > 1})
    if duplicates:
        st.error(
            "These base filenames appear more than once and would overwrite "
            "each other: " + ", ".join(duplicates) + ". Remove or rename one."
        )

    expected_minutes = 2 * len(files)
    st.caption(
        f"{len(files)} image(s) queued in this batch. Expect roughly "
        f"{expected_minutes}–{int(expected_minutes * 2.5)} minutes of processing; "
        "the queue runs in order and you may close this page."
    )

# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------
submit_disabled = not files or parameters_error is not None
if st.button(
    "Queue batch analysis",
    type="primary",
    disabled=submit_disabled,
    key="batch_submit",
):
    progress = st.progress(0.0, text="Uploading images…")
    fits_ids: List[int] = []
    failures: List[str] = []
    for index, uploaded in enumerate(files, start=1):
        try:
            record = client.upload_fits(
                username, password, uploaded.name, uploaded.getvalue()
            )
            fits_ids.append(int(record["id"]))
        except (ApiError, KeyError, ValueError) as exc:
            message = getattr(exc, "message", None) or str(exc)
            failures.append(f"{uploaded.name}: {message}")
        progress.progress(index / max(len(files), 1), text="Uploading images…")

    if failures:
        st.error(
            "These images could not be uploaded:\n\n"
            + "\n".join(f"- {line}" for line in failures)
        )

    if fits_ids:
        try:
            response = client.submit_batch(
                username,
                password,
                fits_ids,
                parameters_payload,
                label=label.strip() or None,
                notify=notify,
            )
        except ApiError as exc:
            st.error(f"The batch was not queued: {exc.message}")
        else:
            progress.empty()
            st.success(
                f"Batch {response.get('batch_id')} queued with "
                f"{response.get('queued', len(fits_ids))} image(s). "
                "You may close this page now"
                + (
                    "; an email will follow when the batch finishes."
                    if notify
                    else "."
                )
            )
            st.session_state["batch_last_submitted"] = response.get("batch_id")
    else:
        progress.empty()

if parameters_error:
    st.error(f"Invalid parameters: {parameters_error}")

# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------
st.subheader("Your batches")


def _format_age(seconds: Any) -> str:
    """Readable duration for the queue-health row."""
    if seconds is None:
        return "—"
    total = int(seconds)
    if total < 90:
        return f"{total} s"
    if total < 5400:
        return f"{round(total / 60)} min"
    return f"{round(total / 3600, 1)} h"


def _render_queue_health() -> None:
    """Deployment-wide queue depth, from ``GET /api/queue/stats``.

    The endpoint is not part of the legacy backend and may be missing from an
    older API, so a failure here is a caption, never an error on a page that
    can still submit work.
    """
    try:
        stats = client.queue_stats(username, password)
    except ApiError:
        st.caption(
            "Queue health is unavailable: this API does not expose "
            "/api/queue/stats."
        )
        return

    waiting = int(stats.get("queued") or 0)
    oldest_wait = stats.get("oldest_queued_age_seconds")
    heartbeat = stats.get("last_heartbeat_age_seconds")

    columns = st.columns(4)
    columns[0].metric("Waiting", waiting)
    columns[1].metric("Running", int(stats.get("running") or 0))
    columns[2].metric("Oldest wait", _format_age(oldest_wait))
    columns[3].metric("Worker heartbeat", _format_age(heartbeat))

    stalled = (heartbeat is not None and heartbeat > 300) or (
        heartbeat is None and waiting > 0 and (oldest_wait or 0) > 120
    )
    if stalled:
        st.warning(
            "The queue is not moving: images are waiting and the worker has "
            "not reported recently. Check the worker process."
        )
    if int(stats.get("batches_awaiting_notification") or 0):
        st.info(
            "A finished batch is waiting for its summary email; the worker "
            "closes and announces it on its next poll."
        )


def _render_cancel_controls(batch: Dict[str, Any]) -> None:
    """Cancel the queued part of one batch: whole batch or one image."""
    batch_id = int(batch["id"])
    try:
        detail = client.get_batch(username, password, batch_id)
    except ApiError as exc:
        st.warning(f"Could not load batch {batch_id}: {exc.message}")
        return

    queued = [
        job for job in detail.get("jobs", []) if job.get("status") == "queued"
    ]
    if not queued:
        return

    names = {int(job["id"]): job["original_filename"] for job in queued}
    with st.expander(f"Batch {batch_id} — {len(queued)} image(s) still queued"):
        chosen = st.selectbox(
            "Image",
            options=list(names),
            format_func=lambda job_id, names=names: names.get(job_id, str(job_id)),
            key=f"batch_cancel_choice_{batch_id}",
        )
        left, right = st.columns(2)
        if left.button("Cancel selected image", key=f"batch_cancel_job_{batch_id}"):
            try:
                client.cancel_job(username, password, int(chosen))
            except ApiError as exc:
                st.error(f"Could not cancel the image: {exc.message}")
            else:
                st.success("Image cancelled.")
        if right.button("Cancel whole batch", key=f"batch_cancel_batch_{batch_id}"):
            try:
                result = client.cancel_batch(username, password, batch_id)
            except ApiError as exc:
                st.error(f"Could not cancel the batch: {exc.message}")
            else:
                st.success(f"Cancelled {result.get('cancelled', 0)} image(s).")
        st.caption(
            "Only images that have not started are cancelled; one already "
            "running finishes normally. The summary email, when requested, "
            "follows once the batch closes."
        )


@st.fragment(run_every=5)
def render_batches() -> None:
    """Live batch table and queue health; the fragment reruns every 5 s."""
    try:
        batches = client.list_batches(username, password)
    except ApiError as exc:
        st.warning(f"Could not load batches: {exc.message}")
        return

    _render_queue_health()

    if not batches:
        st.caption("No batches submitted yet.")
        return

    table = pd.DataFrame(
        [
            {
                "id": batch["id"],
                "label": batch.get("label") or "",
                "status": batch["status"],
                "images": batch["job_count"],
                "progress %": batch["progress"],
                "queued": batch["queued"],
                "running": batch["running"],
                "succeeded": batch["succeeded"],
                "failed": batch["failed"],
                "cancelled": batch.get("cancelled", 0),
                "submitted": (batch.get("created_at") or "")[:19].replace("T", " "),
                "finished": (batch.get("finished_at") or "")[:19].replace("T", " "),
            }
            for batch in batches
        ]
    )
    st.dataframe(table, hide_index=True, use_container_width=True)

    for batch in batches:
        if batch["status"] == "finished" or not int(batch.get("queued") or 0):
            continue
        _render_cancel_controls(batch)

    for batch in batches:
        # A batch with a failed or cancelled image is worth opening even while
        # the rest of it is still queued: that is where the retry button lives.
        retryable = int(batch.get("failed") or 0) + int(batch.get("cancelled") or 0)
        if batch["status"] != "finished" and not retryable:
            continue
        with st.expander(f"Batch {batch['id']} results"):
            try:
                detail = client.get_batch(username, password, int(batch["id"]))
            except ApiError as exc:
                st.warning(f"Could not load batch {batch['id']}: {exc.message}")
                continue

            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "image": job["original_filename"],
                            "status": job["status"],
                            "progress %": job["progress"],
                            "error": job.get("error_message") or "",
                        }
                        for job in detail.get("jobs", [])
                    ]
                ),
                hide_index=True,
                use_container_width=True,
            )

            for job in detail.get("jobs", []):
                archive_id = job.get("archive_id")
                if job["status"] != "succeeded" or not archive_id:
                    continue
                prepared_key = f"batch_zip_{job['id']}"
                if st.button(
                    f"Prepare {job['original_filename']} ZIP",
                    key=f"batch_prepare_{job['id']}",
                ):
                    try:
                        st.session_state[prepared_key] = client.download_archive(
                            username, password, int(archive_id)
                        )
                    except ApiError as exc:
                        st.error(f"Download failed: {exc.message}")
                payload = st.session_state.get(prepared_key)
                if payload:
                    st.download_button(
                        f"Download {job['original_filename']}.zip",
                        data=payload,
                        file_name=f"{_base_name(job['original_filename'])}.zip",
                        mime="application/zip",
                        key=f"batch_download_{job['id']}",
                    )

            for job in detail.get("jobs", []):
                if job["status"] not in ("failed", "cancelled"):
                    continue
                if st.button(
                    f"Retry {job['original_filename']}",
                    key=f"batch_retry_{job['id']}",
                ):
                    try:
                        client.retry_job(username, password, int(job["id"]))
                    except ApiError as exc:
                        st.error(f"Could not retry the image: {exc.message}")
                    else:
                        st.success(
                            f"{job['original_filename']} queued again; the "
                            "batch summary follows when it closes."
                        )


render_batches()
