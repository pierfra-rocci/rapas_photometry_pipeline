"""Streamlit-free photometry entry point for batch (queued) analysis.

The interactive page in ``pages/app.py`` runs the pipeline inline: it owns a
browser session, renders figures, reads parameters from ``st.session_state`` and
stops the run when the tab closes. A queued batch job has none of that, so it
needs a callable equivalent that

* never calls ``st.*`` itself,
* receives its parameters explicitly instead of reading session state,
* reports progress through a callback instead of spinners and status boxes,
* returns paths and counts instead of rendering them.

``run_analysis()`` is that entry point. It deliberately performs **no database
writes**: linking the result archive, marking the job finished and sending the
batch email belong to the worker, which owns the job row.

``pages/app.py`` calls this same entry point for its interactive runs, so a
setting behaves identically whether the image is analysed from the browser or
through the queue. The three golden baselines
(``scripts/capture_golden_baselines.py``) remain the way to prove byte-level
agreement on a real image.
"""

from __future__ import annotations

import os
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Mapping, Optional

import numpy as np
import pandas as pd
from astropy.wcs import WCS
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.pipeline import (
    airmass,
    calculate_zero_point,
    detection_and_photometry,
    fit_color_term_correction,
    resolve_systematic_floor,
)
from src.tools_app import (
    get_airmass_inputs_from_header,
    load_fits_data,
)
from src.tools_pipeline import (
    add_calibrated_magnitudes,
    apply_color_term_correction,
    clean_photometry_table,
    drop_legacy_magnitude_columns,
    extract_coordinates,
    extract_pixel_scale,
    format_filter_mismatch_message,
    merge_photometry_catalogs,
    safe_wcs_create,
    validate_cross_match_results,
)
from src.astrometry import solve_with_astrometrynet
from src.transient import (
    build_transient_table,
    find_candidates,
    plot_astrocolibri_cutouts,
    plot_tns_cutouts,
)
from src.utils import (
    ensure_source_ids,
    get_base_filename,
    initialize_log,
    save_catalog_files,
    save_fits_with_wcs,
    save_header_to_txt,
    write_to_log,
    zip_results_on_exit,
)
from src.xmatch_catalogs import cross_match_with_gaia, enhance_catalog

# Aperture factors reserved for the internal fixed-aperture calibration runs.
RESERVED_FWHM_RADIUS_FACTORS = (1.1, 1.3)

# Report at most one progress event per this many percent, plus every named
# step: the worker turns each event into a row and a heartbeat update.
PROGRESS_STEP = 5

Reporter = Callable[[str, Optional[int]], None]


class NullReporter:
    """Reporter that discards every event (default for tests and dry runs)."""

    def __call__(self, step: str, progress: Optional[int] = None) -> None:
        return None


class CallbackReporter:
    """Wrap a plain callable, clamping progress and isolating its failures.

    A broken reporter (a logging sink whose database went away, say) must never
    fail the analysis, so every exception raised by the callback is swallowed.
    """

    def __init__(self, callback: Reporter) -> None:
        self._callback = callback

    def __call__(self, step: str, progress: Optional[int] = None) -> None:
        if progress is not None:
            progress = max(0, min(100, int(progress)))
        try:
            self._callback(step, progress)
        except Exception:  # pragma: no cover - reporter must never break a job
            pass


class AnalysisError(RuntimeError):
    """A condition the pipeline reports as a failed job, not a crash."""


class AnalysisParameters(BaseModel):
    """The subset of sidebar settings a keystroke-free run needs.

    Defaults mirror ``src.tools_app.initialize_session_state`` so a batch job
    started without overrides behaves like a fresh interactive session.
    """

    model_config = ConfigDict(extra="forbid")

    seeing: float = Field(default=3.0, gt=0)
    threshold_sigma: float = Field(default=3.0, gt=0)
    fwhm_radius_factor: float = Field(default=1.5, gt=0)
    detection_mask: int = Field(default=10, ge=0)
    mag_err_max: float = Field(default=2.0, ge=0)
    effective_gain: float = Field(default=0.0, ge=0)
    filter_band: str = "phot_g_mean_mag"
    filter_max_mag: float = Field(default=21.0, gt=0)
    astrometry_check: bool = True
    force_plate_solve: bool = False
    run_transient_finder: bool = False
    transient_survey: str = "PanSTARRS"
    transient_filter: str = "r"
    pixel_scale_override: float = Field(default=0.0, ge=0)
    systematic_mag_err_floor: Optional[float] = Field(default=None, ge=0)
    colibri_api_key: str = ""
    # Coordinates typed by the user when the header carries none (the
    # interactive page offers this). Both must be given together; they replace
    # whatever ``extract_coordinates`` found before the catalog queries.
    ra_override: Optional[float] = Field(default=None, ge=0, lt=360)
    dec_override: Optional[float] = Field(default=None, ge=-90, le=90)

    @field_validator("fwhm_radius_factor")
    @classmethod
    def _reject_reserved_apertures(cls, value: float) -> float:
        """1.1 and 1.3 are fixed apertures used by the calibration internals."""
        if round(float(value), 2) in RESERVED_FWHM_RADIUS_FACTORS:
            raise ValueError(
                f"fwhm_radius_factor {value} is reserved for an internal fixed "
                "aperture; choose another value."
            )
        return value

    @classmethod
    def from_session_state(
        cls, parameters: Mapping[str, Any], *, colibri_api_key: str = ""
    ) -> "AnalysisParameters":
        """Build parameters from the dict the sidebar stores in session state.

        Unknown keys are ignored rather than rejected: the sidebar dict also
        carries presentation settings the pipeline never reads.
        """
        known = {name for name in cls.model_fields}
        payload = {k: v for k, v in parameters.items() if k in known}
        payload.setdefault("colibri_api_key", colibri_api_key or "")
        return cls(**payload)

    def to_session_state(self) -> dict[str, Any]:
        """Return the dict form used by ``st.session_state.analysis_parameters``."""
        return self.model_dump()


