import os
import shutil
import threading
import zipfile
import gzip
import base64
import json
import warnings
from contextlib import ExitStack
from datetime import datetime
from io import BytesIO
from typing import Any

# Third-Party Imports
import streamlit as st
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from astropy.io import fits

# Local Application Imports
from src.tools_pipeline import (
    fix_header,
    get_filter_prefix,
    get_prefixed_photometry_column,
)
from src.utils import (
    write_to_log,
    ensure_session_output_directory,
    session_tmp_directory,
    ensure_source_ids,
    select_fits_image_hdu,
)

warnings.filterwarnings("ignore")

# HiPS survey roots and the alternative servers listed by CDS
# (https://cds.unistra.fr/ -> "HiPS surveys"). A survey ID is resolved to its
# CDS root for the availability probe, and the mirrors are tried before the
# viewer switches to a different survey.
ALADIN_HIPS_SURVEY_ROOTS = {
    "CDS/P/DSS2/color": "https://alasky.cds.unistra.fr/DSS/DSSColor",
    "CDS/P/DSS2/red": "https://alasky.cds.unistra.fr/DSS/DSS2Merged",
    "CDS/P/2MASS/color": "https://alasky.cds.unistra.fr/2MASS/Color",
    "CDS/P/SDSS9/color": "https://alasky.cds.unistra.fr/SDSS/DR9/color",
    "CDS/P/PanSTARRS/DR1/color-i-r-g": (
        "https://alasky.cds.unistra.fr/PanSTARRS/DR1/color-i-r-g"
    ),
    "CDS/P/allWISE/color": "https://alasky.cds.unistra.fr/allWISE/color",
}

ALADIN_HIPS_SURVEY_MIRRORS = {
    "CDS/P/DSS2/color": (
        "https://skies.esac.esa.int/DSSColor",
        "https://stpubdata.s3.us-east-1.amazonaws.com/mast/skybackgrounds/DSSColor",
        "https://casda.csiro.au/hips/DSS2/color",
        "https://hips.china-vo.org/m/CDS_P_DSS2_color",
    ),
    "CDS/P/2MASS/color": (
        "https://skies.esac.esa.int/2MASSColor",
        "https://casda.csiro.au/hips/2MASS/Color",
        "https://hips.china-vo.org/m/CDS_P_2MASS_color",
    ),
    "CDS/P/SDSS9/color": (
        "https://skies.esac.esa.int/SDSS9Color",
        "https://hips.china-vo.org/m/CDS_P_SDSS9_color",
    ),
    "CDS/P/PanSTARRS/DR1/color-i-r-g": (
        "https://stpubdata.s3.us-east-1.amazonaws.com/mast/skybackgrounds/PanSTARRS",
    ),
    "CDS/P/allWISE/color": (
        "https://skies.esac.esa.int/AllWISEColor",
        "https://hips.china-vo.org/m/CDS_P_allWISE_color",
    ),
}


@st.cache_data(ttl=300, show_spinner=False)
def _gaia_server_available() -> bool:
    """Check Gaia service availability with a short TTL cache."""
    from astroquery.gaia import Gaia

    from src.catalog_mirrors import query_gaia_with_fallback

    # A table-list request is not portable to the Heidelberg mirror (its TAP
    # /tables document lacks the eSA TAP+ column flags astroquery parses), so
    # probe with a one-row query that both endpoints answer.
    query_gaia_with_fallback(Gaia, "SELECT TOP 1 source_id FROM gaiadr3.gaia_source")
    return True


def try_gaia_server():
    """Check if Gaia server is reachable."""
    try:
        # Try a simple query to check if the server is responding.
        return _gaia_server_available()
    except Exception:
        st.warning(
            "⚠️ Unable to reach GAIA Server through Astroquery. \n"
            "The Server may be down or under maintenance. Please try again later !"
        )
        return False


@st.cache_data(show_spinner=False)
def load_tutorial_text(tutorial_file: str) -> str:
    """Load and cache tutorial markdown from the docs directory."""
    with open(os.path.join("docs", tutorial_file), "r", encoding="utf-8") as handle:
        return handle.read()


def _safe_unlink_session_path(path_key: str) -> None:
    """Delete a session file if present and remove the session key."""
    if path_key in st.session_state:
        try:
            path = st.session_state[path_key]
            if path and os.path.exists(path):
                os.unlink(path)
        except Exception:
            pass
        del st.session_state[path_key]


def _remove_session_dirs() -> None:
    """Delete this session's private temp and work folders (never the user's)."""
    session_id = st.session_state.get("session_id")
    if not session_id:
        return
    user_id = st.session_state.get("user_id")
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return
    for getter in (session_tmp_directory, ensure_session_output_directory):
        try:
            path = getter(user_id, session_id)
            if os.path.basename(path).startswith("work_"):
                shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass


def clear_all_caches():
    """Reset this session's upload and analysis state.

    Only the calling session is affected: no global Streamlit cache is cleared,
    so other users' running analyses are left alone.
    """
    try:
        _safe_unlink_session_path("uploaded_temp_path")
        _safe_unlink_session_path("science_file_path")
        _remove_session_dirs()

        # Drop the old uploader widget and rotate the key so a fresh, empty
        # uploader is created in a single press.
        for key in [
            k for k in st.session_state.keys() if k.startswith("science_uploader")
        ]:
            del st.session_state[key]
        st.session_state["upload_generation"] = (
            st.session_state.get("upload_generation", 0) + 1
        )

        if "files_loaded" in st.session_state:
            st.session_state["files_loaded"] = {"science_file": None}

        for key in (
            "uploaded",
            "uploaded_bytes",
            "uploaded_name",
            "preview_header",
            "calibrated_header",
            "final_phot_table",
            "epsf_model",
            "epsf_photometry_result",
            "log_buffer",
            "log_summary_written",
            "last_saved_log_content",
            "last_result_zip_path",
            "stored_fits_filename",
            "has_wcs",
            "wcs_obj",
            "proceed_without_wcs",
            "manual_ra",
            "manual_dec",
            "valid_ra",
            "valid_dec",
            "mean_fwhm_pixel",
            "pixel_size_arcsec",
            "archived_selected_zip",
            "archived_selected_zip_data",
        ):
            st.session_state.pop(key, None)

        # A leftover True flag would auto-start an analysis on the next upload.
        st.session_state["run_analysis_pipeline"] = False
        if "run_photometry_pipeline" in st.session_state:
            st.session_state["run_photometry_pipeline"] = False
        st.session_state["base_filename"] = "photometry"
    except Exception as e:
        st.error(f"Error resetting analysis: {e}")
        return
    st.rerun()


def load_fits_data(_file):
    """
    Load image data and header from a FITS file with robust error handling.

    Handles multiple FITS formats including multi-extension files, data cubes,
    and RGB images. For multi-dimensional data, extracts a 2D plane.

    Parameters
    ----------
    file : Streamlit UploadedFile
        FITS file object from Streamlit file uploader

    Returns
    -------
    tuple
        (image_data, header) where:
        - image_data: 2D numpy array of pixel values, or None if loading failed
        - header: FITS header dictionary, or None if loading failed

    Notes
    -----
    - For multi-extension FITS files, uses the first nonempty numeric image HDU,
    preferring the primary HDU. Tables and one-dimensional arrays are skipped.
    - For 3D data (RGB or data cube), extracts the first 2D plane with appropriate warnings.
    - For higher dimensional data, takes the first slice along all extra dimensions.
    """
    if _file is None:
        return None, None

    # Read bytes and guard against empty uploads. Reading happens outside the
    # cache and the cache key is the file content, so two different uploads can
    # never share a cached result.
    try:
        try:
            _file.seek(0)
        except Exception:
            pass
        file_content = _file.read()
    except Exception as e:
        st.error(f"Failed to read uploaded file: {e}")
        return None, None

    if not file_content:
        st.error("Uploaded FITS file is empty.")
        return None, None

    data, header, messages = _parse_fits_bytes(file_content)

    # UI messages and log writes are replayed here, in the calling session: the
    # cached parser must stay free of per-session side effects, otherwise only the
    # first session to see a given file would get them.
    log_buffer = st.session_state.get("log_buffer")
    for ui, log_level, text in messages:
        if log_buffer and log_level:
            write_to_log(log_buffer, text, level=log_level)
        if ui == "error":
            st.error(text)
        elif ui == "warning":
            st.warning(text)
        elif ui == "info":
            st.info(text)
    return data, header


