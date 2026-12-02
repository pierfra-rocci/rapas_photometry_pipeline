"""Tests for the Streamlit-free analysis entry point.

The science helpers are stubbed: these tests pin the *contract* the batch worker
depends on — validated parameters, progress events, a result object instead of
rendered output, and a failure that is reported rather than raised.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import pandas as pd
import pytest
from astropy.io import fits
from astropy.table import Table

from src import analysis_service as svc


# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------


def test_defaults_match_the_sidebar() -> None:
    parameters = svc.AnalysisParameters()

    assert parameters.seeing == 3.0
    assert parameters.threshold_sigma == 3.0
    assert parameters.detection_mask == 10
    assert parameters.mag_err_max == 2.0
    assert parameters.filter_band == "phot_g_mean_mag"
    assert parameters.transient_filter == "r"
    assert parameters.astrometry_check is True


@pytest.mark.parametrize("factor", [1.1, 1.3])
def test_reserved_aperture_factors_are_rejected(factor: float) -> None:
    with pytest.raises(ValueError):
        svc.AnalysisParameters(fwhm_radius_factor=factor)


def test_from_session_state_ignores_presentation_keys() -> None:
    parameters = svc.AnalysisParameters.from_session_state(
        {
            "seeing": 2.5,
            "threshold_sigma": 4.0,
            "run_transient_finder": True,
            "force_plate_solve": True,  # UI-only duplicate of astrometry_check
            "transient_survey": "PanSTARRS",
            "some_sidebar_only_key": "ignored",
        },
        colibri_api_key="key",
    )

    assert parameters.seeing == 2.5
    assert parameters.threshold_sigma == 4.0
    assert parameters.run_transient_finder is True
    assert parameters.colibri_api_key == "key"


def test_session_state_round_trip() -> None:
    parameters = svc.AnalysisParameters(seeing=2.0, fwhm_radius_factor=1.7)

    restored = svc.AnalysisParameters.from_session_state(
        parameters.to_session_state()
    )

    assert restored == parameters


# ---------------------------------------------------------------------------
# Reporter
# ---------------------------------------------------------------------------


def test_null_reporter_discards_events() -> None:
    assert svc.NullReporter()("loading", 5) is None


def test_callback_reporter_clamps_progress() -> None:
    seen: list[tuple[str, Any]] = []
    reporter = svc.CallbackReporter(lambda step, percent: seen.append((step, percent)))

    reporter("loading", -10)
    reporter("done", 250)

    assert seen == [("loading", 0), ("done", 100)]


def test_callback_reporter_never_propagates_failures() -> None:
    def explode(step, percent):
        raise RuntimeError("sink is down")

    svc.CallbackReporter(explode)("loading", 5)


# ---------------------------------------------------------------------------
# run_analysis
# ---------------------------------------------------------------------------


@pytest.fixture
def stub_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Replace the science helpers with deterministic fakes."""
    header = fits.Header()
    header["FILTER"] = "R"
    wcs = object()
    calls: dict[str, Any] = {"detection_calls": 0, "gain_seen": None}

    def fake_detection(*args, **kwargs):
        calls["detection_calls"] += 1
        calls["gain_seen"] = os.environ.get("RPP_EFFECTIVE_GAIN")
        table = Table(
            {
                "xcenter": [1.0, 2.0],
                "ycenter": [3.0, 4.0],
                "ra": [10.0, 11.0],
                "dec": [20.0, 21.0],
            }
        )
        return table, None, None, None, wcs, None, 3.0, None

    monkeypatch.setattr(svc, "load_fits_data", lambda file_obj: (np.ones((8, 8)), header))
    monkeypatch.setattr(svc, "safe_wcs_create", lambda h: (wcs, None, []))
    monkeypatch.setattr(
        svc, "solve_with_astrometrynet", lambda path: (_ for _ in ()).throw(
            AssertionError("the solver must not run for a valid WCS")
        )
    )
    monkeypatch.setattr(svc, "extract_pixel_scale", lambda h: (1.0, "header"))
    monkeypatch.setattr(svc, "extract_coordinates", lambda h: (10.0, 20.0, "header"))
    monkeypatch.setattr(svc, "get_airmass_inputs_from_header", lambda h: ({}, []))
    monkeypatch.setattr(svc, "airmass", lambda h, observatory=None: 1.1)
    monkeypatch.setattr(svc, "save_header_to_txt", lambda h, name, out: str(tmp_path / name))
    monkeypatch.setattr(svc, "detection_and_photometry", fake_detection)
    monkeypatch.setattr(
        svc, "cross_match_with_gaia", lambda *a, **k: (pd.DataFrame({"g": [1, 2]}), [])
    )
    monkeypatch.setattr(svc, "validate_cross_match_results", lambda *a: True)
    monkeypatch.setattr(svc, "calculate_zero_point", lambda *a: (25.0, 0.1, None))
    monkeypatch.setattr(
        svc,
        "fit_color_term_correction",
        lambda *a, **k: {"fitted": False, "supported": False, "color_term": None},
    )
    monkeypatch.setattr(svc, "add_calibrated_magnitudes", lambda table, **k: table)
    monkeypatch.setattr(svc, "clean_photometry_table", lambda table, **k: (table, []))
    monkeypatch.setattr(svc, "enhance_catalog", lambda *a, **k: (a[1], []))
    monkeypatch.setattr(svc, "apply_color_term_correction", lambda table, *a, **k: table)
    monkeypatch.setattr(svc, "ensure_source_ids", lambda table: table)
    monkeypatch.setattr(svc, "drop_legacy_magnitude_columns", lambda table, band: table)
    monkeypatch.setattr(svc, "save_catalog_files", lambda *a, **k: (["saved"], []))
    monkeypatch.setattr(
        svc,
        "save_fits_with_wcs",
        lambda *a, **k: (
            str(tmp_path / "science_wcs.fits"),
            None,
            "private_v2/user_1/2026/11/science_wcs.fits",
        ),
    )
    monkeypatch.setattr(
        svc, "zip_results_on_exit", lambda *a, **k: ("science.zip", str(tmp_path / "science.zip"))
    )
    return calls


