# Standard Library Imports
import sys
import io
import os
import json
import zipfile
import tempfile
import uuid
import warnings
from pathlib import Path
from types import SimpleNamespace

# Third-Party Imports
import streamlit as st
import requests  # type: ignore[import]
import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from astropy.visualization import ZScaleInterval, ImageNormalize

from src.tools_app import (
    initialize_session_state,
    load_fits_data,
    load_tutorial_text,
    plot_magnitude_distribution,
    plot_photometry_offsets,
    display_catalog_in_aladin,
    display_archived_files_browser,
    provide_download_buttons,
    clear_all_caches,
    show_astrocolibri_status,
    show_tns_status,
    warm_tns_catalogue_cache,
    cleanup_temp_files,
    try_gaia_server,
)

# Local Application Imports
from src.tools_pipeline import (
    GAIA_BANDS,
    PSF_FALLBACK_MESSAGE,
    extract_coordinates,
    extract_pixel_scale,
)
from src.utils import (
    FIGURE_SIZES,
    PIPELINE_PLOT_MIN_HEIGHT,
    get_base_filename,
    ensure_session_output_directory,
    ensure_user_output_directory,
    ensure_user_archive_directory,
    session_tmp_directory,
    cleanup_stale_session_files,
    initialize_log,
    get_pipeline_figure_size,
    write_to_log,
    zip_results_on_exit,
)
from src.db_tracking import record_analysis_result

from src.analysis_service import AnalysisParameters, run_analysis
from src.transient import (
    TRANSIENT_APERTURE_FALLBACK_SOURCE,
    TRANSIENT_MAGNITUDE_SOURCE_META,
)

from src.__version__ import version

from pages.api_client import ApiClient, ApiError, can_view_pipeline_logs, detect_backend


# Conditional Import (already present, just noting its location)
if getattr(sys, "frozen", False):
    try:
        import importlib.metadata

        importlib.metadata.distributions = lambda **kwargs: []
    except ImportError:
        st.warning(
            "Could not modify importlib.metadata, potential issues in frozen mode."
        )

warnings.filterwarnings("ignore")


def _require_pixel_scale(header):
    """Return (scale, source); use the sidebar override when the header has no
    usable pixel scale, otherwise ask the user and stop the run."""
    scale, source = extract_pixel_scale(header)
    if np.isfinite(scale) and scale > 0:
        return scale, source
    override = _user_pixel_scale()
    if override is not None:
        return override, "user-provided"
    st.error(
        "Pixel scale could not be determined from the FITS header. Enter it in "
        "the sidebar (Parameters > Pixel scale override, arcsec/pixel) and run again."
    )
    st.stop()


def _band_from_header(header):
    """Return the calibration band a FITS header names, when the page offers it.

    ``calibration_band_from_header`` resolves the versioned RAPAS names, the
    ``RAPAS A``/``RAPAS C`` wheel positions and the Johnson-Cousins/SDSS
    spellings to the catalog field the sidebar lists; it is the same table the
    batch page uses, so both pages pick the same band for one image. Unknown
    headers keep the user's current selection.
    """
    if header is None:
        return None

    from src.tools_pipeline import calibration_band_from_header

    band = calibration_band_from_header(header)
    known_bands = {field for _label, field in GAIA_BANDS}
    return band if band in known_bands else None


def _user_pixel_scale():
    try:
        value = float(
            st.session_state.analysis_parameters.get("pixel_scale_override", 0.0)
        )
    except (TypeError, ValueError):
        return None
    return value if np.isfinite(value) and value > 0 else None


def _build_persisted_upload(temp_path: str, file_name: str) -> SimpleNamespace:
    """Return a lightweight file-like wrapper backed by a temp file."""
    tmp = SimpleNamespace()

    def _read():
        with open(temp_path, "rb") as handle:
            return handle.read()

    def _getvalue():
        with open(temp_path, "rb") as handle:
            return handle.read()

    tmp.read = _read
    tmp.getvalue = _getvalue
    tmp.name = file_name
    return tmp


if "backend_status_message" not in st.session_state:
    st.session_state.backend_status_message = "Determining backend..."
if "backend_initialized" not in st.session_state:
    st.session_state.backend_initialized = False
if "api_mode" not in st.session_state:
    st.session_state.api_mode = False
if "run_analysis_pipeline" not in st.session_state:
    st.session_state.run_analysis_pipeline = False
# Private per-session id: keeps temp and result files of concurrent sessions apart.
if "session_id" not in st.session_state:
    st.session_state["session_id"] = uuid.uuid4().hex[:12]
if "backend_mode" not in st.session_state:
    st.session_state.backend_mode = "legacy"
if "api_base_url" not in st.session_state:
    st.session_state.api_base_url = os.getenv(
        "RPP_API_URL",
        "http://localhost:8000",
    )
if "legacy_backend_url" not in st.session_state:
    st.session_state.legacy_backend_url = os.getenv(
        "RPP_LEGACY_URL",
        "http://localhost:5000",
    )

if not st.session_state.backend_initialized:
    backend_info = detect_backend()
    st.session_state.api_base_url = backend_info["api_base_url"]
    st.session_state.legacy_backend_url = backend_info["legacy_backend_url"]
    st.session_state.api_mode = backend_info["mode"] == "api"
    st.session_state.backend_mode = backend_info["mode"]
    st.session_state.backend_status_message = backend_info["message"]
    st.session_state.backend_initialized = True


# ---------------------------------------------------------------------------
# Matomo Analytics Injection
# ---------------------------------------------------------------------------
# We inject the Matomo tracking script via a zero-height hidden iframe.
# Streamlit strips <script> tags from st.markdown(), so st.iframe()
# is the supported workaround. Matomo handles cross-frame tracking
# natively, so page views and link clicks are recorded correctly.