@st.cache_data(show_spinner=False)
def _parse_fits_bytes(
    file_content: bytes,
) -> tuple[
    np.ndarray | None, fits.Header | None, list[tuple[str | None, str | None, str]]
]:
    """Parse FITS bytes into ``(image_data, header, messages)``; cached by content.

    Pure function: ``messages`` is a list of ``(ui, log_level, text)`` for the
    caller to display (ui: error/warning/info/None) and log (log_level or None).
    """
    messages: list[tuple[str | None, str | None, str]] = []
    if not file_content:
        return None, None, messages

    streams = ExitStack()
    try:
        buffer = streams.enter_context(BytesIO(file_content))
        input_stream = (
            streams.enter_context(gzip.GzipFile(fileobj=buffer, mode="rb"))
            if file_content.startswith(b"\x1f\x8b")
            else buffer
        )
        hdul = fits.open(input_stream, mode="readonly", memmap=False)
    except OSError as e:
        streams.close()
        messages.append(("error", None, f"Invalid or corrupt FITS file: {e}"))
        return None, None, messages
    except Exception as e:
        streams.close()
        messages.append(("error", None, f"Error opening FITS file: {e}"))
        return None, None, messages

    try:
        hdul.verify("fix")
        image_index = select_fits_image_hdu(hdul)
        if image_index is None:
            messages.append(
                (
                    "info",
                    "INFO",
                    "No supported numeric image data found in the FITS file.",
                )
            )
            return None, None, messages
        image_hdu = hdul[image_index]
        if not isinstance(
            image_hdu, (fits.PrimaryHDU, fits.ImageHDU, fits.CompImageHDU)
        ):
            raise TypeError("Selected FITS HDU is not an image")
        data = image_hdu.data
        if data is None:
            raise ValueError("Selected FITS image contains no data")
        header = image_hdu.header
        if image_index:
            messages.append(
                (
                    "info",
                    "INFO",
                    f"Using image data from HDU #{image_index}; earlier HDUs contain no supported image.",
                )
            )

        if len(data.shape) == 3:
            if data.shape[0] == 3 or data.shape[0] == 4:
                messages.append(("info", None, "Using first color channel."))
                data = data[0]
            elif data.shape[2] == 3 or data.shape[2] == 4:
                messages.append(("info", None, "Using first color channel."))
                data = data[:, :, 0]
            else:
                data = data[0]
        elif len(data.shape) > 3:
            messages.append(
                (
                    "info",
                    None,
                    f"Data has {len(data.shape)} dimensions. Using first slice only.",
                )
            )
            sliced_data = data
            while len(sliced_data.shape) > 2:
                sliced_data = sliced_data[0]
            data = sliced_data

        try:
            fixed_header, log_messages = fix_header(header)
            if not isinstance(fixed_header, fits.Header):
                raise TypeError("Header repair did not return a FITS header")
            header = fixed_header
            for msg in log_messages:
                level, _, message = msg.partition(":")
                level = level.strip()
                messages.append(
                    ("warning" if level == "WARNING" else None, level, message.strip())
                )
        except Exception as fix_error:
            messages.append(
                (
                    "info",
                    None,
                    f"Header fixing encountered an issue: {str(fix_error)}",
                )
            )
            messages.append(
                (None, "INFO", f"Header fixing failed: {str(fix_error)}")
            )

        return data, header, messages

    except Exception as e:
        messages.append(("error", None, f"Error loading FITS file: {str(e)}"))
        return None, None, messages
    finally:
        try:
            hdul.close()
        except Exception as close_error:
            messages.append(
                ("info", "INFO", f"Could not close FITS file: {close_error}")
            )
        finally:
            streams.close()


def build_transient_aladin_sources(
    transient_table: pd.DataFrame | None,
    filter_band: str | None = None,
) -> list[dict]:
    """Convert the transient candidates table into Aladin marker dictionaries.

    Each entry holds ``ra``/``dec`` (degrees), a display ``label`` built from
    the catalogue ``id`` (``T<n>`` when the candidate has no catalogue row),
    and the PSF magnitude / error when available. Rows without valid
    coordinates are skipped.
    """
    if (
        not isinstance(transient_table, pd.DataFrame)
        or transient_table.empty
        or "ra" not in transient_table.columns
        or "dec" not in transient_table.columns
    ):
        return []

    mag_col = get_prefixed_photometry_column("psf_mag", filter_band)
    err_col = get_prefixed_photometry_column("psf_mag_err", filter_band)
    if mag_col not in transient_table.columns:
        mag_col = "psf_mag"
    if err_col not in transient_table.columns:
        err_col = "psf_mag_err"

    def _num(row, col):
        if col not in transient_table.columns:
            return None
        value = pd.to_numeric(row[col], errors="coerce")
        return float(value) if pd.notna(value) else None

    sources = []
    for number, (_, row) in enumerate(transient_table.iterrows(), start=1):
        ra = pd.to_numeric(row["ra"], errors="coerce")
        dec = pd.to_numeric(row["dec"], errors="coerce")
        if pd.isna(ra) or pd.isna(dec):
            continue
        catalog_id = row["id"] if "id" in transient_table.columns else None
        has_id = catalog_id is not None and pd.notna(catalog_id)
        if has_id:
            try:
                catalog_id = str(int(float(catalog_id)))
            except (ValueError, TypeError):
                catalog_id = str(catalog_id)
        sources.append(
            {
                "ra": float(ra),
                "dec": float(dec),
                "label": catalog_id if has_id else f"T{number}",
                "candidate_number": number,
                "psf_mag": _num(row, mag_col),
                "psf_mag_err": _num(row, err_col),
            }
        )
    return sources