def _run(tmp_path: Path, **overrides) -> tuple[svc.AnalysisResult, list]:
    progress: list[tuple[str, Any]] = []
    fits_path = tmp_path / "science.fits"
    fits_path.write_bytes(b"not read: the loader is stubbed")
    parameters = svc.AnalysisParameters(astrometry_check=False, **overrides)
    result = svc.run_analysis(
        fits_path,
        parameters,
        tmp_path / "out",
        user_id=1,
        original_filename="science.fits",
        reporter=lambda step, percent: progress.append((step, percent)),
    )
    return result, progress


def test_success_path_returns_paths_and_counts(stub_pipeline, tmp_path: Path) -> None:
    result, progress = _run(tmp_path)

    assert result.succeeded, result.error
    assert result.zip_path is not None and result.zip_path.name == "science.zip"
    assert result.wcs_fits_relpath == "private_v2/user_1/2026/11/science_wcs.fits"
    assert result.summary["n_sources"] == 2
    assert result.summary["zero_point"] == 25.0
    assert result.summary["has_wcs"] is True
    assert result.summary["instrumental_only"] is False

    steps = [step for step, _ in progress]
    assert steps[0] == "loading"
    assert steps[-1] == "done"
    percents = [percent for _, percent in progress]
    assert percents == sorted(percents)
    assert percents[-1] == 100


def test_effective_gain_is_exposed_for_the_duration_of_the_run(
    stub_pipeline, tmp_path: Path
) -> None:
    previous = os.environ.pop("RPP_EFFECTIVE_GAIN", None)
    try:
        _run(tmp_path, effective_gain=2.5)
    finally:
        if previous is not None:
            os.environ["RPP_EFFECTIVE_GAIN"] = previous

    assert stub_pipeline["gain_seen"] == "2.5"
    assert "RPP_EFFECTIVE_GAIN" not in os.environ


def test_missing_file_is_reported_not_raised(stub_pipeline, tmp_path: Path) -> None:
    result = svc.run_analysis(
        tmp_path / "absent.fits",
        svc.AnalysisParameters(astrometry_check=False),
        tmp_path / "out",
        user_id=1,
        original_filename="absent.fits",
    )

    assert result.status == "failed"
    assert result.zip_path is None
    assert "not found" in (result.error or "")