def inject_matomo_tracking(
    site_id: str = "83", matomo_url: str = "https://analytics.obspm.fr/"
):
    """
    Inject the Matomo JS tracker into the Streamlit page.

    Parameters
    ----------
    site_id   : Your Matomo site ID (string, e.g. "83").
    matomo_url: Base URL of your Matomo instance (trailing slash required).
    """
    tracking_code = f"""
    <script>
        var _paq = window._paq = window._paq || [];
        /* Custom dimensions or goals can be pushed here before trackPageView */
        _paq.push(['trackPageView']);
        _paq.push(['enableLinkTracking']);
        (function() {{
            var u = "{matomo_url}";
            _paq.push(['setTrackerUrl', u + 'matomo.php']);
            _paq.push(['setSiteId', '{site_id}']);
            var d = document,
                g = d.createElement('script'),
                s = d.getElementsByTagName('script')[0];
            g.async = true;
            g.src = u + 'matomo.js';
            s.parentNode.insertBefore(g, s);
        }})();
    </script>
    """
    st.iframe(tracking_code, height=1)


st.set_page_config(
    page_title="RAPAS Photometry Pipeline",
    page_icon="rapas_logo.png",
    layout="centered",
)

# Get the project root directory for logo path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGO_PATH = os.path.join(PROJECT_ROOT, "rapas_logo.png")
PADC_LOGO_PATH = os.path.join(PROJECT_ROOT, "padc_logo.jpg")

initialize_session_state()

# The shared TNS catalogue is downloaded at most once a day and reused by every
# user: prepare it in the background so neither the first page load nor the
# first analysis pays for it.
warm_tns_catalogue_cache()

# Initialize session state for photometry pipeline button
if "run_photometry_pipeline" not in st.session_state:
    st.session_state.run_photometry_pipeline = False

# Redirect to login if not authenticated
if not st.session_state.logged_in:
    st.warning("You must log in to access this page.")
    try:
        st.switch_page("pages/login.py")
    except Exception:
        st.warning(
            "Automatic redirect is not available in this launch mode. "
            "Open the login page directly or start the app with frontend.py."
        )
    st.stop()

user_id = st.session_state.get("user_id")
if not isinstance(user_id, int) or isinstance(user_id, bool):
    st.error("Your session has no authenticated account ID. Please log in again.")
    if st.button("Log out and sign in again"):
        st.session_state.clear()
        st.switch_page("pages/login.py")
    st.stop()

# Remove abandoned work folders of closed sessions (once per session, after login)
if not st.session_state.get("stale_files_cleaned", False):
    st.session_state["stale_files_cleaned"] = True
    try:
        cleanup_stale_session_files(
            user_id,
            current_session_id=st.session_state["session_id"],
        )
    except Exception as cleanup_error:
        print(f"Warning: stale file cleanup failed: {cleanup_error}")

# Fire the tracker once per session after successful login
if "matomo_injected" not in st.session_state:
    inject_matomo_tracking(site_id="83", matomo_url="https://analytics.obspm.fr/")
    st.session_state.matomo_injected = True

# Custom CSS to control plot display size
st.markdown(
    f"""
<style>
    .stPlot > div {{
        display: flex;
        justify-content: center;
        min-height: {PIPELINE_PLOT_MIN_HEIGHT}px;
    }}
    .main .block-container {{
        max-width: 1200px;
        padding-top: 2rem;
        padding-bottom: 2rem;
    }}
    .element-container img {{
        max-width: 100% !important;
        height: auto !important;
    }}
</style>
""",
    unsafe_allow_html=True,
)

# Add application version to the sidebar
col1, col_padc, col2 = st.columns([0.7, 0.5, 3.5], vertical_alignment="center")
with col1:
    st.image(LOGO_PATH, width="stretch")
with col_padc:
    st.image(PADC_LOGO_PATH, width="stretch")
with col2:
    st.title("**RAPAS Photometry Pipeline**")
st.markdown(
    "| [**RAPAS Home**](https://rapas.imcce.fr/) | [**PADC**](https://voparis-portal.obspm.fr/?service_url=http://rapas-test.obspm.fr/tap) | [<img src='https://github.githubassets.com/favicons/favicon.svg' width='16' style='vertical-align:middle'/> **GitHub**](https://github.com/pierfra-rocci/rapas_photometry_pipeline) | [**Documentation**](https://rapas.obspm.fr/rpp-docs/) |",
    unsafe_allow_html=True,
)
st.caption(st.session_state.backend_status_message)

# Added: Quick Start Tutorial link (now displayed in an expander)
with st.expander("📘 Quick Start Tutorial"):
    tab_en, tab_fr = st.tabs(["🇬🇧 English", "🇫🇷 Français"])
    with tab_en:
        try:
            st.markdown(load_tutorial_text("TUTORIAL.md"), unsafe_allow_html=True)
        except FileNotFoundError:
            st.warning("TUTORIAL.md not found. It should be in the `docs` folder.")
    with tab_fr:
        try:
            st.markdown(
                load_tutorial_text("TUTORIAL_FR.md"),
                unsafe_allow_html=True,
            )
        except FileNotFoundError:
            st.warning("TUTORIAL_FR.md not found. It should be in the `docs` folder.")

st.sidebar.markdown(f"**Version:** _{version}_")
st.sidebar.caption(st.session_state.backend_status_message)