def display_catalog_in_aladin(
    final_table: pd.DataFrame,
    ra_center: float,
    dec_center: float,
    fov: float = 1.5,
    ra_col: str = "ra",
    dec_col: str = "dec",
    mag_col: str = "psf_mag",
    alt_mag_col: str = "aperture_mag_1_1",
    catalog_col: str = "catalog_matches",
    id_cols: list[str] = ["simbad_main_id", "aavso_Name"],
    fallback_id_prefix: str = "Source",
    survey: str = "CDS/P/DSS2/color",
    fallback_survey: str = "CDS/P/DSS2/red",
    filter_band: str | None = None,
    transient_table: pd.DataFrame | None = None,
) -> None:
    """
    Display a DataFrame catalog in an embedded Aladin Lite interactive sky viewer.
    This function creates an interactive astronomical image with catalog overlay
    that allows exploring detected sources and their cross-matches.

    Parameters
    ----------
    final_table : pandas.DataFrame
        DataFrame containing catalog data with coordinates and photometry
    ra_center : float
        Right Ascension center coordinate for the Aladin view (degrees)
    dec_center : float
        Declination center coordinate for the Aladin view (degrees)
    fov : float, optional
        Initial field of view in degrees, default=1.5
    ra_col : str, optional
        Name of the column containing Right Ascension values, default='ra'
    dec_col : str, optional
        Name of the column containing Declination values, default='dec'
    mag_col : str, optional
        Name of the primary magnitude column, default='psf_mag'
    alt_mag_col : str, optional
        Name of an alternative (preferred) magnitude column, default='aperture_mag'
    catalog_col : str, optional
        Name of the column containing catalog match information, default='catalog_matches'
    id_cols : list[str], optional
        List of column names (in order of preference) to use for source identifiers
    fallback_id_prefix : str, optional
        Prefix to use for source names if no ID is found, default="Source"
    survey : str, optional
        The initial sky survey to display in Aladin Lite, default="CDS/P/DSS2/color"
    fallback_survey : str, optional
        Second HiPS switched to when the base survey and its CDS-listed mirror
        servers cannot be loaded, default="CDS/P/DSS2/red". The default surveys
        and full HiPS URLs can be checked via their ``properties`` documents.
    transient_table : pandas.DataFrame, optional
        Transient candidates (``ra``/``dec`` and optionally ``id``/PSF
        magnitude); drawn as yellow stars in a dedicated overlay so they can be
        checked visually.

    Notes
    -----
    The function creates an interactive HTML component embedded in Streamlit that
    shows a DSS image of the field with catalog sources overlaid as interactive markers.
    Each marker shows a popup with detailed source information when clicked.
    A source-coordinate table remains available if the viewer or imagery fails.

    Handles errors gracefully and provides feedback in the Streamlit interface
    if any issues occur.
    """
    if not (
        isinstance(ra_center, (int, float)) and isinstance(dec_center, (int, float))
    ):
        st.error("Missing or invalid center coordinates (RA/Dec) for Aladin display.")
        return

    if not isinstance(final_table, pd.DataFrame) or final_table.empty:
        st.info("Input table is empty or not a DataFrame. Cannot display in Aladin.")
        return

    if ra_col not in final_table.columns or dec_col not in final_table.columns:
        st.error(
            f"Required columns '{ra_col}' or '{dec_col}' not found in the DataFrame."
        )
        return

    # The ID shown in the popup is the ``id`` column (first column of the
    # exported CSV/VOT files); create it when the table does not have one yet.
    final_table = ensure_source_ids(final_table)

    filter_prefix = get_filter_prefix(filter_band)
    if filter_prefix:
        prefixed_mag_col = f"{filter_prefix}_{mag_col}"
        prefixed_alt_mag_col = f"{filter_prefix}_{alt_mag_col}"
        if prefixed_mag_col in final_table.columns:
            mag_col = prefixed_mag_col
        if prefixed_alt_mag_col in final_table.columns:
            alt_mag_col = prefixed_alt_mag_col

    catalog_sources = []
    required_cols = {ra_col, dec_col}
    catalog_id_cols = {
        "simbad_main_id",
        "aavso_Name",
        "astrocolibri_name",
        "tns_name",
        "skybot_NAME",
        "qso_name",
        "pc10_name",
    }
    optional_cols = {mag_col, alt_mag_col, catalog_col, "id"}.union(
        set(id_cols), catalog_id_cols
    )
    available_cols = set(final_table.columns)

    present_optional_cols = optional_cols.intersection(available_cols)
    cols_to_iterate = list(required_cols.union(present_optional_cols))

    for idx, row in final_table[cols_to_iterate].iterrows():
        ra_val = row[ra_col]
        dec_val = row[dec_col]
        if pd.notna(ra_val) and pd.notna(dec_val):
            try:
                source = {"ra": float(ra_val), "dec": float(dec_val)}
            except (ValueError, TypeError):
                continue

            psf_mag = None
            aperture_mag = None

            # Get PSF magnitude
            if mag_col in present_optional_cols and pd.notna(row[mag_col]):
                try:
                    psf_mag = float(row[mag_col])
                    source["psf_mag"] = psf_mag
                except (ValueError, TypeError):
                    pass

            # Get aperture magnitude (try multiple aperture columns)
            # Exclude error columns (which contain "err" anywhere in the name)
            aperture_mag_prefix = (
                f"{filter_prefix}_aperture_mag_" if filter_prefix else "aperture_mag_"
            )
            aperture_mag_cols = [
                col
                for col in final_table.columns
                if col.startswith(aperture_mag_prefix) and "err" not in col
            ]
            if not aperture_mag_cols:
                aperture_mag_cols = [
                    col
                    for col in final_table.columns
                    if col.startswith("aperture_mag_") and "err" not in col
                ]
            for ap_col in aperture_mag_cols:
                if ap_col in final_table.columns:
                    val = final_table.loc[idx, ap_col]
                    if pd.notna(val):
                        try:
                            aperture_mag = float(val)
                            source["aperture_mag"] = aperture_mag
                            break
                        except (ValueError, TypeError):
                            continue

            # Handle catalog matches - collect individual catalog IDs
            catalog_matches = {}

            # SIMBAD matches
            if "simbad_main_id" in present_optional_cols and pd.notna(
                row["simbad_main_id"]
            ):
                simbad_id = str(row["simbad_main_id"]).strip()
                if simbad_id and simbad_id not in ["", "nan", "None"]:
                    catalog_matches["SIMBAD"] = simbad_id

            # AAVSO VSX matches (variable stars)
            if "aavso_Name" in present_optional_cols and pd.notna(row["aavso_Name"]):
                aavso_name = str(row["aavso_Name"]).strip()
                if aavso_name and aavso_name not in ["", "nan", "None"]:
                    catalog_matches["AAVSO"] = aavso_name

            # Astro-Colibri matches
            if "astrocolibri_name" in present_optional_cols and pd.notna(
                row["astrocolibri_name"]
            ):
                colibri_name = str(row["astrocolibri_name"]).strip()
                if colibri_name and colibri_name not in ["", "nan", "None"]:
                    catalog_matches["Astro-Colibri"] = colibri_name

            # TNS (Transient Name Server) matches
            if "tns_name" in present_optional_cols and pd.notna(row["tns_name"]):
                tns_name = str(row["tns_name"]).strip()
                if tns_name and tns_name not in ["", "nan", "None"]:
                    catalog_matches["TNS"] = tns_name

            # Quasar matches
            if "qso_name" in present_optional_cols and pd.notna(row["qso_name"]):
                qso_name = str(row["qso_name"]).strip()
                if qso_name and qso_name not in ["", "nan", "None"]:
                    catalog_matches["QSO"] = qso_name

            if "skybot_NAME" in present_optional_cols and pd.notna(row["skybot_NAME"]):
                skybot_name = str(row["skybot_NAME"]).strip()
                if skybot_name and skybot_name not in ["", "nan", "None"]:
                    catalog_matches["SkyBoT"] = skybot_name

            if "pc10_name" in present_optional_cols and pd.notna(row["pc10_name"]):
                pc10_name = str(row["pc10_name"]).strip()
                if pc10_name and pc10_name not in ["", "nan", "None"]:
                    catalog_matches["10 Parsec"] = pc10_name

            # GAIA matches (if calibration star)
            if "gaia_calib_star" in present_optional_cols and row.get(
                "gaia_calib_star", False
            ):
                catalog_matches["GAIA"] = "Calibration Star"

            source["catalog_matches"] = catalog_matches
            source["is_astrocolibri"] = "Astro-Colibri" in catalog_matches
            source_id = f"{fallback_id_prefix} {idx + 1}"

            # First, check if there's an "id" column in the table
            if "id" in final_table.columns and pd.notna(row.get("id")):
                id_value = str(row["id"]).strip()
                if id_value and id_value not in ["nan", "None", ""]:
                    source_id = f"ID: {id_value}"

            elif id_cols:
                for id_col in id_cols:
                    if id_col in present_optional_cols and pd.notna(row[id_col]):
                        id_value = str(row[id_col]).strip()
                        if id_value and id_value not in ["nan", "None", ""]:
                            source_id = id_value
                            break

            source["name"] = source_id
            source["source_number"] = idx + 1

            # Add the raw ID value separately for display in popup
            if "id" in final_table.columns and pd.notna(row.get("id")):
                source["catalog_id"] = str(row["id"])

            catalog_sources.append(source)

    if not catalog_sources:
        st.warning("No valid sources with RA/Dec found in the table to display.")
        return

    with st.spinner("Loading Aladin Lite viewer..."):
        try:
            try:
                sources_json_b64 = base64.b64encode(
                    json.dumps(catalog_sources).encode("utf-8")
                ).decode("utf-8")
            except Exception as e:
                st.error(f"Failed to encode catalog data: {str(e)}")
                return

            transient_sources = build_transient_aladin_sources(
                transient_table, filter_band
            )
            transients_json_b64 = base64.b64encode(
                json.dumps(transient_sources).encode("utf-8")
            ).decode("utf-8")
            coordinates_html = pd.DataFrame(catalog_sources)[
                ["name", "ra", "dec"]
            ].to_html(index=False, escape=True)
            survey_json = json.dumps(survey).replace("<", "\\u003c")
            fallback_survey_json = json.dumps(fallback_survey).replace("<", "\\u003c")
            survey_roots_json = json.dumps(ALADIN_HIPS_SURVEY_ROOTS).replace(
                "<", "\\u003c"
            )
            # Key the mirrors by survey ID and by CDS root URL, so a caller that
            # passes a full HiPS URL gets the same fallbacks.
            survey_mirrors = dict(ALADIN_HIPS_SURVEY_MIRRORS)
            for survey_id, mirror_urls in ALADIN_HIPS_SURVEY_MIRRORS.items():
                survey_root = ALADIN_HIPS_SURVEY_ROOTS.get(survey_id)
                if survey_root:
                    survey_mirrors[survey_root] = mirror_urls
            survey_mirrors_json = json.dumps(survey_mirrors).replace("<", "\\u003c")

            html_content = f"""
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, height=device-height, initial-scale=1.0, user-scalable=no">
    <title>Aladin Lite v3</title>
</head>
<body>
    <div id="aladin-lite-status" style="padding:6px 8px; font:13px Arial,sans-serif; color:#8a1c1c;"></div>
    <details id="aladin-lite-coordinates" style="display:none;">
        <summary>Source coordinates (available without Aladin)</summary>
        <div style="max-height:200px;overflow:auto;">{coordinates_html}</div>
    </details>
    <div id="aladin-lite-div" style="width:100%;height:550px;"></div>
    <script type="text/javascript">
        function aladinShowProblem(message) {{
            let box = document.getElementById('aladin-lite-status');
            if (box) {{ box.textContent = message; }}
            // Only reveal the offline coordinate table when something visible
            // needs explaining; a viewer that loaded fine shows no extra text.
            let coordinates = document.getElementById('aladin-lite-coordinates');
            if (coordinates && coordinates.style) {{
                coordinates.style.display = '';
            }}
            console.error('[RPP Aladin] ' + message);
        }}
        function aladinWithTimeout(promise, message) {{
            let timer;
            const timeout = new Promise((_, reject) => {{
                timer = setTimeout(() => reject(new Error(message)), 8000);
            }});
            return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
        }}
        // Aladin formats its coordinate label (the readout under the view) by
        // rounding degrees, minutes and seconds independently, so a field
        // centre of 1.99999 degrees is printed as "+01 59 60.0" instead of
        // rolling the 60 arcseconds over into the next minute.
        function aladinSexagesimal(value, prec, plus) {{
            const sign = value < 0 ? '-' : (plus ? '+' : '');
            if (!isFinite(value)) return sign + 'NaN';
            // Aladin precision codes: 1 deg, 2 deg.d, 3 deg min, 4 deg min.d,
            // 5 deg min sec, 6-8 deg min sec with 1..3 decimals.
            const ticks = prec <= 5
                ? [0, 3600, 360, 60, 6, 1][prec]
                : Math.pow(10, prec - 5);
            // Round the whole angle at the displayed precision *before*
            // splitting it, so 59.96" really becomes the next minute.
            const total = Math.round(Math.abs(value) * 3600 * ticks) / ticks;
            const degrees = Math.floor(total / 3600);
            const rest = total - degrees * 3600;
            const minutes = Math.floor(rest / 60);
            const seconds = rest - minutes * 60;
            if (prec <= 1) return sign + String(Math.round(total / 3600));
            if (prec === 2) return sign + (total / 3600).toFixed(1);
            if (prec === 3) return sign + degrees + ' ' + Math.round(rest / 60);
            if (prec === 4) return sign + degrees + ' ' + (rest / 60).toFixed(1);
            if (prec === 5) return sign + degrees + ' ' + minutes + ' ' + Math.round(seconds);
            const pad = (number) => (number < 10 ? '0' + number : String(number));
            return sign + pad(degrees) + ' ' + pad(minutes) + ' ' +
                (seconds < 10 ? '0' : '') + seconds.toFixed(prec - 5);
        }}
        function aladinFixCoordinateLabels(api) {{
            if (!api || typeof api.coo !== 'function') return;
            let proto;
            try {{
                // A.coo() returns an instance of the same Coo class the
                // coordinate label uses, so its prototype is the shared one.
                proto = Object.getPrototypeOf(api.coo(0, 0, 6));
            }} catch (error) {{
                console.warn('[RPP Aladin] could not patch coordinate labels:', error);
                return;
            }}
            if (!proto || proto.aladinSexagesimalFixed) return;
            if (typeof proto.format !== 'function') return;
            const originalFormat = proto.format;
            proto.format = function (options) {{
                if (options.indexOf('d') >= 0 || !isFinite(this.prec)) {{
                    // Decimal frames and the other formats stay untouched.
                    return originalFormat.call(this, options);
                }}
                if (isNaN(this.lon)) this.computeLonLat();
                let strlon = aladinSexagesimal(this.lon / 15.0, this.prec + 1, false);
                let strlat = aladinSexagesimal(this.lat, this.prec, false);
                if (this.lat >= 0) strlat = '+' + strlat;
                if (options.indexOf('/') >= 0) return strlon + ' ' + strlat;
                if (options.indexOf('2') >= 0) return [strlon, strlat];
                return strlon + strlat;
            }};
            proto.aladinSexagesimalFixed = true;
        }}
        async function aladinInitialize(api) {{
            if (!api || !api.init || typeof api.aladin !== 'function') {{
                throw new Error('The downloaded Aladin library has no usable API.');
            }}
            await aladinWithTimeout(api.init, 'Aladin initialization timed out.');
            aladinFixCoordinateLabels(api);
            return api;
        }}
        async function aladinLoadLibrary() {{
            try {{
                const primary = new Promise((resolve, reject) => {{
                    const script = document.createElement('script');
                    script.src = 'https://aladin.cds.unistra.fr/AladinLite/api/v3/latest/aladin.js';
                    script.onload = () => resolve(window.A);
                    script.onerror = () => reject(new Error('CDS Aladin script failed to load.'));
                    document.head.appendChild(script);
                }});
                const api = await aladinWithTimeout(primary, 'CDS Aladin script timed out.');
                return await aladinInitialize(api);
            }} catch (error) {{
                console.warn('[RPP Aladin] CDS library unavailable:', error);
            }}
            try {{
                const module = await aladinWithTimeout(
                    import('https://cdn.jsdelivr.net/npm/aladin-lite@3.8.2/dist/aladin.js'),
                    'jsDelivr Aladin module timed out.'
                );
                return await aladinInitialize(module.default);
            }} catch (error) {{
                console.error('[RPP Aladin] jsDelivr library unavailable:', error);
                throw new Error('Aladin Lite could not be initialized from either CDS or jsDelivr. Source coordinates remain available above.');
            }}
        }}
        let webgl2Available = false;
        try {{
            webgl2Available = !!document.createElement('canvas').getContext('webgl2');
        }} catch (error) {{
            console.error('[RPP Aladin] WebGL2 check failed:', error);
        }}
        let aladin;
        if (!webgl2Available) {{
            aladinShowProblem('This browser provides no WebGL2 context, which Aladin Lite v3 needs to draw the sky image. Enable hardware acceleration / WebGL (Firefox: about:config -> webgl.force-enabled = true) or open the page in Chrome/Edge. Source coordinates remain available above.');
        }} else {{
        aladinLoadLibrary().then((A) => {{
            try {{
                // Initialize Aladin v3
                aladin = A.aladin('#aladin-lite-div', {{
                    target: '{ra_center} {dec_center}',
                    fov: {fov},
                    survey: {survey_json},
                    reticleSize: 0,
                    showZoomControl: true,
                    showFullscreenControl: true,
                    showLayersControl: true,
                    showGotoControl: true,
                    showSimbadPointerControl: true
                }});

                console.info(
                    '[RPP Aladin] version ' +
                    (typeof A.version !== 'undefined' ? A.version : 'unknown') +
                    ', survey ' + {survey_json}
                );

                // Try the CDS-listed mirrors of the same HiPS before switching
                // to a different survey. Aladin Lite has no image-layer error
                // event, so probe the HiPS `properties` document (the first
                // thing Aladin needs) and swap the base layer when unreachable.
                (function () {{
                    const primary = {survey_json};
                    const fallback = {fallback_survey_json};
                    const roots = {survey_roots_json};
                    const mirrors = {survey_mirrors_json};

                    const surveyKey = function (id) {{
                        return /^https?:\\/\\//i.test(id)
                            ? id.replace(/\\/+$/, '')
                            : id;
                    }};
                    const propertiesUrl = function (id) {{
                        if (/^https?:\\/\\//i.test(id)) {{
                            return id.replace(/\\/+$/, '') + '/properties';
                        }}
                        return roots[id] ? roots[id] + '/properties' : null;
                    }};
                    const mirrorsFor = function (id) {{
                        return mirrors[surveyKey(id)] || [];
                    }};
                    const probe = function (id, onSuccess, onFail) {{
                        const url = propertiesUrl(id);
                        if (!url) {{
                            aladinShowProblem(
                                'Cannot automatically check survey ' + id +
                                '; use a HiPS URL for an availability check. ' +
                                'Source coordinates remain available above.'
                            );
                            return;
                        }}
                        const controller = new AbortController();
                        const timer = setTimeout(function () {{ controller.abort(); }}, 12000);
                        fetch(url, {{ cache: 'no-store', signal: controller.signal }})
                            .then(function (response) {{
                                clearTimeout(timer);
                                if (response.ok) {{ onSuccess(); }} else {{ onFail(); }}
                            }})
                            .catch(function () {{
                                clearTimeout(timer);
                                onFail();
                            }});
                    }};
                    const setBaseLayer = function (target) {{
                        if (typeof aladin.setBaseImageLayer !== 'function') {{
                            return false;
                        }}
                        try {{
                            aladin.setBaseImageLayer(target);
                            return true;
                        }} catch (e) {{
                            console.warn(
                                '[RPP Aladin] could not switch to ' + target + ':', e
                            );
                            return false;
                        }}
                    }};
                    const tryMirrors = function (id, index, onFail) {{
                        const urls = mirrorsFor(id);
                        if (index >= urls.length) {{
                            onFail();
                            return;
                        }}
                        const mirror = urls[index];
                        probe(mirror, function () {{
                            if (setBaseLayer(mirror)) {{
                                // A working mirror shows the requested survey,
                                // so the switch stays in the console log only.
                                console.info(
                                    '[RPP Aladin] survey ' + id +
                                    ' unavailable, using mirror ' + mirror
                                );
                            }} else {{
                                tryMirrors(id, index + 1, onFail);
                            }}
                        }}, function () {{
                            tryMirrors(id, index + 1, onFail);
                        }});
                    }};
                    const trySurvey = function (id, onFail) {{
                        probe(id, function () {{
                            // The primary server answered: Aladin already shows
                            // the survey named by its ID (or its URL).
                        }}, function () {{
                            tryMirrors(id, 0, onFail);
                        }});
                    }};
                    const showAllFailed = function (first, second) {{
                        const label = second && second !== first
                            ? 'Neither ' + first + ' nor ' + second
                            : 'Neither ' + first + ' nor its mirror servers';
                        aladinShowProblem(
                            label + ' could be reached from this network. ' +
                            'Source coordinates remain available above.'
                        );
                    }};

                    trySurvey(primary, function () {{
                        if (!fallback || fallback === primary) {{
                            showAllFailed(primary);
                            return;
                        }}
                        if (typeof aladin.setBaseImageLayer !== 'function') {{
                            showAllFailed(primary, fallback);
                            return;
                        }}
                        console.warn(
                            '[RPP Aladin] survey ' + primary +
                            ' and its mirrors could not be loaded, switching to ' +
                            fallback
                        );
                        if (!setBaseLayer(fallback)) {{
                            showAllFailed(primary, fallback);
                            return;
                        }}
                        aladinShowProblem(
                            'Survey ' + primary + ' could not be loaded; trying ' +
                            fallback + ' instead.'
                        );
                        trySurvey(fallback, function () {{
                            showAllFailed(primary, fallback);
                        }});
                    }});
                }})();

                // Create catalog overlay
                let cat = A.catalog({{
                    name: 'Photometry Results',
                    sourceSize: 12,
                    shape: 'circle',
                    color: '#00ff88',
                    onClick: 'showPopup'
                }});
                aladin.addCatalog(cat);

                // Sources cross-matched with Astro-Colibri: larger red squares
                let colibriCat = A.catalog({{
                    name: 'Astro-Colibri matches',
                    sourceSize: 22,
                    shape: 'square',
                    color: '#ff2d2d',
                    onClick: 'showPopup'
                }});
                aladin.addCatalog(colibriCat);
                let colibriSources = [];


                // Decode and parse the base64 encoded JSON data
                let sourcesData = JSON.parse(atob("{sources_json_b64}"));
                let aladinSources = [];

                sourcesData.forEach(function(source) {{
                    // Build comprehensive popup content
                    let popupContent = '<div style="padding:8px; max-width:300px; font-family:Arial,sans-serif;">';

                    // Header with catalog ID if available, otherwise source number
                    if(source.catalog_id) {{
                        popupContent += '<h4 style="margin:0 0 8px 0; color:#2c5282;">Source ID: ' + String(source.catalog_id).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;') + '</h4>';
                    }} else if(source.source_number) {{
                        popupContent += '<h4 style="margin:0 0 8px 0; color:#2c5282;">Source #' + source.source_number + '</h4>';
                    }}

                    // Coordinates section
                    popupContent += '<div style="background:#f7fafc; padding:6px; margin:4px 0; border-radius:4px;">';
                    popupContent += '<strong>Coordinates:</strong><br/>';
                    popupContent += 'RA: ' + (typeof source.ra === 'number' ? source.ra.toFixed(6) : source.ra) + '°<br/>';
                    popupContent += 'Dec: ' + (typeof source.dec === 'number' ? source.dec.toFixed(6) : source.dec) + '°';
                    popupContent += '</div>';

                    // Photometry section - handle both PSF and aperture magnitudes
                    if(source.psf_mag || source.aperture_mag) {{
                        popupContent += '<div style="background:#edf2f7; padding:6px; margin:4px 0; border-radius:4px;">';
                        popupContent += '<strong>Photometry:</strong><br/>';

                        // Show PSF magnitude if available
                        if(source.psf_mag && source.psf_mag !== null && source.psf_mag !== undefined) {{
                            popupContent += 'PSF Mag: ' + (typeof source.psf_mag === 'number' ? source.psf_mag.toFixed(2) : source.psf_mag) + '<br/>';
                        }}

                        // Show aperture magnitude if available
                        if(source.aperture_mag && source.aperture_mag !== null && source.aperture_mag !== undefined) {{
                            popupContent += 'Aperture Mag: ' + (typeof source.aperture_mag === 'number' ? source.aperture_mag.toFixed(2) : source.aperture_mag) + '<br/>';
                        }}

                        // If only aperture_mag is available and psf_mag is not, show it prominently
                        if(!source.psf_mag && source.aperture_mag) {{
                            popupContent += '<em style="color:#2d3748;">Primary magnitude: Aperture</em><br/>';
                        }}

                        // Signal-to-noise ratio if available
                        if(source.snr) {{
                            popupContent += 'S/N: ' + (typeof source.snr === 'number' ? source.snr.toFixed(1) : source.snr);
                        }}
                        popupContent += '</div>';
                    }}

                    // Catalog matches section
                    if(source.catalog_matches && 
                       Object.keys(source.catalog_matches).length > 0) {{
                        popupContent += '<div style="background:#e6fffa; ' +
                                       'padding:6px; margin:4px 0; border-radius:4px;">';
                        popupContent += '<strong>Catalog Matches:</strong><br/>';
                        for(let catalog in source.catalog_matches) {{
                            let catalogValue = source.catalog_matches[catalog];
                            if(catalogValue && catalogValue !== '' && 
                               catalogValue !== 'nan') {{
                                let escapedCatalogValue = catalogValue.toString()
                                    .replace(/[<>&"']/g, function(m) {{
                                    return {{'<':'&lt;', '>':'&gt;', '&':'&amp;', 
                                            '"':'&quot;', "'":"&#39;"}}[m];
                                }});
                                popupContent += '<span style="display:inline-block; ' +
                                               'background:#81e6d9; color:#234e52; ' +
                                               'padding:2px 6px; margin:1px; ' +
                                               'border-radius:3px; font-size:11px;">';
                                popupContent += catalog + ': ' + escapedCatalogValue + 
                                               '</span><br/>';
                            }}
                        }}
                        popupContent += '</div>';
                    }}

                    popupContent += '</div>';
                    if(source.is_astrocolibri) {{
                        popupContent = '<div style="background:#ff2d2d; color:#fff; ' +
                            'padding:3px 8px; font:bold 12px Arial,sans-serif;">' +
                            'Astro-Colibri cross-match</div>' + popupContent;
                    }}

                    // Create source with v3 properties
                    let aladinSource = A.source(
                        source.ra,
                        source.dec,
                        {{ 
                            data: popupContent,
                        }}
                    );
                    if(source.is_astrocolibri) {{
                        colibriSources.push(aladinSource);
                    }} else {{
                        aladinSources.push(aladinSource);
                    }}
                }});

                // Add sources to catalogs
                if (aladinSources.length > 0) {{
                    cat.addSources(aladinSources);
                    cat.updateShape();
                }}
                if (colibriSources.length > 0) {{
                    colibriCat.addSources(colibriSources);
                    colibriCat.updateShape();
                }}

                // Transient candidates: yellow stars, to be checked visually
                function drawStar(source, ctx) {{
                    let outer = 13, inner = 5.5;
                    ctx.beginPath();
                    for (let k = 0; k < 10; k++) {{
                        let r = (k % 2 === 0) ? outer : inner;
                        let a = -Math.PI / 2 + k * Math.PI / 5;
                        let px = source.x + r * Math.cos(a);
                        let py = source.y + r * Math.sin(a);
                        if (k === 0) {{ ctx.moveTo(px, py); }} else {{ ctx.lineTo(px, py); }}
                    }}
                    ctx.closePath();
                    ctx.fillStyle = 'rgba(255, 212, 0, 0.85)';
                    ctx.strokeStyle = '#000000';
                    ctx.lineWidth = 1.5;
                    ctx.fill();
                    ctx.stroke();
                }}
                let transientCat = A.catalog({{
                    name: 'Transient candidates',
                    sourceSize: 26,
                    shape: drawStar,
                    color: '#ffd400',
                    onClick: 'showPopup'
                }});
                aladin.addCatalog(transientCat);
                let transientSources = [];
                let transientData = JSON.parse(atob("{transients_json_b64}"));
                transientData.forEach(function(t) {{
                    let esc = function(v) {{
                        return String(v).replace(/[<>&"']/g, function(m) {{
                            return {{'<':'&lt;', '>':'&gt;', '&':'&amp;',
                                    '"':'&quot;', "'":"&#39;"}}[m];
                        }});
                    }};
                    let html = '<div style="background:#ffd400; color:#000; ' +
                        'padding:3px 8px; font:bold 12px Arial,sans-serif;">' +
                        'Transient candidate</div>' +
                        '<div style="padding:8px; font-family:Arial,sans-serif;">' +
                        '<h4 style="margin:0 0 6px 0;">Candidate ' + esc(t.label) + '</h4>' +
                        'RA: ' + t.ra.toFixed(6) + '&deg;<br/>' +
                        'Dec: ' + t.dec.toFixed(6) + '&deg;<br/>';
                    if (t.psf_mag !== null) {{
                        html += 'PSF Mag: ' + t.psf_mag.toFixed(2);
                        if (t.psf_mag_err !== null) {{
                            html += ' &plusmn; ' + t.psf_mag_err.toFixed(2);
                        }}
                        html += '<br/>';
                    }}
                    html += '</div>';
                    transientSources.push(A.source(t.ra, t.dec, {{ data: html }}));
                }});
                if (transientSources.length > 0) {{
                    transientCat.addSources(transientSources);
                }}
            }} catch (error) {{
                console.error("Error initializing Aladin Lite v3 or adding sources:", error);
                aladinShowProblem('Error loading Aladin viewer: ' + String(error) + '. Source coordinates remain available above.');
                document.getElementById('aladin-lite-div').innerHTML = '<p style="color:red;">Error loading Aladin v3 viewer. Try refreshing the page or use a modern browser.</p>';
            }}
        }}).catch((error) => {{
            console.error("Aladin Lite initialization failed:", error);
            aladinShowProblem(error.message || "Error initializing Aladin Lite.");
            console.error("Aladin Lite initialization failed:", error);
            aladinShowProblem(error.message || "Error initializing Aladin Lite.");
            document.getElementById('aladin-lite-div').innerHTML = '<p style="color:red;">Error initializing Aladin v3. Please check your browser console for details.</p>';
        }});
        }}
    </script>
</body>
</html>
"""
            st.iframe(
                html_content,
                height=600,
            )

        except Exception as e:
            st.error(f"Failed to render Aladin HTML component: {str(e)}")
            st.subheader("Source Coordinates (Aladin viewer unavailable)")
            display_df = pd.DataFrame(catalog_sources)
            if not display_df.empty:
                st.dataframe(display_df, use_container_width=True)