def test_no_detections_is_reported(stub_pipeline, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        svc,
        "detection_and_photometry",
        lambda *a, **k: (Table(), None, None, None, object(), None, 3.0, None),
    )

    result, _ = _run(tmp_path)

    assert result.status == "failed"
    assert "No sources" in (result.error or "")


def test_failed_run_writes_the_log(stub_pipeline, tmp_path: Path) -> None:
    result = svc.run_analysis(
        tmp_path / "absent.fits",
        svc.AnalysisParameters(astrometry_check=False),
        tmp_path / "out",
        user_id=1,
        original_filename="science.fits",
    )

    assert result.status == "failed"
    assert (tmp_path / "out" / "science.log").is_file()


def test_unexpected_exception_becomes_a_failed_result(
    stub_pipeline, monkeypatch, tmp_path: Path
) -> None:
    def boom(*args, **kwargs):
        raise ValueError("catalog server unreachable")

    monkeypatch.setattr(svc, "cross_match_with_gaia", boom)

    result, _ = _run(tmp_path)

    assert result.status == "failed"
    assert "catalog server unreachable" in (result.error or "")


def test_pixel_scale_override_is_used_when_the_header_has_none(
    stub_pipeline, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(svc, "extract_pixel_scale", lambda h: (0.0, "header"))

    result, _ = _run(tmp_path, pixel_scale_override=0.7)

    assert result.succeeded, result.error
    assert result.summary["pixel_scale_arcsec"] == pytest.approx(0.7)
    assert result.summary["pixel_scale_source"] == "user-provided"


def test_missing_pixel_scale_fails_with_a_usable_message(
    stub_pipeline, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(svc, "extract_pixel_scale", lambda h: (0.0, "header"))

    result, _ = _run(tmp_path)

    assert result.status == "failed"
    assert "pixel_scale_override" in (result.error or "")


def test_user_supplied_coordinates_replace_the_header_values(
    stub_pipeline, monkeypatch, tmp_path: Path
) -> None:
    """The page's manual RA/DEC entry must reach the catalog queries."""
    seen: dict[str, object] = {}

    def capture(table, header, *_args, **_kwargs):
        seen["ra"] = header.get("RA")
        seen["dec"] = header.get("DEC")
        return pd.DataFrame({"g": [1, 2]}), []

    monkeypatch.setattr(svc, "cross_match_with_gaia", capture)

    result, _ = _run(tmp_path, ra_override=123.5, dec_override=-45.25)

    assert result.succeeded, result.error
    assert seen == {"ra": 123.5, "dec": -45.25}
    assert result.summary["ra"] == 123.5
    assert result.summary["dec"] == -45.25


def test_success_result_carries_the_cross_match_tables(
    stub_pipeline, monkeypatch, tmp_path: Path
) -> None:
    """The page lists the AC events and TNS objects from the result object.

    ``enhance_catalog`` keeps them in the DataFrame attrs, which the exported
    CSV cannot carry, so ``run_analysis`` must hand them back explicitly.
    """
    events = pd.DataFrame({"source_name": ["AT 2026abc"], "matched": [True]})
    objects = pd.DataFrame({"designation": ["SN 2026xyz"], "matched": [True]})

    def fake_enhance(_key, table, *_args, **_kwargs):
        table = table.copy()
        table.attrs["astrocolibri_events"] = events
        table.attrs["tns_objects"] = objects
        return table, []

    monkeypatch.setattr(svc, "enhance_catalog", fake_enhance)

    result, _ = _run(tmp_path)

    assert result.succeeded, result.error
    pd.testing.assert_frame_equal(result.astrocolibri_events, events)
    pd.testing.assert_frame_equal(result.tns_objects, objects)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ra_override": 360.0},
        {"ra_override": -0.5},
        {"dec_override": 90.5},
        {"dec_override": -91.0},
    ],
)
def test_coordinate_overrides_are_range_checked(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        svc.AnalysisParameters(**kwargs)