with st.sidebar.expander("⚙️ Parameters", expanded=False):
    st.session_state.analysis_parameters["seeing"] = st.slider(
        "Estimated FWHM (arcsec)",
        min_value=1.0,
        max_value=6.0,
        value=st.session_state.analysis_parameters["seeing"],
        step=0.5,
        help=(
            "Initial guess for the Full Width at Half Maximum of stars in "
            "arcseconds. Will be refined."
        ),
    )
    st.session_state.analysis_parameters["pixel_scale_override"] = st.number_input(
        "Pixel scale override (arcsec/pixel)",
        min_value=0.0,
        max_value=100.0,
        value=float(
            st.session_state.analysis_parameters.get("pixel_scale_override", 0.0)
        ),
        step=0.01,
        format="%.3f",
        help=(
            "Only used when the pixel scale cannot be read from the FITS header "
            "(0 = automatic)."
        ),
    )
    _fwhm_rf = st.slider(
        "FWHM Radius Factor",
        min_value=0.5,
        max_value=2.0,
        value=float(
            st.session_state.analysis_parameters.get("fwhm_radius_factor", 1.5)
        ),
        step=0.1,
        help=(
            "Multiplier applied to the measured FWHM to set the photometry aperture "
            "radius. Values 1.1 and 1.3 are reserved for internal fixed apertures."
        ),
    )
    st.session_state.analysis_parameters["fwhm_radius_factor"] = _fwhm_rf
    if _fwhm_rf in (1.1, 1.3):
        st.warning(
            "FWHM radius factor 1.1 and 1.3 are reserved for existing fixed apertures. "
            "Please choose a different value."
        )
    st.session_state.analysis_parameters["threshold_sigma"] = st.slider(
        "Detection Threshold (sigma)",
        min_value=1.0,
        max_value=6.0,
        value=st.session_state.analysis_parameters["threshold_sigma"],
        step=0.5,
        help=("Source detection threshold in units of background standard deviation."),
    )
    st.session_state.analysis_parameters["detection_mask"] = st.number_input(
        "Border Mask (pixels)",
        min_value=0,
        max_value=200,
        value=st.session_state.analysis_parameters["detection_mask"],
        step=5,
        help=(
            "Size of the border region (in pixels) to exclude from source detection."
        ),
    )
    # 0 is a meaningful value here (disable the cut), so it must be preserved
    # rather than replaced by the default.
    _stored_mag_err_max = st.session_state.analysis_parameters.get("mag_err_max")
    st.session_state.analysis_parameters["mag_err_max"] = st.number_input(
        "Max Magnitude Error (mag)",
        min_value=0.0,
        max_value=10.0,
        value=2.0 if _stored_mag_err_max is None else float(_stored_mag_err_max),
        step=0.5,
        format="%.1f",
        help=(
            "Last-resort cut on the calibrated magnitude error. A source is "
            "dropped only when EVERY photometry method reports an error at or "
            "above this value; 2.0 keeps faint but still usable detections and "
            "relies on the quality flags. Set 0 to disable the cut entirely."
        ),
    )
    st.session_state.analysis_parameters["effective_gain"] = st.number_input(
        "Detector Gain (e-/ADU)",
        min_value=0.0,
        max_value=1000.0,
        value=float(
            st.session_state.analysis_parameters.get("effective_gain", 0.0) or 0.0
        ),
        step=0.1,
        format="%.2f",
        help=(
            "Effective gain used for the Poisson term of the error budget. "
            "0 = automatic. Resolution order: the FITS EGAIN/CCDGAIN keyword "
            "(e-/ADU) or CVF (a conversion factor, gain = 1/CVF), then a "
            "non-zero value here, then a photon-transfer estimate from the "
            "frame. A bare FITS GAIN on a driver-gain camera (QHY/ZWO, where "
            "GAIN is an abstract driver setting rather than e-/ADU) is "
            "ignored, so set the true conversion factor here."
        ),
    )
    # Use GAIA_BANDS (list of (label, field)) to present a friendly menu
    try:
        band_labels = [b[0] for b in GAIA_BANDS]
        band_fields = [b[1] for b in GAIA_BANDS]
    except Exception:
        band_labels = [str(b) for b in GAIA_BANDS]
        band_fields = band_labels

    # Determine default selection index based on stored filter field
    current_field = st.session_state.analysis_parameters.get(
        "filter_band", band_fields[0] if band_fields else "phot_g_mean_mag"
    )
    if current_field in band_fields:
        default_index = band_fields.index(current_field)
    else:
        default_index = 0

    selected_label = st.selectbox(
        "Filter Band",
        options=band_labels,
        index=default_index,
        help=(
            "Calibration band. The label names the photometric system: "
            "R (Johnson-Cousins) and r (SDSS) are different bands, not two "
            "spellings of the same one."
        ),
    )

    # Store the actual catalog field name (second element) in session state
    try:
        selected_field = band_fields[band_labels.index(selected_label)]
    except Exception:
        selected_field = current_field

    st.session_state.analysis_parameters["filter_band"] = selected_field
    st.session_state.analysis_parameters["filter_max_mag"] = 21.0
    st.session_state.analysis_parameters["astrometry_check"] = st.toggle(
        "Astrometry check",
        value=st.session_state.analysis_parameters["astrometry_check"],
        help=("Attempt to plate solve and refine WCS before photometry. "),
    )
    st.session_state.colibri_api_key = st.text_input(
        "Astro-Colibri UID Key",
        value=st.session_state.get("colibri_api_key", ""),
        type="password",
        help="API key for Astro-Colibri query",
    )
    st.session_state.analysis_parameters["run_transient_finder"] = st.checkbox(
        "Enable Transient Finder",
        value=st.session_state.analysis_parameters.get("run_transient_finder", False),
    )

    filter_options = ["g", "r", "i"]
    current_transient_filter = st.session_state.analysis_parameters.get(
        "transient_filter", "r"
    )

    try:
        filter_index = filter_options.index(current_transient_filter)
    except ValueError:
        filter_index = 1  # Default to "r" if stored value is not valid

    st.session_state.analysis_parameters["transient_filter"] = st.selectbox(
        "Reference Filter",
        options=filter_options,
        index=filter_index,
        help="Filter/band for the reference image. Options depend on the selected survey.",
    )