def provide_download_buttons(folder_path: str, archive_path: str | None = None) -> None:
    """
    Creates a single download button for a zip file containing all files in the specified folder.
    This function compresses all files in the given folder into a single zip archive
    and provides a download button for the archive.

    Args:
        folder_path (str): The path to the folder containing files to be zipped and made downloadable
        archive_path (str, optional): Previously created archive to use when the
            session working directory no longer contains result files.

    Returns:
        None: The function creates a Streamlit download button directly in the app interface
    """
    try:
        base_filename = st.session_state.get("base_filename", "")

        files = [
            f
            for f in os.listdir(folder_path)
            if os.path.isfile(os.path.join(folder_path, f))
            and f.startswith(base_filename)
            and f[len(base_filename) : len(base_filename) + 1] in ("", "_", ".", "-")
            and not f.lower().endswith(".zip")
            and not f.lower().endswith(".fits")
        ]
        if not files:
            if archive_path and os.path.isfile(archive_path):
                with open(archive_path, "rb") as archive:
                    st.caption("Previously archived results")
                    st.download_button(
                        label="📦 Download Results (ZIP)",
                        data=archive.read(),
                        file_name=os.path.basename(archive_path),
                        mime="application/zip",
                        on_click="ignore",
                    )
                return
            st.warning("No files found in output directory")
            return

        # Create a timestamp for the zip filename
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = st.session_state.get("base_filename", "rpp_results")
        zip_filename = f"{base_name}_{timestamp}.zip"

        # Create in-memory zip file
        zip_buffer = BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for file in files:
                file_path = os.path.join(folder_path, file)
                zip_file.write(file_path, arcname=file)

        # Reset buffer position to the beginning
        zip_buffer.seek(0)
        st.caption(f"Archive contains {len(files)} files")
        if st.download_button(
            label="📦 Download Results (ZIP)",
            data=zip_buffer,
            file_name=zip_filename,
            mime="application/zip",
            on_click="ignore",
        ):
            st.success("File downloaded !")

    except Exception as e:
        st.error(f"Error creating zip archive: {str(e)}")