@dataclass
class AnalysisResult:
    """Outcome of one image."""

    status: str  # "succeeded" | "failed"
    zip_path: Optional[Path] = None
    wcs_fits_relpath: Optional[str] = None
    summary: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    # The header the run finished with (solved WCS included, when one was
    # accepted); None for a failed run. The interactive page keeps it in
    # session state, the worker ignores it.
    header: Optional[Any] = None
    astrometry_notes: list[str] = field(default_factory=list)
    # Cross-match tables kept in the session by ``enhance_catalog`` (all the
    # Astro-Colibri events / TNS objects in the field, matched or not). They
    # are returned so the interactive page can list them after the run; a
    # batch job ignores them.
    astrocolibri_events: Optional[pd.DataFrame] = None
    tns_objects: Optional[pd.DataFrame] = None

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"


class _StagedFile:
    """Minimal file-like wrapper so ``load_fits_data`` can read a path."""

    def __init__(self, path: Path, name: str) -> None:
        self._path = Path(path)
        self.name = name

    def read(self) -> bytes:
        return self._path.read_bytes()

    def getvalue(self) -> bytes:
        return self._path.read_bytes()


class _Progress:
    """Throttle reporter calls to named steps and ``PROGRESS_STEP`` buckets."""

    def __init__(self, reporter: Reporter) -> None:
        self._reporter = reporter
        self._last_bucket = -1
        self.percent = 0

    def __call__(self, step: str, percent: int) -> None:
        self.percent = percent
        bucket = percent // PROGRESS_STEP
        if bucket == self._last_bucket:
            return
        self._last_bucket = bucket
        self._reporter(step, percent)

    def force(self, step: str, percent: int) -> None:
        """Report regardless of throttling (stage boundaries and the end)."""
        self.percent = percent
        self._last_bucket = percent // PROGRESS_STEP
        self._reporter(step, percent)


@contextmanager
def _gain_override(effective_gain: float) -> Iterator[None]:
    """Expose a per-job gain to the pipeline's headless hook.

    ``detection_and_photometry`` resolves the effective gain internally and
    already accepts ``RPP_EFFECTIVE_GAIN`` for headless work, but has no gain
    argument yet. The worker runs one job at a time, so setting the variable
    around the call is safe; it becomes a real parameter when the photometry
    signature is widened.
    """
    if not effective_gain or effective_gain <= 0:
        yield
        return
    previous = os.environ.get("RPP_EFFECTIVE_GAIN")
    os.environ["RPP_EFFECTIVE_GAIN"] = f"{float(effective_gain):.6g}"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("RPP_EFFECTIVE_GAIN", None)
        else:
            os.environ["RPP_EFFECTIVE_GAIN"] = previous


def _split_detection_result(result: Any) -> tuple[Any, ...]:
    """Normalise the eight-tuple returned by ``detection_and_photometry``."""
    if isinstance(result, tuple) and len(result) == 8:
        return result
    raise AnalysisError(
        "detection_and_photometry returned "
        f"{type(result).__name__} with "
        f"{len(result) if hasattr(result, '__len__') else 'unknown'} items"
    )


def _resolve_pixel_scale(header: Any, override: float) -> tuple[float, str]:
    """Return (arcsec/pixel, source), honouring the sidebar override."""
    scale, source = extract_pixel_scale(header)
    if np.isfinite(scale) and scale > 0:
        return float(scale), source
    if override and np.isfinite(override) and override > 0:
        return float(override), "user-provided"
    raise AnalysisError(
        "Pixel scale could not be determined from the FITS header; "
        "set pixel_scale_override."
    )