if st.sidebar.button("💾 Save Settings"):
    analysis_params = dict(st.session_state.get("analysis_parameters", {}))
    colibri_api_key = st.session_state.get("colibri_api_key")

    # Add pre-process options to analysis_parameters
    params = {
        "analysis_parameters": analysis_params,
        "colibri_api_key": colibri_api_key,
    }
    name = st.session_state.get("username", "user")

    mode = st.session_state.get("backend_mode", "legacy")

    if mode == "api":
        creds = st.session_state.get("api_credentials")
        if not creds:
            st.sidebar.warning("Missing API credentials. Please log in again.")
        else:
            client = ApiClient(creds.get("base_url"))
            try:
                client.save_config(
                    username=creds["username"],
                    password=creds["password"],
                    config=params,
                )
                st.sidebar.success("Settings saved")
            except ApiError as exc:
                st.sidebar.warning(f"Could not save config: {exc.message}")
    elif mode == "unavailable":
        st.sidebar.warning(st.session_state.get("backend_status_message"))
    else:
        legacy_url = st.session_state.get(
            "legacy_backend_url",
            "http://localhost:5000",
        )
        legacy_creds = st.session_state.get("legacy_credentials")
        if not legacy_creds:
            st.sidebar.warning("Missing legacy credentials. Please log in again.")
        else:
            try:
                resp = requests.post(
                    f"{legacy_url}/save_config",
                    json={"username": name, "config_json": json.dumps(params)},
                    auth=(legacy_creds["username"], legacy_creds["password"]),
                    timeout=15,
                )
                if resp.status_code != 200:
                    st.sidebar.warning(f"Could not save config to DB: {resp.text}")
                else:
                    st.sidebar.success("Settings saved.")
            except Exception as e:  # pragma: no cover - network failure
                st.sidebar.warning(f"Could not connect to backend: {e}")

with st.sidebar:
    if st.button("🧹 Reset Analysis"):
        clear_all_caches()

# Add archived files browser to sidebar
with st.sidebar.expander("📁 Archive", expanded=False):
    output_dir = ensure_user_output_directory(user_id)
    display_archived_files_browser(output_dir)

# Add logout button at the top right if user is logged in
if st.session_state.logged_in:
    st.sidebar.markdown("")
    st.sidebar.markdown("---")
    st.sidebar.markdown(f"**Logged in as:** _{st.session_state.username}_")
    if can_view_pipeline_logs(user_id):
        if st.sidebar.button("📋 Pipeline Logs"):
            st.switch_page("pages/showlogs.py")
    if st.sidebar.button("Logout"):
        st.session_state.clear()
        st.success("Logged out successfully.")
        try:
            st.switch_page("pages/login.py")
        except Exception:
            st.warning(
                "Automatic redirect is not available in this launch mode. "
                "Open the login page directly or start the app with frontend.py."
            )
        st.stop()
    st.sidebar.markdown("---")
    st.sidebar.markdown(
        "_Need help? Contact_ : [rpp_support](mailto:rpp_support@saf-astronomie.fr)"
    )

# Sidebar footer banner
st.sidebar.markdown("[MIT LICENSE](https://opensource.org/licenses/MIT)")
st.sidebar.markdown(
    "GDPR: for more details, see the [Privacy Policy](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng)."
)

###########################################################################

# Persistent uploader: keep temp file path across reruns instead of raw bytes
if "uploaded_temp_path" not in st.session_state:
    uploaded = st.file_uploader(
        "Before uploading the image, check all the parameters on the sidebar. ",
        type=["fits", "fit", "fts", "fits.gz", "fts.gz"],
        key=f"science_uploader_{st.session_state.get('upload_generation', 0)}",
    )
    if uploaded:
        try:
            suffix = os.path.splitext(uploaded.name)[1]
            user_tmp_dir = session_tmp_directory(
                user_id, st.session_state.get("session_id")
            )

            with tempfile.NamedTemporaryFile(
                delete=False,
                suffix=suffix,
                dir=user_tmp_dir,
            ) as tmp_file:
                tmp_file.write(uploaded.getvalue())
                st.session_state["uploaded_temp_path"] = tmp_file.name

            st.session_state["uploaded_name"] = uploaded.name
            science_file = _build_persisted_upload(
                st.session_state["uploaded_temp_path"],
                uploaded.name,
            )
            st.success(f"File '{uploaded.name}' is ready.")

            # Best-effort preview: expose the raw FITS header before analysis starts.
            try:
                _, preview_header = load_fits_data(science_file)
                st.session_state["preview_header"] = preview_header
            except Exception:
                st.session_state.pop("preview_header", None)
        except Exception:
            st.error("Failed to persist uploaded file. Please re-upload.")
            st.session_state.pop("uploaded_temp_path", None)
            st.session_state.pop("preview_header", None)
            science_file = None
    else:
        st.session_state.pop("preview_header", None)
        science_file = None
else:
    temp_path = st.session_state.get("uploaded_temp_path")
    if temp_path and os.path.exists(temp_path):
        science_file = _build_persisted_upload(
            temp_path,
            st.session_state.get("uploaded_name", "uploaded.fits"),
        )
    else:
        st.session_state.pop("uploaded_temp_path", None)
        st.session_state.pop("preview_header", None)
        science_file = None

# Preselect the calibration band from the uploaded header, once per upload.
# The sidebar parameters are rendered before the uploader in this script, so
# the choice is written to session state and the page reruns once to show it.
if science_file is not None and st.session_state.get("preview_header") is not None:
    upload_identity = st.session_state.get("uploaded_temp_path")
    if st.session_state.get("band_header_source") != upload_identity:
        st.session_state["band_header_source"] = upload_identity
        header_band = _band_from_header(st.session_state["preview_header"])
        if header_band is not None:
            st.session_state.analysis_parameters["filter_band"] = header_band
            st.rerun()

science_file_path = None

# Add button to start the analysis (appears right after image upload)
if science_file is not None:
    preview_header = st.session_state.get("preview_header")
    if preview_header is not None:
        with st.expander("Image Header (Preview Before Analysis)", expanded=False):
            st.text(repr(preview_header))

    st.markdown("---")
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        if st.button(
            "▶️ Start Analysis",
            key="start_analysis_button",
            use_container_width=True,
            help="Click to start processing.",
        ):
            st.session_state.run_analysis_pipeline = True


catalog_name = f"{st.session_state['base_filename']}_catalog.csv"
archive_dir = ensure_user_archive_directory(user_id)
output_dir = ensure_session_output_directory(
    user_id, st.session_state.get("session_id")
)
st.session_state["output_dir"] = output_dir