def display_archived_files_browser(output_dir: str) -> None:
    """
    Display a file browser for archived ZIP files in the user's results directory.
    This function creates a secure file browser that only allows access to ZIP files
    within the specified output directory.

    Parameters
    ----------
    output_dir : str
        Path to the user's results directory

    Returns
    -------
    None
        Creates Streamlit interface elements directly
    """
    if not os.path.exists(output_dir):
        st.warning("No results directory found.")
        return

    try:
        zip_files = []
        for root, dirs, files in os.walk(output_dir):
            dirs[:] = [
                name
                for name in dirs
                if not name.startswith("work_")
                and not os.path.islink(os.path.join(root, name))
            ]
            for item in files:
                item_path = os.path.join(root, item)
                if (
                    not item.lower().endswith(".zip")
                    or os.path.islink(item_path)
                    or not os.path.isfile(item_path)
                ):
                    continue
                try:
                    stat = os.stat(item_path)
                    zip_files.append(
                        {
                            "name": item,
                            "relative_name": os.path.relpath(item_path, output_dir),
                            "size": stat.st_size,
                            "modified": datetime.fromtimestamp(stat.st_mtime),
                            "path": item_path,
                        }
                    )
                except OSError as error:
                    st.warning(f"Could not inspect archive {item}: {error}")
                    continue

        selected = st.session_state.get("archived_selected_zip")
        selected_archive = next(
            (
                item
                for item in zip_files
                if selected and item["path"] == selected.get("path")
            ),
            None,
        )
        if selected and selected_archive is None:
            st.session_state.pop("archived_selected_zip", None)
            st.session_state.pop("archived_selected_zip_data", None)

        if not zip_files:
            return

        # Sort files by modification time (newest first)
        zip_files.sort(key=lambda x: x["modified"], reverse=True)

        # Compact display with per-file selection buttons
        for file_info in zip_files:
            # Format file size
            size = file_info["size"]
            if size > 1024 * 1024:
                size_str = f"{size / (1024 * 1024):.1f}MB"
            elif size > 1024:
                size_str = f"{size / 1024:.1f}KB"
            else:
                size_str = f"{size}B"

            # Format date
            date_str = file_info["modified"].strftime("%m/%d %H:%M")

            # Truncate filename if too long
            display_name = file_info["name"]
            if len(display_name) > 25:
                display_name = display_name[:21] + "..."

            # Create compact row with action button
            col1, col2 = st.columns([3, 1])

            with col1:
                st.text(f"{display_name}")
                st.caption(f"{size_str} • {date_str}")

            with col2:
                if st.button(
                    "⬇️",
                    key=f"select_zip_{file_info['relative_name']}",
                    help=f"Prepare download for {file_info['name']}",
                    use_container_width=True,
                ):
                    st.session_state["archived_selected_zip"] = file_info
                    st.session_state.pop("archived_selected_zip_data", None)
                    selected_archive = file_info

        if selected_archive:
            st.caption(f"Selected archive: {selected_archive['name']}")

            file_data = st.session_state.get("archived_selected_zip_data")
            if file_data is None:
                try:
                    with open(selected_archive["path"], "rb") as handle:
                        file_data = handle.read()
                    st.session_state["archived_selected_zip_data"] = file_data
                except Exception as e:
                    st.error(f"Error opening archive: {str(e)}")
                    return

            downloaded = st.download_button(
                label=f"Download {selected_archive['name']}",
                data=file_data,
                file_name=selected_archive["name"],
                mime="application/zip",
                key=f"download_selected_zip_{selected_archive['relative_name']}",
                use_container_width=True,
            )
            if downloaded:
                st.session_state.pop("archived_selected_zip_data", None)
                st.session_state.pop("archived_selected_zip", None)

    except Exception as e:
        st.error(f"Error accessing results directory: {str(e)}")