def _set_header_coordinates(header: Any, log_buffer: Any) -> tuple[Any, Any]:
    """Ensure the processed header carries RA/DEC for the catalog queries."""
    ra_val, dec_val, source = extract_coordinates(header)
    if ra_val is None or dec_val is None:
        write_to_log(
            log_buffer, f"Coordinate issue: {source}", level="WARNING"
        )
        return None, None
    if "RA" not in header or "DEC" not in header:
        header["RA"] = float(ra_val)
        header["DEC"] = float(dec_val)
    write_to_log(
        log_buffer,
        f"Target coordinates: RA={ra_val} DEC={dec_val} ({source})",
    )
    return float(ra_val), float(dec_val)


def _resolve_airmass(header: Any, log_buffer: Any) -> tuple[float, Any]:
    """Return (airmass for the calibration, value reported in the catalog)."""
    observatory_data, missing = get_airmass_inputs_from_header(header)
    if missing:
        message = (
            "Airmass unavailable; missing required FITS header fields: "
            f"{', '.join(missing)}. Continuing with airmass marked N/A."
        )
        write_to_log(log_buffer, message, level="WARNING")
        return 0.0, "N/A"
    try:
        value = airmass(header, observatory=observatory_data)
    except Exception as exc:
        write_to_log(
            log_buffer,
            f"Airmass calculation failed ({exc}); marked N/A.",
            level="WARNING",
        )
        return 0.0, "N/A"
    if value > 0.0:
        return float(value), float(value)
    write_to_log(
        log_buffer,
        "Airmass could not be calculated from the FITS header; marked N/A.",
        level="WARNING",
    )
    return 0.0, "N/A"


def _search_radius_arcsec(header: Any, pixel_scale_arcsec: float) -> float:
    """Half the image diagonal, the radius used by the catalog queries."""
    try:
        return (
            max(header["NAXIS1"], header["NAXIS2"]) * pixel_scale_arcsec / 2.0
        )
    except Exception:
        return 1800.0


def _export_instrumental(
    table: pd.DataFrame, base_filename: str, output_dir: Path, log_buffer: Any
) -> tuple[Optional[pd.DataFrame], bool]:
    """Write the uncalibrated catalog used when the WCS or the match fails."""
    instrumental_table = ensure_source_ids(table.copy())
    if instrumental_table is None or len(instrumental_table) == 0:
        write_to_log(log_buffer, "Instrumental photometry table is empty.", "WARNING")
        return None, False
    success_messages, error_messages = save_catalog_files(
        instrumental_table,
        f"{base_filename}_instrumental_catalog",
        str(output_dir),
        instrumental_only=True,
    )
    for message in success_messages:
        write_to_log(log_buffer, message)
    for message in error_messages:
        write_to_log(log_buffer, message, level="ERROR")
    return instrumental_table, bool(success_messages)