if st.session_state.get("final_phot_table") is not None:
    last_zip_path = st.session_state.get("last_result_zip_path")
    if not (
        isinstance(last_zip_path, str)
        and os.path.dirname(os.path.realpath(last_zip_path))
        == os.path.realpath(archive_dir)
    ):
        last_zip_path = None
    provide_download_buttons(output_dir, archive_path=last_zip_path)
    zip_filename, zip_path = zip_results_on_exit(
        science_file, output_dir, archive_dir=archive_dir
    )
    if zip_filename and zip_path:
        st.session_state["last_result_zip_path"] = zip_path

    # Record in database if ZIP was created and we have a stored FITS file
    if (
        zip_filename
        and zip_path
        and science_file is not None
        and st.session_state.get("stored_fits_filename")
    ):
        try:
            record_analysis_result(
                username=st.session_state.username,
                original_filename=science_file.name,
                stored_fits_filename=st.session_state["stored_fits_filename"],
                zip_archive_filename=zip_filename,
                zip_stored_relpath=zip_path,
                has_wcs=st.session_state.get("has_wcs", True),
            )
        except Exception as db_error:
            # Don't fail the app if database tracking fails
            print(f"Warning: Could not record analysis in database: {db_error}")

# Run the full analysis pipeline only if the button was clicked. The trigger is
# consumed immediately so an aborted, failed or st.stop()'d run can never leave
# a stale True flag that auto-starts the next upload.
_run_analysis_now = bool(
    st.session_state.run_analysis_pipeline and science_file is not None
)
st.session_state.run_analysis_pipeline = False
if _run_analysis_now:
    for key in (
        "calibrated_header",
        "wcs_obj",
        "has_wcs",
        "stored_fits_filename",
        "proceed_without_wcs",
        "pixel_size_arcsec",
        "mean_fwhm_pixel",
        "valid_ra",
        "valid_dec",
        "final_phot_table",
        "last_result_zip_path",
    ):
        st.session_state.pop(key, None)
    persisted_upload_path = st.session_state.get("uploaded_temp_path")
    if persisted_upload_path and os.path.exists(persisted_upload_path):
        science_file_path = persisted_upload_path
    else:
        suffix = os.path.splitext(science_file.name)[1]

        user_tmp_dir = session_tmp_directory(
            user_id, st.session_state.get("session_id")
        )

        # Now use this directory for the temp file
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=suffix, dir=user_tmp_dir
        ) as tmp_file:
            tmp_file.write(science_file.getvalue())
            science_file_path = tmp_file.name

    st.session_state["science_file_path"] = science_file_path
    st.session_state.files_loaded["science_file"] = science_file

    base_filename = get_base_filename(science_file)
    st.session_state["base_filename"] = base_filename
    st.session_state["log_buffer"] = initialize_log(science_file.name)
    st.session_state["log_summary_written"] = False
    st.session_state["last_saved_log_content"] = None

def _append_to_archive(zip_path, paths):
    """Add figures produced after the run to its archive, then remove them.

    ``run_analysis`` builds and moves the ZIP before the page can draw the
    diagnostic figures, so they are appended here; the archive stays the single
    result artifact and the session directory is left clean.
    """
    if not zip_path or not Path(zip_path).is_file():
        return
    try:
        with zipfile.ZipFile(zip_path, "a") as archive:
            for path in paths:
                path = Path(path)
                if path.is_file():
                    archive.write(path, arcname=path.name)
                    path.unlink()
    except Exception as exc:
        print(f"Warning: could not append to the result archive: {exc}")


def _show_archived_match_cutouts(zip_path, base_filename):
    """Display the science/template cutout PNGs stored in the result archive.

    ``run_analysis`` renders the Astro-Colibri and TNS cutouts headlessly and
    packs them into the ZIP before the page sees it, so the interactive view
    reuses those images instead of querying the survey services again.
    """
    if not zip_path or not Path(zip_path).is_file():
        return
    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = sorted(
                name
                for name in archive.namelist()
                if name.startswith(f"{base_filename}_")
                and ("_astrocolibri_" in name or "_tns_" in name)
                and name.lower().endswith(".png")
            )
            if not names:
                return
            st.subheader("Match Cutouts (science + catalogue template)")
            for name in names:
                st.image(
                    archive.read(name),
                    caption=Path(name).name,
                    use_container_width=True,
                )
    except Exception as exc:
        st.info(f"Could not read the match cutouts from the archive: {exc}")


def _read_result_csv(output_dir, zip_path, names):
    """Read one result table, from the session directory or the archive.

    ``run_analysis`` zips the session directory at the end of a run and removes
    the loose files, so after a run the tables live in the ZIP the user
    downloads; the directory is only checked first for a partial re-run.
    """
    for name in names:
        path = Path(output_dir) / name
        if path.is_file():
            try:
                return pd.read_csv(path)
            except Exception:
                return None
    if zip_path is None or not Path(zip_path).is_file():
        return None
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for member in archive.namelist():
                if any(member.endswith(name) for name in names):
                    return pd.read_csv(io.BytesIO(archive.read(member)))
    except Exception:
        return None
    return None


def _read_catalog_table(output_dir, base_filename, zip_path=None):
    """Return the catalog ``run_analysis`` exported, calibrated when possible.

    ``save_catalog_files`` writes ``<base>.csv`` for a calibrated run and
    ``<base>_instrumental_catalog.csv`` when only instrumental magnitudes could
    be produced; the calibrated file wins when both exist.
    """
    return _read_result_csv(
        output_dir,
        zip_path,
        (
            f"{base_filename}.csv",
            f"{base_filename}_instrumental_catalog.csv",
        ),
    )


def _read_transient_table(output_dir, base_filename, zip_path=None):
    """Return the transient candidates CSV, when the run produced one."""
    return _read_result_csv(
        output_dir, zip_path, (f"{base_filename}_transients.csv",)
    )