def plot_magnitude_distribution(final_table, log_buffer=None):
    """
    Create magnitude distribution plots (histogram and error scatter plot).

    Parameters
    ----------
    final_table : pandas.DataFrame
        DataFrame containing photometry results with magnitude columns
    log_buffer : StringIO, optional
        Log buffer for writing status messages

    Returns
    -------
    matplotlib.figure.Figure
        Figure object containing the plots
    """
    fig_mag, (ax_mag, ax_err) = plt.subplots(1, 2, figsize=(14, 5), dpi=100)

    filter_band = st.session_state.get("analysis_parameters", {}).get("filter_band")
    filter_prefix = get_filter_prefix(filter_band)

    # Dynamically find available aperture magnitude columns
    # Exclude error columns (which contain "err" anywhere in the name)
    aperture_mag_prefix = (
        f"{filter_prefix}_aperture_mag_" if filter_prefix else "aperture_mag_"
    )
    aperture_mag_cols = [
        col
        for col in final_table.columns
        if col.startswith(aperture_mag_prefix) and "err" not in col
    ]
    if not aperture_mag_cols:
        aperture_mag_cols = [
            col
            for col in final_table.columns
            if col.startswith("aperture_mag_") and "err" not in col
        ]
    # Plots compare PSF photometry against the 1.1xFWHM aperture when available.
    _preferred = [c for c in aperture_mag_cols if c.endswith("_1_1")]
    aperture_mag_col = (
        _preferred[0]
        if _preferred
        else (aperture_mag_cols[0] if aperture_mag_cols else None)
    )

    # Construct the error column name: aperture_mag_1.1 -> aperture_mag_err_1.1
    if aperture_mag_col:
        # Extract the radius suffix (e.g., "1.1" from "aperture_mag_1.1")
        radius_suffix = aperture_mag_col.replace(aperture_mag_prefix, "", 1)
        aperture_err_col = f"{aperture_mag_prefix.replace('aperture_mag_', 'aperture_mag_err_')}{radius_suffix}"
        if aperture_err_col not in final_table.columns:
            aperture_err_col = f"aperture_mag_err_{radius_suffix}"
    else:
        aperture_err_col = None

    has_aperture = (
        aperture_mag_col is not None and aperture_mag_col in final_table.columns
    )
    psf_mag_col = (
        f"{filter_prefix}_psf_mag"
        if filter_prefix and f"{filter_prefix}_psf_mag" in final_table.columns
        else "psf_mag"
    )
    psf_mag_err_col = (
        f"{filter_prefix}_psf_mag_err"
        if filter_prefix and f"{filter_prefix}_psf_mag_err" in final_table.columns
        else "psf_mag_err"
    )
    has_psf = psf_mag_col in final_table.columns

    if not has_aperture and not has_psf:
        # Create empty plots with message
        ax_mag.text(
            0.5,
            0.5,
            "No magnitude data available",
            ha="center",
            va="center",
            transform=ax_mag.transAxes,
        )
        ax_err.text(
            0.5,
            0.5,
            "No magnitude error data available",
            ha="center",
            va="center",
            transform=ax_err.transAxes,
        )
        return fig_mag

    # Calculate bins for magnitude distribution
    mag_values = []
    if has_aperture:
        mag_values.extend(final_table[aperture_mag_col].dropna().tolist())
    if has_psf:
        mag_values.extend(final_table[psf_mag_col].dropna().tolist())

    if mag_values:
        bins = np.linspace(min(mag_values), max(mag_values), 40)
    else:
        bins = 40

    # Magnitude distribution histogram (left panel)
    if has_aperture:
        # Extract aperture radius from column name for label
        aperture_label = (
            aperture_mag_col.split("aperture_mag_", 1)[1]
            if aperture_mag_col
            else "unknown"
        )
        ax_mag.hist(
            final_table[aperture_mag_col].dropna(),
            bins=bins,
            alpha=0.6,
            label=f"Aperture Calib Mag ({aperture_label}×FWHM)",
            color="tab:blue",
        )
    if has_psf:
        ax_mag.hist(
            final_table[psf_mag_col].dropna(),
            bins=bins,
            alpha=0.6,
            label="PSF Calib Mag",
            color="tab:orange",
        )

    ax_mag.set_xlabel("Calibrated Magnitude")
    ax_mag.set_ylabel("Number of Sources")
    ax_mag.set_title("Distribution of Calibrated Magnitudes")
    ax_mag.legend()
    ax_mag.grid(True, alpha=0.3)

    # Scatter plot of magnitude vs error (right panel)
    if has_aperture and aperture_err_col and aperture_err_col in final_table.columns:
        aperture_label = (
            aperture_mag_col.split("aperture_mag_", 1)[1]
            if aperture_mag_col
            else "unknown"
        )
        ax_err.scatter(
            final_table[aperture_mag_col],
            final_table[aperture_err_col],
            alpha=0.7,
            label=f"Aperture ({aperture_label}×FWHM)",
            color="tab:blue",
            s=18,
        )
    if has_psf and psf_mag_err_col in final_table.columns:
        ax_err.scatter(
            final_table[psf_mag_col],
            final_table[psf_mag_err_col],
            alpha=0.7,
            label="PSF",
            color="tab:orange",
            s=18,
        )

    ax_err.set_xlabel("Calibrated Magnitude")
    ax_err.set_ylabel("Magnitude Error")
    ax_err.set_title("Magnitude Error vs Magnitude")
    ax_err.set_yscale("log")
    ax_err.legend()
    ax_err.grid(True, alpha=0.3)

    fig_mag.tight_layout()

    if log_buffer:
        write_to_log(log_buffer, "Created magnitude distribution plots")

    return fig_mag


def plot_photometry_offsets(final_table, log_buffer=None):
    """Plot the per-source PSF-minus-aperture magnitude offsets.

    Both photometry methods are placed on the same total-flux scale (aperture
    fluxes are encircled-energy corrected with the empirical PSF), so the offset
    ``psf_mag - aperture_mag`` should be centred on zero. The left panel shows
    the offset against the calibrated PSF magnitude for every aperture (with the
    zero line and the per-aperture median), the right panel its distribution. A
    median shifted away from zero is a direct visual counterpart of the
    ``check_psf_aperture_consistency`` warning.

    Parameters
    ----------
    final_table : pandas.DataFrame
        Final catalog containing ``psf_minus_aperture_mag_X_X`` columns. Both the
        legacy and filter-prefixed column names are handled.
    log_buffer : StringIO, optional
        Log buffer for status messages.

    Returns
    -------
    matplotlib.figure.Figure
        Figure with the offset scatter and histogram, or a placeholder figure
        when no offset columns are present.
    """
    fig_offset, (ax_scatter, ax_hist) = plt.subplots(1, 2, figsize=(14, 5), dpi=100)

    marker = "psf_minus_aperture_mag_"
    # Prefer one column per radius: if both the legacy and the prefixed form are
    # present (they hold the same values) keep a single one.
    by_radius = {}
    for col in final_table.columns:
        if marker in col:
            radius_label = col.split(marker, 1)[1]
            by_radius.setdefault(radius_label, col)
    # All apertures are shown; the 1.1xFWHM one comes first (first colour).
    offset_cols = [by_radius[label] for label in sorted(by_radius)]

    if not offset_cols:
        for ax in (ax_scatter, ax_hist):
            ax.text(
                0.5,
                0.5,
                "No PSF/aperture offset data available",
                ha="center",
                va="center",
                transform=ax.transAxes,
            )
        fig_offset.tight_layout()
        return fig_offset

    colors = plt.cm.tab10.colors
    plotted = 0
    for index, col in enumerate(offset_cols):
        radius_label = col.split(marker, 1)[1]
        prefix = col.split(marker, 1)[0]  # "" or e.g. "rapasg_"
        psf_mag_col = f"{prefix}psf_mag"

        offsets = pd.to_numeric(final_table[col], errors="coerce").to_numpy(dtype=float)
        finite = np.isfinite(offsets)
        if not finite.any():
            continue

        color = colors[index % len(colors)]
        median_offset = float(np.median(offsets[finite]))

        if psf_mag_col in final_table.columns:
            x_values = pd.to_numeric(
                final_table[psf_mag_col], errors="coerce"
            ).to_numpy(dtype=float)
            valid = finite & np.isfinite(x_values)
            if valid.any():
                ax_scatter.scatter(
                    x_values[valid],
                    offsets[valid],
                    alpha=0.6,
                    s=16,
                    color=color,
                    label=f"{radius_label}×FWHM (median {median_offset:+.3f})",
                )

        ax_scatter.axhline(median_offset, color=color, linestyle="--", linewidth=1)
        ax_hist.hist(
            offsets[finite],
            bins=30,
            alpha=0.6,
            color=color,
            label=f"{radius_label}×FWHM (n={int(finite.sum())})",
        )
        plotted += 1

    if plotted == 0:
        for ax in (ax_scatter, ax_hist):
            ax.text(
                0.5,
                0.5,
                "No finite PSF/aperture offsets",
                ha="center",
                va="center",
                transform=ax.transAxes,
            )
        fig_offset.tight_layout()
        return fig_offset

    ax_scatter.axhline(0.0, color="black", linewidth=1)
    ax_scatter.set_xlabel("Calibrated PSF Magnitude")
    ax_scatter.set_ylabel("PSF − aperture magnitude")
    ax_scatter.set_title("PSF-minus-aperture offset vs magnitude")
    ax_scatter.grid(True, alpha=0.3)
    ax_scatter.legend(fontsize=8)

    ax_hist.axvline(0.0, color="black", linewidth=1)
    ax_hist.set_xlabel("PSF − aperture magnitude")
    ax_hist.set_ylabel("Number of sources")
    ax_hist.set_title("Distribution of PSF-minus-aperture offsets")
    ax_hist.grid(True, alpha=0.3)
    ax_hist.legend(fontsize=8)

    fig_offset.tight_layout()

    if log_buffer:
        write_to_log(log_buffer, "Created PSF-minus-aperture offset plot")

    return fig_offset


