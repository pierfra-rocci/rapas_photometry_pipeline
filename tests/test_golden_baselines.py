"""Tests for the golden baseline harness.

The harness is the regression foundation for extracting the analysis
orchestration out of ``pages/app.py``, so its own comparison semantics need to
be trustworthy: a log that only differs by timestamp must pass, a changed
catalog value must fail, and a ZIP-only results directory must describe the
same artifacts as the loose files it was built from.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits

from scripts import capture_golden_baselines as golden

CSV_TEXT = "id,ra,dec,mag,sigma_mag\n1,150.1,2.5,14.2,0.01\n2,150.2,2.6,15.7,0.02\n"

LOG_TEXT = (
    "[2026-11-27 10:00:00] RPP v1.9.0 - analysis started\n"
    "Reading C:\\Users\\alice\\rpp_session\\image.fits\n"
    "Processing took 12.4 s\n"
    "Memory usage: 1.8 GB\n"
    "Temporary file .rpp-wcs-ab12cd.fits removed\n"
    "session_9f8e7d6c5b4a closed\n"
    "Found 2 sources\n"
)


@pytest.fixture
def results_dir(tmp_path: Path) -> Path:
    """A miniature results directory with one artifact of each mode."""
    directory = tmp_path / "results"
    directory.mkdir()
    (directory / "image_catalog.csv").write_text(CSV_TEXT, encoding="utf-8")
    (directory / "image.log").write_text(LOG_TEXT, encoding="utf-8")
    (directory / "image_plot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    _write_fits(directory / "image_wcs.fits")
    return directory


def _write_fits(
    path: Path,
    *,
    extra_cards: dict[str, object] | None = None,
    offset: float = 0.0,
) -> None:
    header = fits.Header()
    header["FILTER"] = "r"
    header["CTYPE1"] = "RA---TAN"
    header["CRVAL1"] = 150.1
    header["CRVAL2"] = 2.5
    for key, value in (extra_cards or {}).items():
        header[key] = value
    data = np.arange(16, dtype=np.float64).reshape(4, 4) + offset
    fits.PrimaryHDU(data=data, header=header).writeto(path, overwrite=True)


def _copy_results(source: Path, target: Path) -> Path:
    target.mkdir()
    for path in source.iterdir():
        (target / path.name).write_bytes(path.read_bytes())
    return target


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def test_capture_describes_every_artifact(results_dir: Path) -> None:
    payload = golden.build_payload("demo", results_dir)

    assert set(payload["artifacts"]) == {
        "image_catalog.csv",
        "image.log",
        "image_plot.png",
        "image_wcs.fits",
    }
    modes = {name: art["mode"] for name, art in payload["artifacts"].items()}
    assert modes == {
        "image_catalog.csv": "csv",
        "image.log": "text",
        "image_plot.png": "exact",
        "image_wcs.fits": "fits",
    }
    assert payload["artifacts"]["image_catalog.csv"]["detail"]["rows"] == 2


def test_capture_refuses_to_overwrite_without_force(
    results_dir: Path, tmp_path: Path
) -> None:
    payload = golden.build_payload("demo", results_dir)
    target = tmp_path / "baselines" / "demo.json"

    golden.write_baseline(payload, target)
    with pytest.raises(FileExistsError):
        golden.write_baseline(payload, target)
    golden.write_baseline(payload, target, force=True)
    assert json.loads(target.read_text(encoding="utf-8"))["label"] == "demo"


def test_extra_fits_is_included(results_dir: Path, tmp_path: Path) -> None:
    extra = tmp_path / "private_wcs.fits"
    _write_fits(extra)
    payload = golden.build_payload("demo", results_dir, [extra])

    assert "private_wcs.fits" in payload["artifacts"]
    assert "image_wcs.fits" in payload["artifacts"]


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def test_identical_run_matches(results_dir: Path) -> None:
    payload = golden.build_payload("demo", results_dir)
    assert golden.verify_payload(payload, results_dir) == []


def test_log_normalisation_ignores_when_and_where(
    results_dir: Path, tmp_path: Path
) -> None:
    payload = golden.build_payload("demo", results_dir)
    copy = _copy_results(results_dir, tmp_path / "copy")
    (copy / "image.log").write_text(
        "[2027-01-02 03:04:05] RPP v1.9.0 - analysis started\n"
        "Reading /home/bob/rpp_session/image.fits\n"
        "Processing took 3.1 s\n"
        "Memory usage: 2.4 GB\n"
        "Temporary file .rpp-wcs-zz99yy.fits removed\n"
        "session_aabbccddeeff closed\n"
        "Found 2 sources\n",
        encoding="utf-8",
    )

    assert golden.verify_payload(payload, copy) == []


def test_fits_bookkeeping_cards_are_ignored(
    results_dir: Path, tmp_path: Path
) -> None:
    payload = golden.build_payload("demo", results_dir)
    copy = _copy_results(results_dir, tmp_path / "copy")
    _write_fits(copy / "image_wcs.fits", extra_cards={"DATE": "2027-01-02"})

    assert golden.verify_payload(payload, copy) == []


def test_changed_catalog_value_fails(results_dir: Path, tmp_path: Path) -> None:
    payload = golden.build_payload("demo", results_dir)
    copy = _copy_results(results_dir, tmp_path / "copy")
    (copy / "image_catalog.csv").write_text(
        CSV_TEXT.replace("14.2", "14.3"), encoding="utf-8"
    )

    problems = golden.verify_payload(payload, copy)

    assert any(line.startswith("image_catalog.csv: content differs") for line in problems)


def test_changed_pixel_data_fails(results_dir: Path, tmp_path: Path) -> None:
    payload = golden.build_payload("demo", results_dir)
    copy = _copy_results(results_dir, tmp_path / "copy")
    _write_fits(copy / "image_wcs.fits", offset=1.0)

    problems = golden.verify_payload(payload, copy)

    assert any(line.startswith("image_wcs.fits: content differs") for line in problems)


def test_missing_and_extra_artifacts_are_reported(
    results_dir: Path, tmp_path: Path
) -> None:
    payload = golden.build_payload("demo", results_dir)
    copy = _copy_results(results_dir, tmp_path / "copy")
    (copy / "image_plot.png").unlink()
    (copy / "unexpected.txt").write_text("hello", encoding="utf-8")

    problems = golden.verify_payload(payload, copy)

    assert "missing artifact: image_plot.png" in problems
    assert "unexpected artifact: unexpected.txt" in problems


# ---------------------------------------------------------------------------
# ZIP handling and tolerant comparison
# ---------------------------------------------------------------------------


def test_zip_members_are_flattened_to_bare_filenames(
    results_dir: Path, tmp_path: Path
) -> None:
    payload = golden.build_payload("demo", results_dir)
    zipped = tmp_path / "zipped"
    zipped.mkdir()
    with zipfile.ZipFile(zipped / "image_20261127_100000.zip", "w") as archive:
        archive.writestr("image_catalog.csv", CSV_TEXT)
        archive.writestr("image.log", LOG_TEXT)

    problems = golden.verify_payload(payload, zipped)

    assert "image_catalog.csv: content differs" not in problems
    assert "image.log: content differs" not in problems
    assert "missing artifact: image_plot.png" in problems
    assert "missing artifact: image_wcs.fits" in problems


def test_compare_tolerates_small_numeric_changes(
    results_dir: Path, tmp_path: Path
) -> None:
    copy = _copy_results(results_dir, tmp_path / "copy")
    (copy / "image_catalog.csv").write_text(
        CSV_TEXT.replace("14.2", "14.200001"), encoding="utf-8"
    )

    strict = golden.compare_results(results_dir, copy)
    tolerant = golden.compare_results(results_dir, copy, rtol=1e-3)

    assert any("image_catalog.csv" in line for line in strict)
    assert tolerant == []


def test_compare_reports_row_count_changes(results_dir: Path, tmp_path: Path) -> None:
    copy = _copy_results(results_dir, tmp_path / "copy")
    (copy / "image_catalog.csv").write_text(
        CSV_TEXT + "3,150.3,2.7,16.9,0.03\n", encoding="utf-8"
    )

    problems = golden.compare_results(results_dir, copy)

    assert any("row count 2 -> 3" in line for line in problems)


def test_cli_round_trip(
    results_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    baseline = tmp_path / "baselines" / "demo.json"

    assert (
        golden.main(
            [
                "capture",
                "--label",
                "demo",
                "--results",
                str(results_dir),
                "--out",
                str(baseline.parent),
            ]
        )
        == 0
    )
    assert baseline.is_file()

    assert (
        golden.main(
            ["verify", "--baseline", str(baseline), "--results", str(results_dir)]
        )
        == 0
    )
    assert "OK" in capsys.readouterr().out

    (results_dir / "image_plot.png").write_bytes(b"different")
    assert (
        golden.main(
            ["verify", "--baseline", str(baseline), "--results", str(results_dir)]
        )
        == 1
    )