def _manual_coordinates(header):
    """Ask for RA/DEC when the header carries none.

    Returns ``(None, None)`` when the user left the fields empty or entered
    something invalid, which lets the run continue and export instrumental
    photometry instead of stopping on a header problem.
    """
    st.info(
        "Target coordinates (RA/DEC) not found in the FITS header. Enter them "
        "for catalog calibration, or leave them empty for instrumental "
        "photometry only."
    )
    default_ra = str(header.get("CRVAL1", "")) if header is not None else ""
    default_dec = str(header.get("CRVAL2", "")) if header is not None else ""

    coord_col1, coord_col2 = st.columns(2)
    with coord_col1:
        manual_ra = st.text_input(
            "Right Ascension (degrees)",
            value=st.session_state.get("manual_ra") or default_ra,
            help="Enter RA in decimal degrees (0-360)",
            key="ra_input",
        )
    with coord_col2:
        manual_dec = st.text_input(
            "Declination (degrees)",
            value=st.session_state.get("manual_dec") or default_dec,
            help="Enter DEC in decimal degrees (-90 to +90)",
            key="dec_input",
        )

    st.session_state["manual_ra"] = manual_ra
    st.session_state["manual_dec"] = manual_dec
    if not manual_ra or not manual_dec:
        st.info("No coordinates: the catalog will contain instrumental magnitudes.")
        return None, None

    try:
        ra_val = float(manual_ra)
        dec_val = float(manual_dec)
    except ValueError:
        st.error("RA and DEC must be valid numbers")
        return None, None
    if not (0 <= ra_val < 360) or not (-90 <= dec_val <= 90):
        st.error("RA must be between 0 and 360 degrees and DEC between -90 and +90")
        return None, None
    return ra_val, dec_val


def _run_log_text(output_dir, base_filename):
    """Read back the log ``run_analysis`` persisted for this run."""
    path = Path(output_dir) / f"{base_filename}.log"
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except Exception:
        return ""


def _band_label(filter_band):
    """Readable name of a calibration band, for the results table."""
    for label, field in GAIA_BANDS:
        if field == filter_band:
            return label
    return str(filter_band) if filter_band else "Unknown"


def _summary_rows(summary, filter_band=None):
    """Turn the run summary into the two-column table shown after a run.

    The calibration band sits next to the zero point because the same image
    has a different zero point in Johnson-Cousins R and in SDSS r.
    """
    return [
        ("Calibration band", _band_label(filter_band)),
        ("Detected sources", summary.get("n_detected")),
        ("Catalog sources", summary.get("n_sources")),
        ("Zero point", summary.get("zero_point")),
        ("Zero point std", summary.get("zero_point_std")),
        ("Airmass", summary.get("airmass")),
        ("Pixel scale (arcsec/px)", summary.get("pixel_scale_arcsec")),
        ("FWHM (pixels)", summary.get("mean_fwhm_pixel")),
        ("Elapsed (s)", summary.get("elapsed_seconds")),
    ]