# Analysis diagnostics are shown as info notes; only the two "found nothing"
# cases keep a warning box. The log buffer keeps the original WARNING level.
_KEPT_WARNING_MESSAGES = (
    "No sources to cross-match",
    "No catalog sources found",
    "No sources found from",
    "No valid sources with RA/Dec",
    "No objects found in the image.",
    "No candidates returned from filtering.",
)


def _is_kept_warning(message: str) -> bool:
    """Return True when a WARNING diagnostic still deserves a warning box."""
    text = (message or "").lower()
    return any(kept.lower() in text for kept in _KEPT_WARNING_MESSAGES)


def handle_log_messages(log_messages, show_info=False):
    """
    Process and display log messages in the Streamlit interface.

    Parameters
    ----------
    log_messages : list[str]
        A list of log messages, each formatted as "LEVEL: message"
    show_info : bool, optional
        Also display INFO lines as info notes. Used by the astrometry solver
        so its diagnostics (time budget, solver hints) are visible instead of
        staying buried in the log.

    Notes
    -----
    WARNING diagnostics are displayed as info notes so that only a zero-source
    cross-match or a transient search that found nothing still raises a
    warning in the analysis view.
    """
    for msg in log_messages:
        level, _, message = msg.partition(":")
        write_to_log(
            st.session_state.log_buffer,
            message.strip(),
            level=level.strip(),
        )
        if level.strip() == "INFO":
            if show_info:
                st.info(message.strip())
        elif level.strip() == "WARNING":
            if _is_kept_warning(message):
                st.warning(message.strip())
            else:
                st.info(message.strip())
        elif level.strip() == "ERROR":
            st.error(message.strip())


def show_astrocolibri_status(log_messages, final_table, events=None):
    """Display a visible summary of the Astro-Colibri query and cross-match.

    INFO log lines are not shown by :func:`handle_log_messages`, so without
    this the user cannot tell whether Astro-Colibri found nothing, was skipped
    or matched sources. WARNING/ERROR lines are already shown elsewhere.

    ``events`` is the table of every Astro-Colibri source returned for the
    field (see :func:`format_astrocolibri_events`); when given it is listed.
    """
    ac_lines = [
        m.partition(":")[2].strip()
        for m in (log_messages or [])
        if m.startswith("INFO") and "astro-colibri" in m.lower()
    ]
    n_match = 0
    if final_table is not None and "astrocolibri_name" in final_table.columns:
        n_match = int(final_table["astrocolibri_name"].notna().sum())

    if n_match > 0:
        names = ", ".join(
            sorted({str(n) for n in final_table["astrocolibri_name"].dropna()})
        )
        st.success(f"Astro-Colibri: {n_match} source(s) matched ({names}).")
    elif ac_lines:
        st.info("Astro-Colibri: " + " ".join(ac_lines))
    else:
        st.info("Astro-Colibri: query not performed (no API key or no response).")

    events_view = format_astrocolibri_events(events)
    if not events_view.empty:
        with st.expander(
            f"Astro-Colibri sources found in the field ({len(events_view)})",
            expanded=True,
        ):
            st.dataframe(events_view, use_container_width=True, hide_index=True)


def _load_shared_tns_catalogue() -> tuple[bool, list[str]]:
    """Download or read the shared TNS catalogue, or say why it is missing.

    Free of Streamlit so it can be tested; :func:`warm_tns_catalogue_cache`
    wraps it in a process-wide resource cache.
    """
    from src.tns_catalog import load_tns_public_objects, tns_mirror_url

    # With a shared mirror the catalogue is only a fallback, so there is no
    # point in fetching the whole archive at startup for it.
    if tns_mirror_url():
        return True, []

    try:
        frame, messages = load_tns_public_objects()
    except Exception as error:  # the warm-up must never break the app start
        return False, [f"WARNING: TNS: catalogue warm-up failed: {error}"]
    return frame is not None, messages


# The warm-up runs once per process; this keeps its thread around so a second
# call never starts another download.
_TNS_WARM_UP_THREAD = None


def _start_tns_warm_up() -> threading.Thread:
    """Start the shared catalogue download in the background, once per process.

    The thread is a daemon so it never holds the app open, and the loader it
    runs already swallows its errors. An analysis that needs the catalogue
    meanwhile waits on the download lock and then reuses the downloaded file.
    """
    global _TNS_WARM_UP_THREAD
    thread = _TNS_WARM_UP_THREAD
    if thread is not None:
        return thread
    thread = threading.Thread(
        target=_load_shared_tns_catalogue,
        name="tns-catalogue-warm-up",
        daemon=True,
    )
    thread.start()
    _TNS_WARM_UP_THREAD = thread
    return thread


@st.cache_resource(show_spinner=False)
def warm_tns_catalogue_cache() -> threading.Thread:
    """Prepare the TNS catalogue once per app process, without blocking startup.

    One catalogue copy is cached on disk and shared by every user, so only the
    first session of the day downloads it. Doing it in the background keeps that
    cost out of the first page load and out of the first analysis, and the
    parsed frame stays in the module cache, so the first cross-match does not
    read the file again.
    """
    return _start_tns_warm_up()


def tns_catalogue_status_line():
    """Return one line on the shared TNS catalogue: its age and refresh state.

    :func:`show_tns_status` prints it under the query result, so the user can
    see how old the catalogue is, when the next refresh is due, and whether a
    background download is running.
    """
    from src.tns_catalog import (
        TNS_CACHE_MAX_AGE_SECONDS,
        tns_cache_age_seconds,
        tns_cache_path,
    )

    thread = _TNS_WARM_UP_THREAD
    downloading = thread is not None and thread.is_alive()
    age = tns_cache_age_seconds(tns_cache_path())
    if age is None:
        if downloading:
            return "TNS catalogue: download in progress in the background."
        return "TNS catalogue: not downloaded yet."
    if age < 60:
        cached = "downloaded just now"
    elif age < 3600:
        cached = f"downloaded {age / 60:.0f} min ago"
    else:
        cached = f"downloaded {age / 3600:.1f} h ago"
    if downloading:
        return f"TNS catalogue: {cached}, refreshing in the background."
    remaining = TNS_CACHE_MAX_AGE_SECONDS - age
    if remaining <= 0:
        return f"TNS catalogue: {cached}, refresh on the next load."
    if remaining < 3600:
        return f"TNS catalogue: {cached}, refresh in {remaining / 60:.0f} min."
    return f"TNS catalogue: {cached}, refresh in {remaining / 3600:.1f} h."


def show_tns_status(log_messages, final_table, objects=None):
    """Display a visible summary of the TNS query and cross-match.

    INFO log lines are not shown by :func:`handle_log_messages`, so without
    this the user cannot tell whether TNS found nothing, was skipped (no
    catalogue) or matched sources. The catalogue age and refresh state are
    shown as a caption (see :func:`tns_catalogue_status_line`).

    ``objects`` is the table of every TNS object in the field (see
    :func:`format_tns_objects`); when given it is listed.
    """
    tns_lines = [
        m.partition(":")[2].strip()
        for m in (log_messages or [])
        if m.startswith("INFO") and "tns" in m.lower()
    ]
    n_match = 0
    if final_table is not None and "tns_name" in final_table.columns:
        n_match = int(final_table["tns_name"].notna().sum())

    if n_match > 0:
        names = ", ".join(sorted({str(n) for n in final_table["tns_name"].dropna()}))
        st.success(f"TNS: {n_match} source(s) matched ({names}).")
    elif tns_lines:
        st.info("TNS: " + " ".join(tns_lines))
    else:
        st.info("TNS: query not performed (no catalogue or no response).")

    st.caption(tns_catalogue_status_line())

    objects_view = format_tns_objects(objects)
    if not objects_view.empty:
        with st.expander(
            f"TNS objects found in the field ({len(objects_view)})",
            expanded=True,
        ):
            st.dataframe(objects_view, use_container_width=True, hide_index=True)