def run_analysis(
    fits_path: Path | str,
    parameters: AnalysisParameters,
    output_dir: Path | str,
    *,
    user_id: int,
    original_filename: str,
    username: Optional[str] = None,
    reporter: Optional[Reporter] = None,
    archive_dir: Optional[Path | str] = None,
) -> AnalysisResult:
    """Run the photometry pipeline for one image without a UI session.

    Args:
        fits_path: The image to process.
        parameters: Validated run settings (see :class:`AnalysisParameters`).
        output_dir: Scratch directory for the run's intermediate and final files.
        user_id: Owner of the run; used for the ``private_v2`` FITS copy.
        original_filename: The uploaded name, used for naming and stored metadata.
        username: Optional account name recorded in the FITS provenance header.
        reporter: Progress callback ``(step, percent)``; ``None`` discards events.
        archive_dir: Where the result ZIP goes (default: ``output_dir``).

    Returns:
        :class:`AnalysisResult`. Failures are reported as ``status="failed"``
        with a message in ``error``; the function does not raise for pipeline
        problems, only for programming errors it cannot classify.

    Side effects: files under ``output_dir`` (and ``archive_dir``), plus the
    WCS-solved copy in the shared FITS storage. No database access.
    """
    report = _Progress(reporter or NullReporter())
    fits_path = Path(fits_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    # Solver diagnostics (time budget, hints, failures) are collected so the
    # caller can surface them; they also go to the log as before.
    astrometry_notes: list[str] = []
    solve_error: Optional[str] = None
    base_filename = get_base_filename(SimpleNamespace(name=original_filename))
    log_buffer = initialize_log(original_filename)
    summary: dict[str, Any] = {
        "filename": original_filename,
        "base_filename": base_filename,
    }

    try:
        report.force("loading", 5)
        if not fits_path.is_file():
            raise AnalysisError(f"Input image not found: {fits_path}")
        science_data, science_header = load_fits_data(
            _StagedFile(fits_path, original_filename)
        )
        if science_data is None or science_header is None:
            raise AnalysisError("The FITS image or its header could not be loaded.")
        write_to_log(log_buffer, f"Loaded FITS file: {original_filename}")

        report("wcs", 10)
        wcs_obj, wcs_error, messages = safe_wcs_create(science_header)
        for message in messages:
            write_to_log(log_buffer, message)

        # The sidebar's "Astrometry check" toggle means "re-solve even when the
        # header already carries a WCS"; mirror that mapping exactly.
        force_plate_solve = bool(parameters.astrometry_check)
        original_wcs = wcs_obj
        use_astrometry = wcs_obj is None
        astrometry_attempted = False
        invalid_solution = False
        fallback_to_original_wcs = False
        if wcs_obj is not None and force_plate_solve:
            use_astrometry = True
            wcs_obj = None

        if use_astrometry:
            astrometry_attempted = True
            report.force("astrometry", 20)
            write_to_log(
                log_buffer,
                "Plate solving ("
                + ("forced by parameter" if force_plate_solve else wcs_error or "no WCS")
                + ")",
            )
            solved_wcs, solved_header, solve_messages, solve_error = (
                solve_with_astrometrynet(str(fits_path))
            )
            for message in solve_messages:
                write_to_log(log_buffer, message)
            astrometry_notes.extend(str(message) for message in solve_messages)

            solved_ok = (
                solved_wcs is not None and solved_header is not None and not solve_error
            )
            if solved_ok:
                wcs_obj, solved_wcs_error, wcs_messages = safe_wcs_create(solved_header)
                for message in wcs_messages:
                    write_to_log(log_buffer, message)
                if wcs_obj is None:
                    write_to_log(
                        log_buffer,
                        f"Plate solving returned an invalid WCS: {solved_wcs_error}",
                        level="ERROR",
                    )
                    invalid_solution = True
                    solved_ok = False

            if solved_ok:
                science_header = solved_header
                header_filename = f"{base_filename}_wcs_header"
                save_header_to_txt(science_header, header_filename, str(output_dir))
            elif force_plate_solve and original_wcs is not None:
                wcs_obj = original_wcs
                use_astrometry = False
                fallback_to_original_wcs = True
                write_to_log(
                    log_buffer,
                    "Plate solving failed; using the original valid WCS.",
                    level="WARNING",
                )
            else:
                # The interactive page continues without a WCS and exports
                # instrumental photometry; a queued run must do the same rather
                # than fail an image the UI would have processed.
                wcs_obj = None
                write_to_log(
                    log_buffer,
                    solve_error or "Plate solving failed; continuing without WCS.",
                    level="WARNING",
                )

        # Recorded before the photometry so a later failure still tells the
        # caller whether the image ended up with a usable WCS.
        summary["has_wcs"] = wcs_obj is not None
        summary["astrometry"] = {
            "attempted": astrometry_attempted,
            "invalid_solution": invalid_solution,
            "fallback_to_original_wcs": fallback_to_original_wcs,
            "error": solve_error,
        }

        report("pixel-scale", 30)
        pixel_scale_arcsec, pixel_scale_source = _resolve_pixel_scale(
            science_header, parameters.pixel_scale_override
        )
        mean_fwhm_pixel = parameters.seeing / pixel_scale_arcsec
        summary.update(
            {
                "pixel_scale_arcsec": round(pixel_scale_arcsec, 4),
                "pixel_scale_source": pixel_scale_source,
                "mean_fwhm_pixel": round(mean_fwhm_pixel, 4),
            }
        )
        write_to_log(
            log_buffer,
            f"Pixel scale {pixel_scale_arcsec:.3f} arcsec/pixel "
            f"({pixel_scale_source}); FWHM {mean_fwhm_pixel:.2f} pixels",
        )

        # A private copy of the header is used for processing so the provenance
        # header written below cannot be mistaken for calibration input.
        header_to_process = science_header.copy()
        ra_val, dec_val = _set_header_coordinates(header_to_process, log_buffer)
        if parameters.ra_override is not None and parameters.dec_override is not None:
            ra_val = float(parameters.ra_override)
            dec_val = float(parameters.dec_override)
            header_to_process["RA"] = ra_val
            header_to_process["DEC"] = dec_val
            write_to_log(
                log_buffer,
                f"Using user-provided coordinates: RA={ra_val} DEC={dec_val}",
            )
        summary["ra"] = ra_val
        summary["dec"] = dec_val

        report("airmass", 35)
        air, airmass_result = _resolve_airmass(header_to_process, log_buffer)
        summary["airmass"] = airmass_result

        save_header_to_txt(science_header, f"{base_filename}_header", str(output_dir))

        report.force("photometry", 40)
        with _gain_override(parameters.effective_gain):
            detection = detection_and_photometry(
                science_data,
                header_to_process,
                mean_fwhm_pixel,
                parameters.threshold_sigma,
                parameters.detection_mask,
                parameters.fwhm_radius_factor,
            )
        (
            phot_table_qtable,
            epsf_table,
            _daofind,
            _bkg,
            wcs_obj,
            _bkg_fig,
            fwhm_estimate,
            mask,
        ) = _split_detection_result(detection)

        if phot_table_qtable is None or len(phot_table_qtable) == 0:
            raise AnalysisError("No sources were detected in the image.")
        phot_table_df = phot_table_qtable.to_pandas().copy(deep=True)
        summary["n_detected"] = int(len(phot_table_df))

        if "ra" not in phot_table_df.columns or "dec" not in phot_table_df.columns:
            if wcs_obj is not None:
                sky = wcs_obj.pixel_to_world(
                    phot_table_df["xcenter"].to_numpy(),
                    phot_table_df["ycenter"].to_numpy(),
                )
                phot_table_df["ra"] = sky.ra.degree
                phot_table_df["dec"] = sky.dec.degree

        filter_note = _filter_mismatch_note(science_header, parameters.filter_band)
        if filter_note:
            write_to_log(log_buffer, filter_note)

        final_table: Optional[pd.DataFrame] = None
        matched_table = None
        zero_point_value = None
        zero_point_std = None
        color_term_result = None
        catalog_exported = False
        instrumental_only = False

        if wcs_obj is None:
            report("instrumental", 60)
            summary["has_wcs"] = False
            instrumental_only = True
            final_table, catalog_exported = _export_instrumental(
                _merge_psf_photometry(phot_table_df, epsf_table, log_buffer),
                base_filename,
                output_dir,
                log_buffer,
            )
        else:
            report.force("cross-match", 55)
            matched_table, messages = cross_match_with_gaia(
                phot_table_qtable,
                header_to_process,
                pixel_scale_arcsec,
                mean_fwhm_pixel,
                parameters.filter_band,
                parameters.filter_max_mag,
                refined_wcs=wcs_obj,
            )
            for message in messages:
                write_to_log(log_buffer, message)

            if matched_table is None:
                write_to_log(
                    log_buffer,
                    "Catalog cross-match returned no reference stars; "
                    "saving instrumental photometry.",
                    level="WARNING",
                )
                final_table, catalog_exported = _export_instrumental(
                    _merge_psf_photometry(phot_table_df, epsf_table, log_buffer),
                    base_filename,
                    output_dir,
                    log_buffer,
                )
                instrumental_only = True
            else:
                if not validate_cross_match_results(
                    phot_table_df, matched_table, header_to_process
                ):
                    write_to_log(
                        log_buffer,
                        "Cross-match failed its sanity check; zero point and "
                        "calibrated magnitudes are unreliable.",
                        level="WARNING",
                    )

                report.force("zero-point", 65)
                zero_point_value, zero_point_std, zp_fig = calculate_zero_point(
                    phot_table_qtable,
                    matched_table,
                    parameters.filter_band,
                    air,
                    parameters.fwhm_radius_factor,
                )
                if zp_fig is not None:
                    _close_figure(zp_fig)
                if zero_point_value is None:
                    write_to_log(
                        log_buffer,
                        "Zero point could not be calculated; saving instrumental "
                        "photometry.",
                        level="WARNING",
                    )
                    final_table, catalog_exported = _export_instrumental(
                        _merge_psf_photometry(phot_table_df, epsf_table, log_buffer),
                        base_filename,
                        output_dir,
                        log_buffer,
                    )
                    instrumental_only = True
                else:
                    write_to_log(
                        log_buffer,
                        f"Zero point: {zero_point_value:.2f} +/- {zero_point_std:.2f}",
                    )
                    color_term_result = fit_color_term_correction(
                        matched_table,
                        filter_band=parameters.filter_band,
                        zero_point=zero_point_value,
                        fwhm_radius_factor=parameters.fwhm_radius_factor,
                    )
                    diagnostic_figure = color_term_result.get("diagnostic_figure")
                    if diagnostic_figure is not None:
                        _close_figure(diagnostic_figure)

                    report("calibration", 75)
                    final_table = _calibrate_table(
                        phot_table_df=phot_table_df,
                        epsf_table=epsf_table,
                        zero_point=zero_point_value,
                        zero_point_std=zero_point_std,
                        air=air,
                        airmass_result=airmass_result,
                        parameters=parameters,
                        log_buffer=log_buffer,
                    )

                    if final_table is None or final_table.empty:
                        # A zero point fitted on a handful of reference stars can
                        # push every source above mag_err_max and leave no rows.
                        # The catalog must survive a failed calibration, exactly
                        # as it did interactively: fall back to instrumental.
                        write_to_log(
                            log_buffer,
                            "Calibration left no source within the magnitude-error "
                            "cut; saving instrumental photometry.",
                            level="WARNING",
                        )
                        final_table, catalog_exported = _export_instrumental(
                            _merge_psf_photometry(
                                phot_table_df, epsf_table, log_buffer
                            ),
                            base_filename,
                            output_dir,
                            log_buffer,
                        )
                        instrumental_only = True
                    else:
                        report.force("catalog-enhancement", 85)
                        final_table = _enhance(
                            final_table,
                            matched_table,
                            header_to_process,
                            pixel_scale_arcsec,
                            parameters,
                            log_buffer,
                        )
                        if color_term_result:
                            final_table = apply_color_term_correction(
                                final_table,
                                color_term_result,
                                filter_band=parameters.filter_band,
                            )

                        export_table = ensure_source_ids(
                            drop_legacy_magnitude_columns(
                                final_table.copy(), parameters.filter_band
                            )
                        )
                        success_messages, error_messages = save_catalog_files(
                            export_table,
                            base_filename,
                            str(output_dir),
                            filter_band=parameters.filter_band,
                        )
                        for message in success_messages:
                            write_to_log(log_buffer, message)
                        for message in error_messages:
                            write_to_log(log_buffer, message, level="ERROR")
                        catalog_exported = bool(success_messages)
                        if catalog_exported:
                            final_table = export_table

        summary.update(
            {
                "has_wcs": wcs_obj is not None,
                "instrumental_only": instrumental_only,
                "zero_point": (
                    None if zero_point_value is None else round(zero_point_value, 4)
                ),
                "zero_point_std": (
                    None if zero_point_std is None else round(zero_point_std, 4)
                ),
                "color_term": (
                    color_term_result.get("color_term")
                    if isinstance(color_term_result, dict)
                    else None
                ),
                "n_sources": (
                    int(len(final_table))
                    if isinstance(final_table, pd.DataFrame)
                    else 0
                ),
            }
        )

        if final_table is None or not catalog_exported:
            raise AnalysisError(
                "Photometric calibration and catalog export both failed."
            )

        # Science/template stamps of the cross-matched sources: saved before
        # the archive is built so the ZIP contains them in every run.
        report.force("match-cutouts", 86)
        _save_match_cutouts(
            final_table,
            science_data,
            science_header,
            output_dir,
            base_filename,
            parameters,
            summary.get("dec"),
            log_buffer,
        )

        report.force("transient-search", 88)
        transients_path = _run_transient_search(
            final_table=final_table,
            science_data=science_data,
            header=science_header,
            fwhm_estimate=fwhm_estimate,
            pixel_scale_arcsec=pixel_scale_arcsec,
            wcs_obj=wcs_obj,
            mask=mask,
            parameters=parameters,
            base_filename=base_filename,
            output_dir=output_dir,
            instrumental_only=instrumental_only,
            log_buffer=log_buffer,
        )
        if transients_path is not None:
            summary["transients_csv"] = transients_path.name

        report.force("saving-wcs-fits", 92)
        wcs_fits_path, wcs_fits_error, stored_relpath = save_fits_with_wcs(
            str(fits_path),
            science_header,
            str(output_dir),
            filename_suffix="_wcs",
            also_save_to_data_dir=True,
            original_filename=original_filename,
            username=username or "worker",
            user_id=user_id,
        )
        if wcs_fits_path:
            write_to_log(log_buffer, f"WCS-solved FITS saved to {wcs_fits_path}")
        elif wcs_fits_error:
            write_to_log(log_buffer, f"Warning: {wcs_fits_error}", level="WARNING")

        # Closing summary: written before the archive is built, so the log
        # inside the ZIP is the complete one.
        write_to_log(log_buffer, "Gaia Parameters", level="INFO")
        write_to_log(log_buffer, f"Gaia Band: {parameters.filter_band}")
        write_to_log(log_buffer, f"Gaia Max Magnitude: {parameters.filter_max_mag}")
        write_to_log(log_buffer, "Calibration Options", level="INFO")
        write_to_log(log_buffer, "Processing completed", level="INFO")

        _flush_log(log_buffer, base_filename, output_dir)

        report.force("archiving", 96)
        zip_name, zip_path = zip_results_on_exit(
            _StagedFile(fits_path, original_filename),
            str(output_dir),
            archive_dir=str(archive_dir) if archive_dir is not None else None,
        )
        if not zip_path:
            raise AnalysisError("The result archive could not be created.")

        elapsed = time.monotonic() - started
        summary["elapsed_seconds"] = round(elapsed, 2)
        report.force("done", 100)
        cross_match_attrs = getattr(final_table, "attrs", {}) or {}
        return AnalysisResult(
            status="succeeded",
            zip_path=Path(zip_path),
            wcs_fits_relpath=stored_relpath,
            summary=summary,
            header=science_header,
            astrometry_notes=astrometry_notes,
            astrocolibri_events=cross_match_attrs.get("astrocolibri_events"),
            tns_objects=cross_match_attrs.get("tns_objects"),
        )

    except AnalysisError as exc:
        return _failed(
            summary,
            str(exc),
            log_buffer,
            base_filename,
            output_dir,
            started,
            astrometry_notes=astrometry_notes,
        )
    except Exception as exc:  # noqa: BLE001 - every failure must become a result
        detail = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
        return _failed(
            summary,
            detail,
            log_buffer,
            base_filename,
            output_dir,
            started,
            astrometry_notes=astrometry_notes,
        )


def _failed(
    summary: dict[str, Any],
    detail: str,
    log_buffer: Any,
    base_filename: str,
    output_dir: Path,
    started: float,
    *,
    astrometry_notes: Optional[list[str]] = None,
) -> AnalysisResult:
    """Build a failed result and persist whatever the log collected."""
    write_to_log(log_buffer, detail, level="ERROR")
    _flush_log(log_buffer, base_filename, output_dir)
    summary["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return AnalysisResult(
        status="failed",
        summary=summary,
        error=detail,
        astrometry_notes=list(astrometry_notes or []),
    )


def _flush_log(log_buffer: Any, base_filename: str, output_dir: Path) -> None:
    """Write the in-memory log next to the results (best effort)."""
    try:
        (output_dir / f"{base_filename}.log").write_text(
            log_buffer.getvalue(), encoding="utf-8"
        )
    except Exception:  # pragma: no cover - logging must not fail a job
        pass


def _close_figure(figure: Any) -> None:
    """Release a matplotlib figure from the process-wide registry."""
    try:
        import matplotlib.pyplot as plt

        plt.close(figure)
    except Exception:  # pragma: no cover - figures are diagnostic only
        pass


def _filter_mismatch_note(header: Any, selected_filter: str) -> Optional[str]:
    """Return the header/selection mismatch message, or None when they agree.

    The mapping comes from :func:`extract_filter_from_header` so the note can
    never disagree with the recognised filter names (``RAPAS_A``, ``RAPAS_C``,
    ...) used elsewhere.
    """
    from src.tools_pipeline import extract_filter_from_header

    filter_raw, filter_mapped = extract_filter_from_header(header)
    if filter_raw == "Unknown" or filter_mapped == selected_filter:
        return f"Filter from header: {filter_raw} (no mapping)"
    return format_filter_mismatch_message(filter_raw, filter_mapped)


def _merge_psf_photometry(
    phot_table_df: pd.DataFrame, epsf_table: Any, log_buffer: Any
) -> pd.DataFrame:
    """Merge the PSF table into the aperture table; aperture-only on failure.

    PSF photometry is an improvement, never a gate: the instrumental export
    paths use this too, so a run that cannot be calibrated still carries the
    ``psf_instrumental_mag`` column the interactive page produced.
    """
    if epsf_table is None:
        return phot_table_df.copy()
    try:
        epsf_df = (
            epsf_table
            if isinstance(epsf_table, pd.DataFrame)
            else epsf_table.to_pandas()
        )
        merged, messages = merge_photometry_catalogs(
            aperture_table=phot_table_df.copy(),
            psf_table=epsf_df,
            tolerance_pixels=2.0,
        )
        for message in messages:
            write_to_log(log_buffer, message)
        return merged
    except Exception as exc:  # noqa: BLE001 - PSF is an improvement, not a gate
        write_to_log(
            log_buffer,
            f"PSF merge failed, keeping aperture photometry: {exc}",
            level="WARNING",
        )
        return phot_table_df.copy()


def _calibrate_table(
    *,
    phot_table_df: pd.DataFrame,
    epsf_table: Any,
    zero_point: float,
    zero_point_std: float,
    air: float,
    airmass_result: Any,
    parameters: AnalysisParameters,
    log_buffer: Any,
) -> pd.DataFrame:
    """Merge PSF photometry (when available) and attach calibrated magnitudes."""
    final_table = _merge_psf_photometry(phot_table_df, epsf_table, log_buffer)

    systematic_floor = parameters.systematic_mag_err_floor
    if systematic_floor is None:
        # Falls back to RPP_SYSTEMATIC_MAG_ERR_FLOOR then the module default,
        # exactly like the interactive page.
        systematic_floor = resolve_systematic_floor()

    final_table = add_calibrated_magnitudes(
        final_table,
        zero_point=zero_point,
        airmass=air,
        filter_band=parameters.filter_band,
        zero_point_std=zero_point_std,
        systematic_floor=systematic_floor,
        mag_err_max=parameters.mag_err_max,
    )
    final_table["zero_point"] = zero_point
    final_table["zero_point_std"] = zero_point_std
    final_table["airmass"] = airmass_result

    final_table, messages = clean_photometry_table(
        final_table, require_magnitude=True
    )
    for message in messages:
        write_to_log(log_buffer, message)
    return final_table


def _enhance(
    final_table: pd.DataFrame,
    matched_table: Any,
    header: Any,
    pixel_scale_arcsec: float,
    parameters: AnalysisParameters,
    log_buffer: Any,
) -> pd.DataFrame:
    """Add the external catalog columns; keep the table if the query fails."""
    if final_table is None or final_table.empty:
        return final_table
    if "ra" not in final_table.columns or "dec" not in final_table.columns:
        write_to_log(
            log_buffer,
            "RA/DEC coordinates not available for catalog cross-matching.",
            level="WARNING",
        )
        return final_table

    photometry_only = final_table.copy()
    try:
        enhanced, messages = enhance_catalog(
            parameters.colibri_api_key,
            final_table,
            matched_table,
            header,
            pixel_scale_arcsec,
            search_radius_arcsec=_search_radius_arcsec(header, pixel_scale_arcsec),
        )
        for message in messages:
            write_to_log(log_buffer, message)
        return enhanced
    except Exception as exc:  # noqa: BLE001 - enrichment is optional
        write_to_log(
            log_buffer,
            f"Catalog enhancement failed, exporting without cross-match columns: {exc}",
            level="WARNING",
        )
        return photometry_only


def _save_match_cutouts(
    final_table: pd.DataFrame,
    science_data: np.ndarray,
    header: Any,
    output_dir: Path,
    base_filename: str,
    parameters: AnalysisParameters,
    dec_center: Any,
    log_buffer: Any,
) -> None:
    """Write the science/template cutouts of the cross-matched sources.

    ``run_analysis`` never touches Streamlit, so both plotters run with
    ``interactive=False``: they only save the PNGs, which
    ``zip_results_on_exit`` then packs into the archive (interactive and batch
    jobs alike). A failed cutout must never lose the catalog.
    """
    if final_table is None or len(final_table) == 0:
        return
    dec_value = 0.0 if dec_center is None else float(dec_center)
    plotters = (
        ("Astro-Colibri", plot_astrocolibri_cutouts),
        ("TNS", plot_tns_cutouts),
    )
    for label, plotter in plotters:
        try:
            paths = plotter(
                final_table=final_table,
                image=science_data,
                header=header,
                output_dir=str(output_dir),
                base_filename=base_filename,
                filter_name=parameters.transient_filter,
                dec_center=dec_value,
                interactive=False,
            )
        except Exception as exc:  # noqa: BLE001 - optional illustrations
            write_to_log(
                log_buffer,
                f"{label} cutouts skipped: {exc}",
                level="WARNING",
            )
            continue
        if paths:
            write_to_log(
                log_buffer,
                f"Saved {len(paths)} {label} match cutout(s) to the results archive.",
            )


def _run_transient_search(
    *,
    final_table: pd.DataFrame,
    science_data: np.ndarray,
    header: Any,
    fwhm_estimate: Optional[float],
    pixel_scale_arcsec: float,
    wcs_obj: Optional[WCS],
    mask: Any,
    parameters: AnalysisParameters,
    base_filename: str,
    output_dir: Path,
    instrumental_only: bool,
    log_buffer: Any,
) -> Optional[Path]:
    """Write ``<base>_transients.csv`` when the finder is enabled and usable."""
    if not parameters.run_transient_finder:
        return None
    if instrumental_only:
        write_to_log(
            log_buffer,
            "Transient search skipped: calibrated photometry is unavailable.",
            level="WARNING",
        )
        return None
    if final_table is None or fwhm_estimate is None or wcs_obj is None:
        write_to_log(
            log_buffer,
            "Transient search skipped: photometry, FWHM or WCS is unavailable.",
            level="WARNING",
        )
        return None

    try:
        center = wcs_obj.pixel_to_world(
            (science_data.shape[1] - 1) / 2, (science_data.shape[0] - 1) / 2
        )
        ra_center = float(center.icrs.ra.degree)
        dec_center = float(center.icrs.dec.degree)
    except Exception as exc:  # noqa: BLE001
        write_to_log(
            log_buffer,
            f"Transient search skipped: no usable field center ({exc}).",
            level="WARNING",
        )
        return None

    try:
        candidates = find_candidates(
            final_table,
            science_data,
            header,
            fwhm_estimate,
            pixel_scale_arcsec,
            ra_center,
            dec_center,
            _search_radius_arcsec(header, pixel_scale_arcsec) / 3600.0,
            mask=mask,
            filter_cat=parameters.filter_band,
            filter_name=parameters.transient_filter,
        )
        if not candidates:
            write_to_log(log_buffer, "No transient candidates found.")
            return None
        candidates_df = build_transient_table(
            candidates, final_table, filter_band=parameters.filter_band
        )
    except Exception as exc:  # noqa: BLE001 - an optional stage
        write_to_log(
            log_buffer, f"Transient search failed: {exc}", level="WARNING"
        )
        return None

    path = output_dir / f"{base_filename}_transients.csv"
    candidates_df.to_csv(path, index=False)
    write_to_log(log_buffer, f"Transient candidates saved to {path.name}")
    return path