if _run_analysis_now:
    if science_file_path is None:
        st.error("The staged FITS file path is unavailable. Analysis stopped.")
        st.stop()

    # ------------------------------------------------------------------
    # Image preview and statistics: rendered from the uploaded file, so it is
    # independent of the analysis path below.
    # ------------------------------------------------------------------
    with st.spinner("Loading FITS data..."):
        raw_data, science_header = load_fits_data(science_file)
        science_data = raw_data

    if science_data is None or science_header is None:
        st.error("The FITS image or its header could not be loaded. Analysis stopped.")
        st.stop()

    log_buffer = st.session_state["log_buffer"]
    write_to_log(log_buffer, f"Loaded FITS file: {science_file.name}")

    st.header("Image", anchor="science-image")
    try:
        fig, (ax1, ax2) = plt.subplots(
            1,
            2,
            figsize=get_pipeline_figure_size(FIGURE_SIZES["medium"]),
        )

        ax1.set_title("ZScale Visualization")
        try:
            norm = ImageNormalize(science_data, interval=ZScaleInterval())
            im1 = ax1.imshow(science_data, norm=norm, origin="lower", cmap="viridis")
        except Exception as norm_error:
            st.info(
                f"ZScale normalization failed: {norm_error}. Using simple normalization."
            )
            vmin, vmax = np.percentile(science_data, [1, 99])
            im1 = ax1.imshow(
                science_data, vmin=vmin, vmax=vmax, origin="lower", cmap="viridis"
            )
        fig.colorbar(im1, ax=ax1, label="Pixel Value")
        ax1.axis("off")

        ax2.set_title("Histogram Equalization")
        try:
            data_finite = science_data[np.isfinite(science_data)]
            if len(data_finite) > 0:
                vmin, vmax = np.percentile(data_finite, [0.5, 99.5])
                data_scaled = np.clip(science_data, vmin, vmax)
                data_scaled = (data_scaled - vmin) / (
                    vmax - vmin if vmax > vmin else 1.0
                )
                im2 = ax2.imshow(data_scaled, origin="lower", cmap="viridis")
                fig.colorbar(im2, ax=ax2, label="Normalized Value")
                ax2.axis("off")

            else:
                st.info("No finite values in image data for histogram equalization")
        except Exception as hist_error:
            st.info(f"Histogram equalization failed: {hist_error}")

        fig.suptitle(f"{science_file.name}")
        st.pyplot(fig)

        image_filename = f"{st.session_state['base_filename']}_image.png"
        try:
            fig.savefig(
                os.path.join(output_dir, image_filename),
                dpi=120,
                bbox_inches="tight",
            )
            write_to_log(log_buffer, "Saved image plot")
        except Exception as save_error:
            write_to_log(
                log_buffer,
                f"Failed to save image plot: {str(save_error)}",
                level="ERROR",
            )
            st.error(f"Error saving image: {str(save_error)}")

        plt.close(fig)
    except Exception as e:
        st.error(f"Error displaying image: {str(e)}")
        st.exception(e)

    with st.expander("Image Header"):
        st.text(repr(science_header))

    st.subheader("Statistics")
    st.write("Mean: ", f"{np.mean(science_data):.2f}")
    st.write("Median: ", f"{np.median(science_data):.2f}")
    st.write("Rms: ", f"{np.std(science_data):.3f}")
    st.write("Min: ", f"{np.min(science_data):.2f}")
    st.write("Max: ", f"{np.max(science_data):.2f}")
    write_to_log(log_buffer, "Image Statistics", level="INFO")
    write_to_log(log_buffer, f"Mean: {np.mean(science_data):.2f}")
    write_to_log(log_buffer, f"Median: {np.median(science_data):.2f}")
    write_to_log(log_buffer, f"RMS: {np.std(science_data):.3f}")
    write_to_log(log_buffer, f"Min: {np.min(science_data):.2f}")
    write_to_log(log_buffer, f"Max: {np.max(science_data):.2f}")

    # ------------------------------------------------------------------
    # One code path: the browser and the queue both call run_analysis().
    # ------------------------------------------------------------------
    try:
        analysis_parameters = AnalysisParameters.from_session_state(
            st.session_state.analysis_parameters,
            colibri_api_key=st.session_state.get("colibri_api_key") or "",
        )
    except ValueError as exc:
        st.error(f"Invalid analysis parameters: {exc}")
        st.stop()

    header_ra, header_dec, _coord_source = extract_coordinates(science_header)
    if header_ra is None or header_dec is None:
        header_ra, header_dec = _manual_coordinates(science_header)
    if header_ra is not None and header_dec is not None:
        analysis_parameters = analysis_parameters.model_copy(
            update={"ra_override": float(header_ra), "dec_override": float(header_dec)}
        )

    progress_bar = st.progress(0, text="Starting analysis...")
    step_caption = st.empty()

    def _report(step, percent):
        position = int(percent or 0)
        label = str(step).replace("-", " ").replace("_", " ").capitalize()
        progress_bar.progress(position, text=f"{label} ({position}%)")
        step_caption.caption(f"Step: {label}")

    # The science helpers still call st.* themselves (figures, INFO/SUCCESS
    # boxes); a collapsed status box keeps those diagnostics available without
    # pushing the catalogue off the screen.
    with st.status("Running the analysis pipeline...", expanded=False) as run_status:
        result = run_analysis(
            science_file_path,
            analysis_parameters,
            output_dir,
            user_id=user_id,
            original_filename=science_file.name,
            username=st.session_state.get("username", "anonymous"),
            reporter=_report,
            archive_dir=archive_dir,
        )
        run_status.update(
            label="Analysis finished" if result.succeeded else "Analysis failed",
            state="complete" if result.succeeded else "error",
            expanded=False,
        )
    progress_bar.empty()
    step_caption.empty()

    summary = result.summary or {}
    base_filename = st.session_state["base_filename"]
    result_zip = str(result.zip_path) if result.zip_path is not None else None

    # The service writes its own log next to the results; reuse it so the
    # session log and the archived log stay identical.
    run_log = _run_log_text(output_dir, base_filename)
    if run_log:
        log_buffer = initialize_log(science_file.name)
        log_buffer.write(run_log)
        st.session_state["log_buffer"] = log_buffer

    st.session_state["has_wcs"] = bool(summary.get("has_wcs"))
    st.session_state["calibrated_header"] = (
        result.header if result.header is not None else science_header
    )
    st.session_state["proceed_without_wcs"] = not bool(summary.get("has_wcs"))
    st.session_state["stored_fits_filename"] = result.wcs_fits_relpath
    st.session_state["pixel_size_arcsec"] = summary.get("pixel_scale_arcsec")
    st.session_state["mean_fwhm_pixel"] = summary.get("mean_fwhm_pixel")
    st.session_state["last_result_zip_path"] = result_zip

    astrometry = summary.get("astrometry") or {}
    if result.astrometry_notes:
        # Solver diagnostics, one box instead of one per line.
        st.info("\n\n".join(result.astrometry_notes))
    if astrometry.get("invalid_solution"):
        st.error(
            "Plate solving returned an invalid WCS: "
            f"{astrometry.get('error') or 'no usable solution'}"
        )
    if astrometry.get("fallback_to_original_wcs"):
        st.info("Plate solving failed; using the original valid WCS.")

    if not result.succeeded:
        st.error(result.error or "The analysis failed.")
        st.info(
            "No catalog was produced. Check the log in the archive, adjust the "
            "parameters and run again."
        )
    else:
        if summary.get("airmass") == "N/A":
            st.warning(
                "Airmass unavailable from the FITS header; the calibration "
                "continues with airmass N/A."
            )
        if not summary.get("has_wcs"):
            st.warning(
                "No valid WCS was available, so this catalog carries "
                "instrumental magnitudes only."
            )

        st.subheader("Analysis Summary")
        st.dataframe(
            pd.DataFrame(
                _summary_rows(summary, analysis_parameters.filter_band),
                columns=["Metric", "Value"],
            ),
            use_container_width=True,
            hide_index=True,
        )

        final_phot_table = _read_catalog_table(output_dir, base_filename, result_zip)
        transient_candidates_df = None
        if summary.get("transients_csv"):
            transient_candidates_df = _read_transient_table(
                output_dir, base_filename, result_zip
            )

        if final_phot_table is None or final_phot_table.empty:
            st.warning(
                "The run finished but no catalog file was found in the output "
                "directory; the archive still contains the log and the WCS FITS."
            )
        else:
            st.session_state["final_phot_table"] = final_phot_table
            display_table = final_phot_table

            st.subheader("Final Photometry Catalog")
            st.dataframe(display_table.head(10), hide_index=True)
            st.success(f"Catalog includes {len(final_phot_table)} sources.")

            # Cross-match summaries. The Astro-Colibri events and the TNS
            # objects in the field live in the table attrs, which the exported
            # CSV cannot carry, so they come back through the result object.
            st.subheader("Cross-matching with Astronomical Catalogues")
            # The archived log prefixes every line with "[HH:MM:SS] "; strip it
            # so the status helpers find the "INFO: ..." lines they report.
            cross_match_log = [
                line.split("] ", 1)[1] if line.startswith("[") and "] " in line else line
                for line in (run_log.splitlines() if run_log else [])
            ]
            try:
                show_astrocolibri_status(
                    cross_match_log,
                    final_phot_table,
                    events=result.astrocolibri_events,
                )
                show_tns_status(
                    cross_match_log,
                    final_phot_table,
                    objects=result.tns_objects,
                )
            except Exception as e:
                st.info(f"Cross-match summary unavailable: {e}")

            # Science frame + reference-survey template for every matched
            # Astro-Colibri and TNS source. run_analysis already saved these
            # PNGs into the result archive, so display them from there.
            _show_archived_match_cutouts(result_zip, base_filename)

            # No calibrated magnitudes means the distribution plots would be
            # two empty panels; the instrumental catalogue has none.
            if not summary.get("instrumental_only"):
                st.subheader("Magnitude Distribution (Aperture & PSF)")
                fig_mag = plot_magnitude_distribution(display_table, log_buffer)
                st.pyplot(fig_mag)
                try:
                    hist_filename = f"{base_filename}_histogram_mag.png"
                    hist_path = os.path.join(output_dir, hist_filename)
                    fig_mag.savefig(hist_path, dpi=120, bbox_inches="tight")
                    _append_to_archive(result_zip, [hist_path])
                    write_to_log(
                        log_buffer,
                        f"Saved magnitude histogram plot: {hist_filename}",
                    )
                except Exception as e:
                    st.info(f"Could not save magnitude histogram plot: {e}")
                plt.close(fig_mag)

            # PSF-minus-aperture offsets: both methods share the total-flux
            # scale, so a median away from zero points at an ePSF problem.
            if any(
                "psf_minus_aperture_mag_" in col for col in display_table.columns
            ):
                st.subheader("PSF vs Aperture Magnitude Offsets")
                fig_offset = None
                try:
                    fig_offset = plot_photometry_offsets(display_table, log_buffer)
                    st.pyplot(fig_offset)
                    offset_filename = f"{base_filename}_psf_aperture_offset.png"
                    offset_path = os.path.join(output_dir, offset_filename)
                    fig_offset.savefig(offset_path, dpi=120, bbox_inches="tight")
                    _append_to_archive(result_zip, [offset_path])
                    write_to_log(
                        log_buffer,
                        f"Saved PSF/aperture offset plot: {offset_filename}",
                    )
                except Exception as e:
                    st.info(f"Could not create PSF/aperture offset plot: {e}")
                if fig_offset is not None:
                    plt.close(fig_offset)

            ra_center = summary.get("ra")
            dec_center = summary.get("dec")
            # The sky viewers need per-source coordinates; a header RA/DEC with
            # an instrumental catalog is not enough (the old page checked the
            # WCS before offering them).
            has_sky_columns = {"ra", "dec"} <= set(display_table.columns)
            if (
                ra_center is not None
                and dec_center is not None
                and has_sky_columns
            ):
                st.subheader("Aladin Catalog Viewer")
                try:
                    display_catalog_in_aladin(
                        final_table=final_phot_table,
                        ra_center=ra_center,
                        dec_center=dec_center,
                        filter_band=analysis_parameters.filter_band,
                        transient_table=transient_candidates_df,
                        id_cols=[
                            "id",
                            "simbad_main_id",
                            "skybot_NAME",
                            "aavso_Name",
                            "gaia_source_id",
                            "astrocolibri_name",
                            "tns_name",
                            "qso_name",
                        ],
                    )
                except Exception as e:
                    st.error(f"Error displaying Aladin viewer: {str(e)}")
                    st.info(
                        "Catalog data is available but cannot be displayed in interactive viewer."
                    )

                # Side by side: three stacked buttons wasted a column of space.
                sky_cols = st.columns(3)
                with sky_cols[0]:
                    st.link_button(
                        "ESA Sky Viewer",
                        f"https://sky.esa.int/esasky/?target={ra_center}%20{dec_center}&hips=DSS2+color&fov=1.0&projection=SIN&cooframe=J2000&sci=true&lang=en",
                        help="Open ESA Sky with the same target coordinates",
                    )
                with sky_cols[1]:
                    st.link_button(
                        "SIMBAD",
                        f"https://simbad.u-strasbg.fr/simbad/sim-coo?Coord={ra_center}+{dec_center}&Radius=5&Radius.unit=arcmin",
                        help="Open SIMBAD at CDS Strasbourg for these coordinates",
                    )
                with sky_cols[2]:
                    st.link_button(
                        "XMatch",
                        f"https://cdsxmatch.u-strasbg.fr/xmatch?request=doQuery&RA={ra_center}&DEC={dec_center}&radius=5",
                        help="Open CDS XMatch service for these coordinates",
                    )
            else:
                st.info(
                    "A valid celestial WCS and field center are required for "
                    "transient searches and sky viewers."
                )

        if analysis_parameters.run_transient_finder:
            st.subheader("Transient Candidates")
            if (
                transient_candidates_df is not None
                and not transient_candidates_df.empty
            ):
                st.info(PSF_FALLBACK_MESSAGE)
                st.caption(
                    "Photometry provenance is recorded per source in "
                    f"`{TRANSIENT_MAGNITUDE_SOURCE_META}`; "
                    f"`{TRANSIENT_APERTURE_FALLBACK_SOURCE}` marks a source whose "
                    "PSF fit was unavailable."
                )
                st.dataframe(transient_candidates_df, use_container_width=True)
            else:
                st.warning("No transient candidates found.")

        # The service created the archive; only the download button, the
        # temporary-file cleanup and the database row are left to the page.
        provide_download_buttons(output_dir, archive_path=result_zip)
        cleanup_temp_files()

        if result.zip_path is not None:
            st.success(f"Result archive: {result.zip_path.name}")
            if result.wcs_fits_relpath:
                try:
                    record_analysis_result(
                        username=st.session_state.get("username", "anonymous"),
                        original_filename=science_file.name,
                        stored_fits_filename=result.wcs_fits_relpath,
                        zip_archive_filename=result.zip_path.name,
                        zip_stored_relpath=str(result.zip_path),
                        has_wcs=bool(summary.get("has_wcs")),
                    )
                except Exception as db_error:
                    print(f"Warning: Could not record analysis in database: {db_error}")

else:
    # Try connecting to GAIA server once per session.
    if not st.session_state.get("gaia_server_checked", False):
        st.session_state["gaia_server_available"] = try_gaia_server()
        st.session_state["gaia_server_checked"] = True