def format_tns_objects(objects):
    """Return the TNS objects in the field as a display-ready DataFrame.

    Matched objects come first (closest first); the columns are renamed for
    the user and the match flag becomes ``Yes``/``No``. An empty DataFrame is
    returned when there is nothing to show.
    """
    if not isinstance(objects, pd.DataFrame) or objects.empty:
        return pd.DataFrame()
    view = objects.copy()
    sort_cols = [c for c in ("matched", "separation_arcsec") if c in view.columns]
    if sort_cols:
        ascending = [False if c == "matched" else True for c in sort_cols]
        view = view.sort_values(sort_cols, ascending=ascending, na_position="last")
    if "matched" in view.columns:
        view["matched"] = view["matched"].map({True: "Yes", False: "No"})
    renames = {
        "designation": "Name",
        "ra": "RA (deg)",
        "dec": "Dec (deg)",
        "type": "Type",
        "redshift": "Redshift",
        "discoverydate": "Discovery date",
        "discoverymag": "Discovery mag",
        "matched": "Matched",
        "separation_arcsec": "Separation (arcsec)",
    }
    view = view.rename(columns=renames)
    for col in ("RA (deg)", "Dec (deg)"):
        if col in view.columns:
            view[col] = pd.to_numeric(view[col], errors="coerce").round(6)
    for col in ("Separation (arcsec)", "Discovery mag"):
        if col in view.columns:
            view[col] = pd.to_numeric(view[col], errors="coerce").round(2)
    return view.reset_index(drop=True)


def format_astrocolibri_events(events):
    """Return the Astro-Colibri events as a display-ready DataFrame.

    Matched events come first (closest first); the columns are renamed for the
    user and the match flag becomes ``Yes``/``No``. An empty DataFrame is
    returned when there is nothing to show.
    """
    if not isinstance(events, pd.DataFrame) or events.empty:
        return pd.DataFrame()
    view = events.copy()
    sort_cols = [c for c in ("matched", "separation_arcsec") if c in view.columns]
    if sort_cols:
        ascending = [False if c == "matched" else True for c in sort_cols]
        view = view.sort_values(sort_cols, ascending=ascending, na_position="last")
    if "matched" in view.columns:
        view["matched"] = view["matched"].map({True: "Yes", False: "No"})
    renames = {
        "source_name": "Name",
        "ra": "RA (deg)",
        "dec": "Dec (deg)",
        "type": "Type",
        "classification": "Classification",
        "matched": "Matched",
        "separation_arcsec": "Separation (arcsec)",
        "observatory": "Observatory",
        "trigger_id": "Trigger ID",
        "err_arcsec": "Position error (arcsec)",
        "date": "Date (UTC)",
        "redshift": "Redshift",
    }
    view = view.rename(columns=renames)
    for col in ("RA (deg)", "Dec (deg)"):
        if col in view.columns:
            view[col] = view[col].round(6)
    for col in ("Separation (arcsec)", "Position error (arcsec)"):
        if col in view.columns:
            view[col] = view[col].round(2)
    return view.reset_index(drop=True)


def initialize_session_state() -> None:
    """
    Initialize all session state variables for the application.
    Ensures all required keys have default values.
    """
    if "logged_in" not in st.session_state:
        st.session_state.logged_in = False
    if "username" not in st.session_state:
        st.session_state.username = None

    # Core Data/Results State
    defaults = {
        "calibrated_header": None,
        "final_phot_table": None,
        "epsf_model": None,
        "epsf_photometry_result": None,
        "log_buffer": None,
        "base_filename": "photometry",
        "science_file_path": None,
    }

    for key, default_value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = default_value

    # Output directory
    if "output_dir" not in st.session_state:
        st.session_state.output_dir = None

    # Analysis Parameters
    default_analysis_params = {
        "seeing": 3.0,
        "threshold_sigma": 3.0,
        "fwhm_radius_factor": 1.5,
        "detection_mask": 10,
        "mag_err_max": 2.0,
        "effective_gain": 0.0,
        "filter_band": "phot_g_mean_mag",
        "filter_max_mag": 21.0,
        "astrometry_check": True,
        "force_plate_solve": False,
        "run_transient_finder": False,
        "transient_survey": "PanSTARRS",
        "transient_filter": "r",
    }

    if "analysis_parameters" not in st.session_state:
        st.session_state.analysis_parameters = default_analysis_params.copy()
    else:
        # Ensure all keys exist
        for key, value in default_analysis_params.items():
            if key not in st.session_state.analysis_parameters:
                st.session_state.analysis_parameters[key] = value

    for key in (
        "observatory_data",
        "observatory_name",
        "observatory_latitude",
        "observatory_longitude",
        "observatory_elevation",
    ):
        st.session_state.pop(key, None)

    # API Keys and File Loading
    if "colibri_api_key" not in st.session_state:
        st.session_state.colibri_api_key = None
    if "files_loaded" not in st.session_state:
        st.session_state.files_loaded = {"science_file": None}

    if "analysis_parameters" in st.session_state:
        ap = st.session_state["analysis_parameters"]
        for key in [
            "seeing",
            "threshold_sigma",
            "detection_mask",
            "astrometry_check",
            "force_plate_solve",
            "filter_band",
            "run_transient_finder",
            "transient_survey",
            "transient_filter",
        ]:
            if key in ap:
                st.session_state[key] = ap[key]

    if "colibri_api_key" in st.session_state:
        st.session_state["colibri_api_key"] = st.session_state["colibri_api_key"]


def get_airmass_inputs_from_header(
    header: Any,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve the required airmass inputs from a FITS header.

    A valid airmass already recorded in the header does not require the other
    metadata. For a derived value, target coordinates, observation time, and
    site latitude/longitude must be present. Missing or invalid site elevation
    continues to use the existing zero-meter fallback.
    """
    airmass_keywords = ("AIRMASS", "SECZ", "AIRMASS_START", "AIRMASS_END")
    for keyword in airmass_keywords:
        value = header.get(keyword)
        try:
            if value is not None and 1.0 <= float(value) <= 30.0:
                return {}, []
        except (TypeError, ValueError):
            continue

    required_groups = (
        (("RA", "OBJRA", "CRVAL1"), "RA/OBJRA/CRVAL1"),
        (("DEC", "OBJDEC", "CRVAL2"), "DEC/OBJDEC/CRVAL2"),
        (
            ("DATE-OBS", "DATE", "DATE_OBS", "DATEOBS", "MJD-OBS"),
            "DATE-OBS/DATE/DATE_OBS/DATEOBS/MJD-OBS",
        ),
    )
    missing: list[str] = []
    for keys, label in required_groups:
        if not any(
            header.get(key) is not None and str(header.get(key)).strip()
            for key in keys
        ):
            missing.append(label)

    site_values: dict[str, float] = {}
    for key, lower, upper in (
        ("SITELAT", -90.0, 90.0),
        ("SITELONG", -180.0, 180.0),
    ):
        try:
            value = float(header[key])
            if not lower <= value <= upper:
                raise ValueError
            site_values[key] = value
        except (KeyError, TypeError, ValueError):
            missing.append(key)

    if missing:
        return {}, missing

    try:
        elevation = float(header.get("SITEELEV", 0.0))
        if not np.isfinite(elevation) or elevation < -400.0:
            elevation = 0.0
    except (TypeError, ValueError):
        elevation = 0.0

    observatory_name = next(
        (
            str(header[key]).strip()
            for key in ("TELESCOP", "OBSERVER")
            if header.get(key)
            and str(header[key]).strip().upper() not in ("UNKNOWN", "NONE")
        ),
        "FITS header",
    )
    return {
        "name": observatory_name,
        "latitude": site_values["SITELAT"],
        "longitude": site_values["SITELONG"],
        "elevation": elevation,
    }, []


def update_observatory_from_fits_header(header: Any) -> bool:
    """Retain the legacy session-state updater for external callers."""
    data = st.session_state.setdefault(
        "observatory_data",
        {"name": "Obs", "latitude": 0.0, "longitude": 0.0, "elevation": 0.0},
    )
    updated = False

    for key in ("TELESCOP", "OBSERVER"):
        if header.get(key):
            name = str(header[key]).strip()
            if name and name.upper() not in ("UNKNOWN", "NONE"):
                data["name"] = name
                st.session_state["observatory_name"] = name
                updated = True
                break

    for header_key, state_key, lower, upper in (
        ("SITELAT", "latitude", -90.0, 90.0),
        ("SITELONG", "longitude", -180.0, 180.0),
    ):
        try:
            value = float(header[header_key])
            if lower <= value <= upper:
                data[state_key] = value
                st.session_state[f"observatory_{state_key}"] = value
                updated = True
        except (KeyError, TypeError, ValueError):
            continue

    try:
        elevation = float(header["SITEELEV"])
        if elevation >= -400.0:
            data["elevation"] = elevation
            st.session_state["observatory_elevation"] = elevation
            updated = True
    except (KeyError, TypeError, ValueError):
        pass

    return updated


def cleanup_temp_files():
    """
    Remove temporary FITS files potentially created during processing.

    Specifically targets files stored in the directory indicated by
    `st.session_state['science_file_path']`. It attempts to remove all files
    ending with '.fits', '.fit', or '.fts' (case-insensitive) within that
    directory.

    Notes
    -----
    - Relies on `st.session_state['science_file_path']` being set and pointing
      to a valid temporary file path whose directory contains the files to be
      cleaned.
    - Uses `st.warning` to report errors if removal fails for individual files
      or if the base directory cannot be accessed.
    - This function has side effects (deleting files) and depends on
      Streamlit's session state. It does not return any value.
    """
    if (
        "science_file_path" in st.session_state
        and st.session_state["science_file_path"]
    ):
        try:
            temp_file = st.session_state["science_file_path"]
            if os.path.exists(temp_file):
                base_dir = os.path.dirname(temp_file)
                if os.path.isdir(base_dir):
                    temp_dir_files = [
                        f
                        for f in os.listdir(base_dir)
                        if os.path.isfile(os.path.join(base_dir, f))
                        and f.lower().endswith(
                            (".fits", ".fit", ".fts", ".log", ".png")
                        )
                        and (
                            not st.session_state.get("base_filename")
                            or f.startswith(st.session_state["base_filename"])
                            or f == os.path.basename(temp_file)
                        )
                    ]
                    for file in temp_dir_files:
                        try:
                            os.remove(os.path.join(base_dir, file))
                        except Exception as e:
                            st.warning(f"Could not remove {file}: {str(e)}")
                else:
                    st.warning(f"Temporary path {base_dir} is not a directory.")
        except Exception as e:
            st.warning(f"Could not remove temporary files: {str(e)}")
