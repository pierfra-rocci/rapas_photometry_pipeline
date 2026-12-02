"""UI-level checks that the interactive page follows the uploaded FILTER header.

``pages/app.py`` is driven through ``streamlit.testing.v1.AppTest`` so these
tests exercise the real sidebar widget and the rerun that reveals the
preselected band, not just the header-to-band helper.
"""

import io
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from streamlit.testing.v1 import AppTest


APP = Path(__file__).resolve().parents[1] / "pages" / "app.py"


def _fits_bytes(filter_name: str) -> bytes:
    hdu = fits.PrimaryHDU(np.arange(120, dtype=np.int16).reshape(10, 12))
    hdu.header["FILTER"] = filter_name
    hdu.header["INSTRUME"] = "SYNTHCAM"
    buffer = io.BytesIO()
    fits.HDUList([hdu]).writeto(buffer)
    return buffer.getvalue()


def _page() -> AppTest:
    page = AppTest.from_file(str(APP))
    page.session_state["logged_in"] = True
    page.session_state["username"] = "synthetic"
    page.session_state["user_id"] = 9
    page.session_state["stale_files_cleaned"] = True
    page.run(timeout=120)
    assert not page.exception
    return page


def _band_selectbox(page: AppTest):
    for box in page.selectbox:
        if box.label == "Filter Band":
            return box
    raise AssertionError("the sidebar has no Filter Band selectbox")


def _stored_band(page: AppTest) -> str:
    return page.session_state["analysis_parameters"]["filter_band"]


def _upload(page: AppTest, filter_name: str) -> AppTest:
    return page.file_uploader[0].upload(
        "frame.fits", _fits_bytes(filter_name)
    ).run(timeout=120)


@pytest.mark.parametrize(
    ("filter_value", "label", "field"),
    [
        ("RAPAS A", "RAPAS_G", "phot_g_mean_mag"),
        ("RAPAS C", "RAPAS_GRP", "phot_rp_mean_mag"),
        ("RAPAS_GRP", "RAPAS_GRP", "phot_rp_mean_mag"),
        ("R", "R (Johnson-Cousins)", "r_jkc_mag"),
        ("Cousins R", "R (Johnson-Cousins)", "r_jkc_mag"),
        ("rsdss", "r (SDSS)", "rmag"),
        ("r_sdss", "r (SDSS)", "rmag"),
    ],
)
def test_upload_selects_the_band_named_by_the_header(
    filter_value: str, label: str, field: str
) -> None:
    """The sidebar band and the stored parameter both follow the FILTER header."""
    page = _upload(_page(), filter_value)

    assert not page.exception
    assert _band_selectbox(page).value == label
    assert _stored_band(page) == field


def test_unmapped_filter_header_keeps_the_current_band() -> None:
    """A header the page cannot map leaves the default selection untouched."""
    page = _upload(_page(), "MYSTERY")

    assert not page.exception
    assert _band_selectbox(page).value == "RAPAS_G"
    assert _stored_band(page) == "phot_g_mean_mag"


def test_manual_band_choice_survives_the_preselect_rerun() -> None:
    """A band chosen after the upload wins over the header on later reruns."""
    page = _upload(_page(), "RAPAS C")
    assert _band_selectbox(page).value == "RAPAS_GRP"

    _band_selectbox(page).set_value("RAPAS_G").run(timeout=120)
    assert not page.exception
    assert _stored_band(page) == "phot_g_mean_mag"

    page.run(timeout=120)
    assert not page.exception
    assert _band_selectbox(page).value == "RAPAS_G"
    assert _stored_band(page) == "phot_g_mean_mag"
