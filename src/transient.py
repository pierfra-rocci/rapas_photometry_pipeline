from stdpipe import pipeline, cutouts, catalogs, photometry, plots
from typing import Any

from stdpipe import astrometry as stdpipe_astrometry
from astropy.coordinates import SkyCoord
from astropy.io.fits import Header
import matplotlib.pyplot as plt
from matplotlib.patches import Circle
import astropy.units as u
from astropy.convolution import Gaussian2DKernel, convolve
from astropy.visualization import simple_norm
import io
import json
import numpy as np
import pandas as pd
import requests
import shutil
import streamlit as st
import time
from astropy.table import Table

# NumPy 2.0 removed np.in1d; restore it as an alias for np.isin for stdpipe compatibility
if not hasattr(np, "in1d"):
    np.in1d = np.isin  # type: ignore[attr-defined]
from astropy.time import Time
from astroquery.imcce import Skybot
from src.tools_pipeline import (
    format_psf_fallback_message,
    get_prefixed_photometry_column,
    safe_wcs_create,
)
from src.utils import prepare_export_table, skybot_cone_search
from src.catalog_mirrors import get_vizier_catalog_with_fallback, query_vizier_asu_tsv

# Shared singleton: configure once at import, never per request.
Skybot._get_raw_response = False

from src.tools_pipeline import fix_header

from src.pipeline import resolve_effective_gain


# Conversion to AB mags, from https://www.astronomy.ohio-state.edu/martini.10/usefuldata.html
# SEP detection flags that make a detection unreliable as a transient
# candidate: object/aperture truncated at the image boundary, deblending
# overflow, a degenerate (fully correlated) centroid, or an all-masked /
# non-positive aperture.
#
# NOTE: these are the *SEP* flag bits (low byte), documented at
# https://sep.readthedocs.io/en/stable/reference.html and in the STDPipe
# "Object flags" guide.  stdpipe's default flag mask (0x7F00) only covers
# its own SExtractor/stdpipe conventions, so passing it to a raw SEP table
# silently disables flag filtering (the AND is always zero).
SEP_REJECT_FLAGS = (
    0x2  # sep.OBJ_TRUNC      - object truncated at image boundary
    | 0x4  # sep.OBJ_DOVERFLOW  - deblending memory overflow
    | 0x8  # sep.OBJ_SINGU      - x,y fully correlated
    | 0x10  # sep.APER_TRUNC     - aperture truncated at image boundary
    | 0x40  # sep.APER_ALLMASKED - aperture contains only masked pixels
    | 0x80  # sep.APER_NONPOSITIVE - negative aperture sum
)

# Detection threshold (sigma) used by the transient finder: low on purpose,
# to be more sensitive to faint sources.
TRANSIENT_DETECT_THRESH = 1.5

# Executable names stdpipe accepts when looking for an SExtractor binary.
SEXTRACTOR_BINARIES = ("sex", "sextractor", "source-extractor")


def _sextractor_binary_available():
    """Return True when a SExtractor executable is found on ``PATH``.

    ``stdpipe.photometry.get_objects_sextractor`` returns ``None`` (it does not
    raise) when the binary is missing, so the transient finder uses this helper
    to tell an unavailable backend apart from an empty detection before it
    falls back to the built-in SEP detector.
    """
    return any(shutil.which(name) for name in SEXTRACTOR_BINARIES)


# Metadata attached to the candidate table to report which photometry supplied
# ``mag_calib``: the pipeline PSF magnitudes or the 1.1 x FWHM aperture fallback.
# The Streamlit app reads it to warn the user when the fallback is used.
TRANSIENT_MAGNITUDE_SOURCE_META = "transient_magnitude_source"
TRANSIENT_PSF_SOURCE = "psf"
TRANSIENT_APERTURE_FALLBACK_SOURCE = "aperture_1_1"

# Same PSF-fallback wording as the main pipeline, with the transient-specific
# aperture detail appended.
TRANSIENT_PSF_FALLBACK_MESSAGE = format_psf_fallback_message(
    "Transient candidates use the calibrated 1.1 x FWHM aperture magnitude."
)

# Magnitude excess (detected - catalogue) above which a source positionally
# coincident with a reference catalogue entry is still kept as a transient
# candidate.  Defaults to the long-standing 2.0 mag threshold.
DEFAULT_TRANSIENT_MAG_THRESHOLD = 2.0

filter_ab_offset = {
    "U": 0.79,
    "B": -0.09,
    "V": 0.02,
    "R": 0.21,
    "I": 0.45,
    "u": 0,
    "g": 0,
    "r": 0,
    "i": 0,
    "z": 0,
    "y": 0,
    "G": 0,
    "BP": 0,
    "RP": 0,
}


def filter_skybot_candidates(
    candidates, obs_time, sr=10 / 3600, col_ra="ra", col_dec="dec"
):
    """Filter out Solar System objects from candidates using SkyBoT service.

    This is a workaround for stdpipe's xmatch_skybot which has column naming issues
    with newer versions of astroquery.

    Parameters
    ----------
    candidates : astropy.table.Table
        Table of candidates with 'ra' and 'dec' columns
    obs_time : str or astropy.time.Time
        Observation time
    sr : float
        Cross-matching radius in degrees (default: 10 arcsec)
    col_ra : str
        Name of RA column in candidates table
    col_dec : str
        Name of Dec column in candidates table

    Returns
    -------
    astropy.table.Table
        Candidates with Solar System objects removed
    """
    if candidates is None or len(candidates) == 0:
        return candidates

    try:
        # Get center and radius of the candidates field
        ra0, dec0, sr0 = stdpipe_astrometry.get_objects_center(
            candidates, col_ra=col_ra, col_dec=col_dec
        )

        # Convert time if needed
        if not isinstance(obs_time, Time):
            obs_time = Time(obs_time)

        # Query SkyBoT for Solar System objects in the field (shared helper:
        # current ssp.imcce.fr endpoint, retries and response checks).
        skybot_results, skybot_problem = skybot_cone_search(
            ra0,
            dec0,
            float(sr0 + 2.0 * sr),
            obs_time.jd,
            Skybot._parse_result,
        )
        if skybot_problem is not None:
            st.info(f"{skybot_problem}. Skipping Solar System object filtering.")
            return candidates

        if skybot_results is None or len(skybot_results) == 0:
            st.info("✓ SkyBoT: No Solar System objects found in field")
            return candidates

        # Astroquery's SkyBoT returns 'RA' and 'DEC' columns (uppercase)
        # Check what columns we actually have
        skybot_ra_col = None
        skybot_dec_col = None
        for col in ["RA", "ra"]:
            if col in skybot_results.colnames:
                skybot_ra_col = col
                break
        for col in ["DEC", "dec", "Dec"]:
            if col in skybot_results.colnames:
                skybot_dec_col = col
                break

        if skybot_ra_col is None or skybot_dec_col is None:
            st.info(
                f"SkyBoT: Could not find RA/DEC columns. Available: {skybot_results.colnames}"
            )
            return candidates

        # Cross-match candidates with SkyBoT results
        oidx, cidx, _ = stdpipe_astrometry.spherical_match(
            candidates[col_ra],
            candidates[col_dec],
            skybot_results[skybot_ra_col],
            skybot_results[skybot_dec_col],
            sr,
        )

        if len(oidx) > 0:
            # Create mask of candidates that are NOT matched to SkyBoT objects
            keep_mask = np.ones(len(candidates), dtype=bool)
            keep_mask[oidx] = False

            n_removed = len(oidx)
            st.write(
                f"✓ SkyBoT: Removed {n_removed} candidate(s) matching Solar System objects"
            )

            # Show which objects were removed
            for i, idx in enumerate(oidx[:5]):  # Show first 5 matches
                sso_name = (
                    skybot_results["Name"][cidx[i]]
                    if "Name" in skybot_results.colnames
                    else "unknown"
                )
                st.write(
                    f"  - Candidate at RA={candidates[col_ra][idx]:.4f}, Dec={candidates[col_dec][idx]:.4f} → {sso_name}"
                )
            if len(oidx) > 5:
                st.write(f"  ... and {len(oidx) - 5} more")

            return candidates[keep_mask]
        else:
            st.write("✓ SkyBoT: No candidates match known Solar System objects")
            return candidates

    except Exception as e:
        st.info(f"SkyBoT query failed: {e}. Skipping Solar System object filtering.")
        return candidates


def build_transient_table(
    candidates, photometry_table, filter_band=None, match_radius_arcsec=4.0
):
    """Build the transient candidates table with the same columns as the final catalog.

    Each candidate is matched by sky position to its nearest source of the
    photometry table, so the exported rows carry the catalog ``id`` and the
    Astro-Colibri / SIMBAD / SkyBoT / AAVSO / photometry columns of the main
    CSV/VOT files. Candidates without a counterpart keep their own
    coordinates, pixel position and calibrated PSF magnitude.
    """
    import pandas as pd

    if not candidates:
        return pd.DataFrame()

    cand_ra = np.array([c["ra"] for c in candidates], dtype=float)
    cand_dec = np.array([c["dec"] for c in candidates], dtype=float)
    export = prepare_export_table(photometry_table, filter_band)

    if export is None or len(export) == 0 or "ra" not in export.columns:
        return pd.DataFrame(
            {
                "ra": cand_ra,
                "dec": cand_dec,
                "x_center": [c.get("x") for c in candidates],
                "y_center": [c.get("y") for c in candidates],
                "psf_mag": [c.get("mag_calib") for c in candidates],
                "psf_mag_err": [c.get("mag_calib_err") for c in candidates],
            }
        )

    cand_coords = SkyCoord(cand_ra * u.deg, cand_dec * u.deg)
    phot_coords = SkyCoord(
        np.asarray(export["ra"], dtype=float) * u.deg,
        np.asarray(export["dec"], dtype=float) * u.deg,
    )
    idx, sep, _ = cand_coords.match_to_catalog_sky(phot_coords)
    matched = sep.arcsec <= match_radius_arcsec

    result = export.iloc[idx].reset_index(drop=True)
    result.loc[~matched, :] = np.nan
    result["ra"] = np.where(matched, result["ra"], cand_ra)
    result["dec"] = np.where(matched, result["dec"], cand_dec)

    fallbacks = {
        "x_center": [c.get("x") for c in candidates],
        "y_center": [c.get("y") for c in candidates],
    }
    psf_mag_col = get_prefixed_photometry_column("psf_mag", filter_band)
    psf_err_col = get_prefixed_photometry_column("psf_mag_err", filter_band)
    for col, legacy in ((psf_mag_col, "psf_mag"), (psf_err_col, "psf_mag_err")):
        fallbacks[col if col in result.columns else legacy] = [
            c.get("mag_calib" if legacy == "psf_mag" else "mag_calib_err")
            for c in candidates
        ]
    for col, values in fallbacks.items():
        values = pd.Series(values, index=result.index, dtype="float64")
        if col in result.columns:
            result[col] = pd.to_numeric(result[col], errors="coerce").where(
                matched, values
            )
        else:
            result[col] = values

    return result


def _resolve_photometry_columns(table, mag_column, err_column, filter_band=None):
    """Return the magnitude and error column names present in *table*.

    The filter-prefixed form (e.g. ``rapasg_psf_mag``) is preferred because
    exported tables drop the legacy names, with a fallback to the unprefixed
    column. ``None`` is returned for a missing column so the caller can try
    another photometry method.
    """
    resolved = []
    for name in (mag_column, err_column):
        prefixed = get_prefixed_photometry_column(name, filter_band)
        if prefixed and prefixed in table.columns:
            resolved.append(prefixed)
        elif name in table.columns:
            resolved.append(name)
        else:
            resolved.append(None)
    return resolved[0], resolved[1]


# CDS X-Match occasionally times out or drops the connection. A short retry
# rides out the hiccup; if it keeps failing, transient filtering still runs,
# just without the extra VizieR cross-checks.
TRANSIENT_FILTER_ATTEMPTS = 2
TRANSIENT_FILTER_RETRY_DELAY_SECONDS = 1.5
# Socket errno values that mean the peer could not be reached.
NETWORK_ERRNOS = {101, 104, 110, 111, 113}


def _is_transient_network_error(error, depth=0):
    """Return True when *error* or one of its causes is a network failure.

    astroquery wraps the socket error several times, so the chain has to be
    inspected rather than only the outermost exception.
    """
    if error is None or depth > 5:
        return False
    if isinstance(error, (requests.exceptions.RequestException, TimeoutError)):
        return True
    if isinstance(error, OSError) and getattr(error, "errno", None) in NETWORK_ERRNOS:
        return True
    return _is_transient_network_error(
        error.__cause__, depth + 1
    ) or _is_transient_network_error(error.__context__, depth + 1)


# Coordinate column names used by the reference surveys, in order of preference.
CATALOG_RA_COLUMNS = ("raMean", "_RAJ2000", "RAICRS", "RAJ2000", "RA", "ra")
CATALOG_DEC_COLUMNS = ("decMean", "_DEJ2000", "DEICRS", "DEJ2000", "DEC", "dec")

# VizieR applies the reference magnitude limit on its side, so the filter must
# name a column of the survey table itself: PanSTARRS DR1 serves gmag/rmag/imag,
# while SkyMapper DR4 serves gPSF/rPSF/iPSF (stdpipe derives ``rmag`` from
# ``rPSF`` only after the query, so filtering on the derived name returns
# nothing).
CATALOG_MAGNITUDE_SUFFIXES = {
    "ps1": "mag",
    "skymapper": "PSF",
}


def reference_magnitude_column(catalog, filter_name):
    """Return the reference-survey magnitude column used by the VizieR filter.

    Unknown surveys fall back to the ``<band>mag`` naming used by PanSTARRS and
    SDSS.
    """
    return f"{filter_name}{CATALOG_MAGNITUDE_SUFFIXES.get(catalog, 'mag')}"


def _normalise_catalog_columns(cat):
    """Add ``ra``/``dec`` aliases to a reference catalogue and return the names.

    PanSTARRS serves ``RAJ2000``/``DEJ2000`` while SkyMapper serves
    ``RAICRS``/``DEICRS``, and stdpipe's transient filter defaults to
    ``RAJ2000``/``DEJ2000``. The aliases are added instead of renaming because
    stdpipe may still access the original names, and the names actually present
    are returned so they can be given to the filter explicitly.
    """
    ra_col = next((name for name in CATALOG_RA_COLUMNS if name in cat.colnames), None)
    dec_col = next((name for name in CATALOG_DEC_COLUMNS if name in cat.colnames), None)
    if ra_col is None or dec_col is None:
        return None, None
    for alias, source in (
        ("ra", ra_col),
        ("dec", dec_col),
        ("RA", ra_col),
        ("DEC", dec_col),
    ):
        if alias not in cat.colnames:
            cat[alias] = cat[source]
    return ra_col, dec_col


def find_candidates(
    photometry_table: pd.DataFrame,
    image: np.ndarray,
    header: Header | dict[str, Any],
    fwhm: float,
    pixel_scale: float,
    ra_center: float,
    dec_center: float,
    sr: float,
    mask: np.ndarray | None = None,
    filter_cat: str | None = None,
    filter_name: str | None = None,
    mag_limit: str = "<20.0",
    detect_thresh: float = TRANSIENT_DETECT_THRESH,
    mag_threshold: float = DEFAULT_TRANSIENT_MAG_THRESHOLD,
) -> Table | list[Any]:
    """Find transient candidates in the given image around the specified object.

    The algorithm detects sources with SExtractor, attaches the calibrated PSF
    magnitudes measured by the main pipeline, and then asks
    :func:`stdpipe.pipeline.filter_transient_candidates` to reject objects that
    are explained by the reference survey or by any of the Vizier catalogues.
    A positional match is only allowed to reject a source when it is *not*
    significantly brighter than its catalogue counterpart (see
    :func:`checker_fn`); genuine brightness excesses are kept as candidates.

    Parameters
    ----------
    photometry_table : pandas.DataFrame
        Calibrated photometry catalog produced by the main pipeline. Must
        contain ``ra``/``dec`` and magnitude columns: the PSF magnitudes are
        used when available, otherwise the calibrated 1.1 x FWHM aperture
        magnitudes (``aperture_mag_1_1`` / ``aperture_mag_err_1_1``), including
        their filter-prefixed variants.
    image : 2D array
        The image data where to search for transients.
    header : astropy.io.fits.Header
        Header of the science image (must contain WCS information).
    fwhm : float
        Seeing FWHM in pixels.
    pixel_scale : float
        Pixel scale in arcsec/pixel.
    ra_center, dec_center : float
        Field centre in degrees; used to pick the reference survey.
    sr : float
        Search radius in degrees.
    mask : 2D array, optional
        Mask (True = masked) corresponding to the image.
    filter_cat : str, optional
        Calibration filter band (used to locate the prefixed PSF columns).
    filter_name : str, optional
        Reference-survey filter for the transient search template.
    mag_limit : str, optional
        Reference-survey magnitude limit expression (default ``"<20.0"``).
    detect_thresh : float, optional
        SExtractor detection threshold in sigma (default 1.5, deep search
        for faint sources). The minimum detection S/N is relaxed from 3 to 2
        when the threshold is below 2 sigma so that faint sources are not
        cut right after detection.
    mag_threshold : float, optional
        Minimum brightness excess, in magnitudes, required for a source that
        coincides with a reference-catalogue entry to be kept as a candidate.
    """
    # Resolve the effective gain (e-/ADU) exactly like the photometry error
    # model: explicit EGAIN/CCDGAIN/CVF keywords first, driver-gain cameras
    # (QHY/ZWO) recognised so their abstract GAIN setting is not misused.
    # Replaces the old 65535 / max(image) heuristic.
    gain = resolve_effective_gain(header, image)

    header, _ = fix_header(header)
    wcs, wcs_error, _ = safe_wcs_create(header)
    if wcs is None:
        st.info(f"Transient search skipped: invalid celestial WCS: {wcs_error}")
        return []

    # Check hemisphere using astropy
    _ = SkyCoord(ra=ra_center * u.degree, dec=dec_center * u.degree, frame="icrs")
    is_southern = dec_center < 0

    # Auto-select catalog based on hemisphere if not specified or if PanSTARRS
    if is_southern:
        catalog = "skymapper"
        st.info(
            f"🌏 Southern hemisphere detected (Dec={dec_center:.2f}°). Using SkyMapper catalog."
        )
    else:
        catalog = "ps1"
        st.info(
            f"🌍 Northern hemisphere detected (Dec={dec_center:.2f}°). Using PanSTARRS catalog."
        )
    image = np.ascontiguousarray(image, dtype=np.float32)
    if mask is not None:
        mask = np.asarray(mask, dtype=bool)

    # Detect objects with SExtractor through stdpipe, as done at the start of
    # the pipeline for astrometry. SExtractor handles the background itself.
    # stdpipe returns None (instead of raising) when the binary cannot be found
    # or the run fails, so that case is reported separately from a genuine
    # empty detection and falls back to the built-in SEP detector.
    detection_params = {
        "mask": mask,
        "thresh": detect_thresh,
        "aper": max(1.5 * fwhm, 1.5),
        "gain": gain,
        "edge": 10,
        "bg_size": 64,
        "wcs": wcs,
        "sn": 3.0 if detect_thresh >= 2.0 else 2.0,
        "verbose": False,
    }
    try:
        obj = photometry.get_objects_sextractor(image, **detection_params)
    except Exception as e:
        st.error(f"SExtractor source detection failed: {e}")
        return []

    if obj is None:
        reason = (
            "the SExtractor binary was not found on PATH"
            if not _sextractor_binary_available()
            else "SExtractor returned no result"
        )
        st.info(
            f"SExtractor source detection unavailable ({reason}). "
            "Falling back to the built-in SEP detector."
        )
        try:
            obj = photometry.get_objects_sep(image, **detection_params)
        except Exception as e:
            st.error(f"SEP fallback source detection failed: {e}")
            return []
        if obj is None:
            st.error(
                "Source detection failed: neither SExtractor nor the SEP "
                "fallback returned a result. Install SExtractor (or the "
                "'sep' package used by stdpipe) to use the transient finder."
            )
            return []

    if len(obj) == 0:
        st.warning("No objects found in the image.")
        return []

    st.success(f"Found {len(obj)} objects in the image.")

    # Make sure sky coordinates are available (normally set via wcs above)
    if "ra" not in obj.colnames or "dec" not in obj.colnames:
        ra_obj, dec_obj = wcs.all_pix2world(obj["x"], obj["y"], 0)
        obj["ra"] = ra_obj
        obj["dec"] = dec_obj

    # Cross-match detections with photometry_table to get PSF magnitudes
    if photometry_table is not None and len(photometry_table) > 0:
        # Get coordinates from photometry_table
        phot_ra = photometry_table["ra"]
        phot_dec = photometry_table["dec"]

        # Cross-match detections with the photometry table. Both lists come
        # from the same image and WCS, so a seeing-sized radius is enough.
        # The previous fixed 10 arcsec radius is several FWHM in typical
        # seeing and - because spherical_match() returns *all* pairs inside
        # the radius - produced many-to-many matches in crowded fields, which
        # duplicated candidates and could attach the wrong PSF magnitude.
        match_radius_arcsec = float(np.clip(fwhm * pixel_scale, 1.0, 4.0))
        match_radius = match_radius_arcsec / 3600.0  # arcsec -> degrees
        oidx, pidx, match_dist = stdpipe_astrometry.spherical_match(
            obj["ra"], obj["dec"], phot_ra, phot_dec, match_radius
        )

        if len(oidx) > 0:
            # Keep only the nearest photometry counterpart for each detection
            # so that every candidate gets exactly one PSF magnitude.
            nearest = np.argsort(match_dist)
            oidx, pidx = oidx[nearest], pidx[nearest]
            _, first = np.unique(oidx, return_index=True)
            oidx, pidx = oidx[first], pidx[first]

            # Keep only matched objects
            obj = obj[oidx]

            # PSF photometry is the reference for transient candidates, but
            # the pipeline may have run without PSF fitting. In that case fall
            # back to the 1.1 x FWHM aperture magnitude, which is already
            # aperture-corrected to the total flux scale.
            magnitude_source = TRANSIENT_PSF_SOURCE
            mag_col, mag_err_col = _resolve_photometry_columns(
                photometry_table, "psf_mag", "psf_mag_err", filter_cat
            )
            if mag_col is None or mag_err_col is None:
                magnitude_source = TRANSIENT_APERTURE_FALLBACK_SOURCE
                mag_col, mag_err_col = _resolve_photometry_columns(
                    photometry_table,
                    "aperture_mag_1_1",
                    "aperture_mag_err_1_1",
                    filter_cat,
                )
            if mag_col is None or mag_err_col is None:
                st.error(
                    "Neither PSF nor 1.1 x FWHM aperture magnitude columns are "
                    "available in the photometry table for transient filtering."
                )
                return []

            # Get magnitudes from photometry_table for the matched sources
            mag_calib = np.asarray(photometry_table[mag_col], dtype=float)[pidx]
            mag_calib_err = np.asarray(photometry_table[mag_err_col], dtype=float)[pidx]

            # The PSF columns may exist without a usable measurement for the
            # matched detections (failed fit -> NaN); fall back in that case too.
            if not (np.isfinite(mag_calib).any() and np.isfinite(mag_calib_err).any()):
                alt_mag_col, alt_mag_err_col = _resolve_photometry_columns(
                    photometry_table,
                    "aperture_mag_1_1",
                    "aperture_mag_err_1_1",
                    filter_cat,
                )
                if alt_mag_col is not None and alt_mag_err_col is not None:
                    magnitude_source = TRANSIENT_APERTURE_FALLBACK_SOURCE
                    mag_col, mag_err_col = alt_mag_col, alt_mag_err_col
                    mag_calib = np.asarray(photometry_table[mag_col], dtype=float)[pidx]
                    mag_calib_err = np.asarray(
                        photometry_table[mag_err_col], dtype=float
                    )[pidx]

            # Add photometry as mag_calib (reference magnitude for transients)
            obj["mag_calib"] = mag_calib
            obj["mag_calib_err"] = mag_calib_err
        else:
            st.info("No matches found between detections and PSF photometry table")
            return []
    else:
        st.info("No photometry_table provided - cannot get PSF magnitudes")
        return []

    # Query the reference catalogue. VizieR's VOTable service (primary and
    # astroquery mirrors) answers with no catalogue table at all while its data
    # service is degraded, which used to be reported as an empty field. The
    # ASU-TSV interface of the mirrors is tried next, and a catalogue that
    # cannot be retrieved at all is reported as such.
    vizier_id = catalogs.catalogs.get(catalog, {}).get("vizier", catalog)
    catalog_filters = {reference_magnitude_column(catalog, filter_name): mag_limit}
    cat = None
    catalog_error = None
    try:
        cat, used_vizier_fallback = get_vizier_catalog_with_fallback(
            catalogs,
            ra_center,
            dec_center,
            sr,
            catalog,
            filters=catalog_filters,
        )
        if used_vizier_fallback:
            st.info("VizieR primary mirror unavailable; using a fallback mirror.")
    except Exception as e:
        catalog_error = e

    if cat is None or len(cat) == 0:
        try:
            cat, tsv_server = query_vizier_asu_tsv(
                vizier_id,
                ra_center,
                dec_center,
                sr,
                filters=catalog_filters,
            )
        except RuntimeError as tsv_error:
            cause = catalog_error if catalog_error is not None else "no table returned"
            st.error(
                f"Reference catalogue unavailable: could not retrieve {catalog} "
                f"({vizier_id}) around RA={ra_center:.3f}, Dec={dec_center:.3f} "
                f"(radius {sr:.3f} deg). Transient candidates cannot be "
                "identified without it - this is a catalogue-service failure, "
                f"not an empty field ({cause}; {tsv_error})."
            )
            return []
        st.info(
            "VizieR VOTable service returned no catalogue; the ASU-TSV "
            f"interface of {tsv_server} answered instead."
        )

    if len(cat) == 0:
        st.info(
            f"Reference catalogue {catalog} ({vizier_id}) has no sources within "
            f"{sr:.3f} deg of RA={ra_center:.3f}, Dec={dec_center:.3f}; no "
            "transient candidates can be identified in this field."
        )
        return []

    st.write(f"Catalog query returned {len(cat)} sources.")
    ra_col, dec_col = _normalise_catalog_columns(cat)
    if ra_col is None or dec_col is None:
        st.error(f"ERROR: Could not find RA/DEC columns. Available: {cat.colnames}")
        return []
    st.write(f"✓ Added ra/dec columns from '{ra_col}'/'{dec_col}'")

    obj = Table(obj)
    if "flag" in obj.colnames and "flags" not in obj.colnames:
        obj["flag"].name = "flags"  # Rename to 'flags' for compatibility
    elif "flags" not in obj.colnames:
        obj["flags"] = np.zeros(len(obj), dtype=int)

    # Build vizier catalog list - include all useful catalogs
    # Note: 'apass' and 'gsc' excluded due to RA/DEC column naming issues in stdpipe
    vizier_catalogs = ["gaiaedr3", "ps1", "skymapper", "sdss", "atlas", "apass", "gsc"]

    # First, run filter_transient_candidates WITHOUT SkyBoT (it has column naming
    # issues in stdpipe).
    def _filter_candidates(vizier_list):
        return pipeline.filter_transient_candidates(
            obj,
            cat=cat,
            # PanSTARRS serves RAJ2000/DEJ2000 but SkyMapper serves
            # RAICRS/DEICRS, while stdpipe defaults to RAJ2000/DEJ2000, so the
            # resolved names must be passed or southern fields fail with
            # KeyError: 'RAJ2000'.
            cat_col_ra=ra_col,
            cat_col_dec=dec_col,
            # 'fwhm' is in pixels and 'pixscale' must be in deg/pixel (our
            # 'pixel_scale' is arcsec/pixel), so stdpipe derives the catalogue
            # matching radius as half the FWHM.  Previously an already
            # arcsec-scaled FWHM was passed with no pixscale, and the radius
            # silently fell back to a fixed 1 arcsec.
            fwhm=fwhm,
            pixscale=pixel_scale / 3600.0,
            time=header.get("DATE-OBS", None),
            skybot=False,  # Disable stdpipe's SkyBoT - we'll do our own
            vizier=vizier_list,
            vizier_checker_fn=lambda xobj, xcat, catname: checker_fn(
                xobj,
                xcat,
                catname,
                filter_mag=filter_cat,
                mag_threshold=mag_threshold,
            ),
            ned=False,
            verbose=True,
            flagged=True,
            # SEP flag bits, not stdpipe/SExtractor ones (see SEP_REJECT_FLAGS):
            # the stdpipe default (0x7F00) never matches raw SEP flags.
            flagmask=SEP_REJECT_FLAGS,
        )

    import traceback

    candidates = None
    filter_error = None
    filter_traceback = None
    for attempt in range(1, TRANSIENT_FILTER_ATTEMPTS + 1):
        try:
            candidates = _filter_candidates(vizier_catalogs)
            filter_error = None
            break
        except Exception as e:
            filter_error = e
            filter_traceback = traceback.format_exc()
            if attempt == TRANSIENT_FILTER_ATTEMPTS or not _is_transient_network_error(
                e
            ):
                break
            time.sleep(TRANSIENT_FILTER_RETRY_DELAY_SECONDS)

    if filter_error is not None:
        if not _is_transient_network_error(filter_error):
            st.error(f"Error during transient filtering: {filter_error}")
            st.error(filter_traceback)
            return []
        # The extra VizieR cross-match runs through the CDS X-Match service.
        # When it is unreachable, keep the reference-survey filtering (which
        # is local) instead of losing every candidate to a remote outage.
        try:
            candidates = _filter_candidates([])
            st.info(
                "CDS X-Match is unreachable, so the extra VizieR cross-match ("
                f"{', '.join(vizier_catalogs)}) was skipped after "
                f"{TRANSIENT_FILTER_ATTEMPTS} attempts: {filter_error}. "
                "Candidates were only checked against the reference survey "
                "catalogue, so objects present in those catalogues may remain."
            )
        except Exception as e:
            st.error(f"Error during transient filtering: {e}")
            st.error(traceback.format_exc())
            return []

    # Now apply our own SkyBoT filtering to remove Solar System objects
    obs_time = header.get("DATE-OBS", None)
    if candidates is not None and len(candidates) > 0 and obs_time is not None:
        candidates = filter_skybot_candidates(candidates, obs_time)

    if candidates is None:
        st.warning("No candidates returned from filtering.")
        return []

    # Remove candidates with invalid magnitude errors (inf or nan)
    valid_errors = np.isfinite(candidates["mag_calib_err"])
    n_invalid = len(candidates) - np.sum(valid_errors)
    if n_invalid > 0:
        candidates = candidates[valid_errors]

    st.success(
        f"Candidate filtering complete. Found {len(candidates)} potential transients."
    )

    if len(candidates) > 10:
        if len(candidates) > 50:
            st.info(
                "⚠️ Too many candidates found (>50). Please refine your search criteria."
            )
            st.info("(⚠️ Possibly due to a crowded field, filter band or bad S/N)")

    st.info(
        "Generating cutouts and retrieving template images for the first 10 candidates (best S/N first)..."
    )
    # Sort by best S/N: smallest mag_calib_err = highest S/N (S/N ≈ 1.0857 / mag_err)
    sorted_indices = np.argsort(candidates["mag_calib_err"])
    sorted_candidates = candidates[sorted_indices]
    _show_candidate_cutouts(image, header, sorted_candidates, filter_name, dec_center)

    # Let the Streamlit app warn the user when candidates rely on the aperture
    # fallback instead of PSF photometry.
    candidates.meta[TRANSIENT_MAGNITUDE_SOURCE_META] = magnitude_source
    return candidates


def _show_candidate_cutouts(
    image, header, sorted_candidates, filter_name, dec_center, limit=10
):
    """Display a science/template cutout for each transient candidate.

    hips2fits is queried for the first candidate only: when every fallback
    fails, the service is down and the remaining candidates are shown with
    their science frame alone after a single one-line note, instead of waiting
    through the same timeouts again.
    """
    hips_service_down = False
    coverage_note_shown = False
    for _, cand in list(enumerate(sorted_candidates))[:limit]:
        # Convert row to dict for stdpipe compatibility
        cand_dict = {col: cand[col] for col in cand.colnames}
        # Create the cutout from image based on the candidate
        cutout = cutouts.get_cutout(image, cand_dict, 25, header=header)
        # The cutout's header carries the WCS, so the template matches its
        # exact field of view. _fetch_hips_template walks the chain within one
        # time budget: the reference survey through hips2fits, then that
        # survey's own cutout service (PS1 north, SkyMapper south).
        cand_dec = float(cand_dict.get("dec", dec_center))
        cutout["template"] = None
        if not hips_service_down:
            try:
                cutout["template"], _template_survey = _fetch_hips_template(
                    cutout.get("header"), filter_name, cand_dec
                )
            except Exception:
                # HipsTemplateServiceError: no CDS host answered in time.
                hips_service_down = True
                st.info(HIPS_TEMPLATE_CONNECTION_MESSAGE)
            else:
                if cutout["template"] is None and not coverage_note_shown:
                    coverage_note_shown = True
                    st.info(HIPS_TEMPLATE_COVERAGE_MESSAGE)

        # Now we have two image planes in the cutout - let's display them
        fig = plot_cutout(
            cutout,
            # Image planes to display
            planes=["image", "template"],
            # Percentile-based scaling and asinh stretching for better visualization
            qq=[1, 99],
            stretch="linear",
        )
        st.pyplot(fig)
        plt.close(fig)


# Magnitude / error columns used for the Astro-Colibri cutout titles, in
# descending order of preference.
ASTROCOLIBRI_MAG_COLUMNS = ("psf_mag", "aperture_mag_1_3", "aperture_mag_1_1")
ASTROCOLIBRI_MAG_ERR_COLUMNS = (
    "psf_mag_err",
    "aperture_mag_err_1_3",
    "aperture_mag_err_1_1",
)


def _first_finite_value(row, columns):
    """Return the first finite float found in *row* for *columns*, else None."""
    for column in columns:
        if column in row and row[column] is not None:
            try:
                value = float(row[column])
            except (TypeError, ValueError):
                continue
            if np.isfinite(value):
                return value
    return None


def _with_prefixed_columns(row, legacy_columns):
    """Expand legacy names with filter-prefixed variants present in *row*.

    The exported table drops ``psf_mag`` & co. in favour of e.g.
    ``rapasg_psf_mag``, so both forms must be searched.
    """
    available = list(getattr(row, "index", row))
    expanded = []
    for legacy in legacy_columns:
        expanded.append(legacy)
        expanded.extend(
            c for c in available if c.endswith("_" + legacy) and c not in expanded
        )
    return expanded


def select_astrocolibri_magnitude(row):
    """Return the best available finite magnitude for an Astro-Colibri row."""
    return _first_finite_value(
        row, _with_prefixed_columns(row, ASTROCOLIBRI_MAG_COLUMNS)
    )


def select_astrocolibri_magnitude_error(row):
    """Return the best available finite magnitude error for a row."""
    return _first_finite_value(
        row, _with_prefixed_columns(row, ASTROCOLIBRI_MAG_ERR_COLUMNS)
    )


def sanitize_astrocolibri_name(name) -> str:
    """Return a filesystem-safe token derived from an Astro-Colibri name."""
    return "".join(c if c.isalnum() or c in "_-" else "_" for c in str(name))


# Template cutouts come from the reference survey: PanSTARRS/DR1 in the
# north, SkyMapper/DR4 in the south. The survey is requested from CDS HiPS
# first; when hips2fits cannot deliver it (no tiles at the position, an
# unreachable host), the survey's own cutout service is queried instead: the
# PS1 Image Cutout Service for northern fields, the SkyMapper Image Cutout
# Service for southern ones. Both answer with a FITS stamp carrying a WCS,
# which is resampled onto the science cutout so the panels stay aligned.
#
# hips2fits is queried directly, so every request carries an explicit timeout:
# one request never waits more than HIPS2FITS_TIMEOUT_SECONDS and the whole
# chain stops at HIPS_TEMPLATE_TIMEOUT_SECONDS, so an unreachable service
# delays a cutout by at most 30 seconds.
HIPS2FITS_URLS = (
    "https://alasky.cds.unistra.fr/hips-image-services/hips2fits",
    "https://alasky.u-strasbg.fr/hips-image-services/hips2fits",
)
HIPS2FITS_TIMEOUT_SECONDS = 10.0
HIPS_TEMPLATE_TIMEOUT_SECONDS = 30.0

# Survey cutout services, documented at
# https://outerspace.stsci.edu/spaces/PANSTARRS/pages/298812251 and
# https://skymapper.anu.edu.au/how-to-access/ . ps1filenames.py lists the
# skycell file covering a position and fitscut.cgi extracts the stamp from it;
# the SkyMapper DR4 Simple Image Access service lists the available cutouts
# with the URL of each FITS stamp in its get_fits column.
PS1_FILENAMES_URL = "https://ps1images.stsci.edu/cgi-bin/ps1filenames.py"
PS1_FITSCUT_URL = "https://ps1images.stsci.edu/cgi-bin/fitscut.cgi"
PS1_FILTERS = "grizy"
PS1_PIXEL_SCALE_ARCSEC = 0.25
PS1_CUTOUT_LABEL = "PanSTARRS/DR1/{band} (cutout service)"
SKYMAPPER_SIAP_URL = "https://api.skymapper.nci.org.au/public/siap/dr4/query"
SKYMAPPER_HOST = "https://api.skymapper.nci.org.au"
SKYMAPPER_FILTERS = "uvgriz"
SKYMAPPER_CUTOUT_LABEL = "SkyMapper/DR4/{band} (cutout service)"
# The cutout services are called with at most this much time per request, and
# never past the shared template deadline.
SURVEY_CUTOUT_TIMEOUT_SECONDS = 10.0

# One-line notes shown under a cutout instead of the full requests error.
HIPS_TEMPLATE_CONNECTION_MESSAGE = (
    "No cutouts: connection problem with the survey image services."
)
HIPS_TEMPLATE_COVERAGE_MESSAGE = (
    "No cutouts: no reference-survey coverage at this position."
)


class HipsTemplateServiceError(RuntimeError):
    """No template service answered the cutout requests.

    Raised when neither CDS hips2fits nor the reference survey's own cutout
    service could be reached. The exception text keeps the services and the
    last network error for debugging; the app only shows
    HIPS_TEMPLATE_CONNECTION_MESSAGE.
    """


def _hips_template_surveys(filter_name, dec_center):
    """Return the HiPS identifiers tried for a template.

    PanSTARRS/DR1 (north) or SkyMapper/DR4 (south) is the reference survey.
    When hips2fits cannot deliver it, :func:`_fetch_survey_cutout` asks the
    survey's own cutout service for the same field.
    """
    primary = "SkyMapper/DR4/" if dec_center < 0 else "PanSTARRS/DR1/"
    return [primary + filter_name]

def _fix_panstarrs_scaling(image, hips):
    """Undo the non-linear asinh scaling of the PanSTARRS HiPS, as stdpipe."""
    if "PanSTARRS" not in hips or hips == "PanSTARRS/DR1/g":
        return image
    x = image * 0.4 * np.log(10)
    with np.errstate(over="ignore", invalid="ignore"):
        return np.exp(x) - np.exp(-x)


def _hips2fits_image(url, hips, params, timeout):
    """Download one template image from one hips2fits host."""
    from astropy.io import fits

    response = requests.get(url, params={**params, "hips": hips}, timeout=timeout)
    response.raise_for_status()
    with fits.open(io.BytesIO(response.content)) as hdul:
        return np.asarray(hdul[0].data, dtype=float)


def _fetch_hips_template_direct(cutout_header, surveys, deadline=None):
    """Fetch a template straight from hips2fits, within a time budget.

    A request never waits longer than ``HIPS2FITS_TIMEOUT_SECONDS`` and the
    survey/host chain stops once *deadline* (default: now plus
    ``HIPS_TEMPLATE_TIMEOUT_SECONDS``) passes, so an unreachable CDS service
    cannot stall the cutouts for minutes.

    Returns ``(template, survey)``; raises ``HipsTemplateServiceError`` when no
    host answered at all.
    """
    from astropy.wcs import WCS

    if deadline is None:
        deadline = time.monotonic() + HIPS_TEMPLATE_TIMEOUT_SECONDS
    if cutout_header is None:
        return None, None
    try:
        wcs = WCS(cutout_header)
        params = {
            "width": int(cutout_header["NAXIS1"]),
            "height": int(cutout_header["NAXIS2"]),
            "coordsys": "icrs",
            "format": "fits",
            "wcs": json.dumps(dict(wcs.to_header(relax=True))),
        }
    except Exception:
        return None, None
    if not wcs.is_celestial:
        return None, None

    answered = False
    last_error = None
    for hips in surveys:
        for url in HIPS2FITS_URLS:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                image = _hips2fits_image(
                    url, hips, params, min(HIPS2FITS_TIMEOUT_SECONDS, remaining)
                )
            except Exception as e:
                last_error = e
                continue
            answered = True
            if np.isfinite(image).any():
                return _fix_panstarrs_scaling(image, hips), hips
            break  # This survey has no tiles here: try the next one.
        if deadline - time.monotonic() <= 0:
            break
    if not answered and last_error is not None:
        raise HipsTemplateServiceError(
            "hips2fits did not answer for " + ", ".join(surveys) + f": {last_error}"
        )
    return None, None


def _cutout_geometry(cutout_header):
    """Return ``(ra, dec, width_deg, height_deg)`` of a cutout header.

    The centre and the angular size come from the cutout's own WCS, so a
    survey cutout covers the same sky region as the science stamp. ``None`` is
    returned when the header carries no usable celestial WCS.
    """
    from astropy.wcs import WCS
    from astropy.wcs.utils import proj_plane_pixel_scales

    try:
        wcs = WCS(cutout_header)
        if not wcs.is_celestial:
            return None
        nx = int(cutout_header["NAXIS1"])
        ny = int(cutout_header["NAXIS2"])
        ra, dec = wcs.all_pix2world(nx / 2.0, ny / 2.0, 0)
        scales = np.asarray(proj_plane_pixel_scales(wcs), dtype=float)
    except Exception:
        return None
    ra, dec = float(np.ravel(ra)[0]), float(np.ravel(dec)[0])
    if not (np.isfinite(ra) and np.isfinite(dec)):
        return None
    if scales.size != 2 or not np.all(np.isfinite(scales)) or not np.all(scales):
        return None
    return ra, dec, nx * abs(scales[0]), ny * abs(scales[1])


def _resample_to_cutout(image, source_header, cutout_header):
    """Resample a survey stamp onto the science cutout pixel grid.

    The survey stamp covers the same position but a different pixel grid (0.25
    arcsec/pixel for PS1, a rotated CCD frame for SkyMapper), so it is sampled
    through its own WCS. ``None`` is returned when either WCS is unusable.
    """
    from astropy.wcs import WCS
    from scipy.ndimage import map_coordinates

    try:
        source_wcs = WCS(source_header)
        target_wcs = WCS(cutout_header)
        if not (source_wcs.is_celestial and target_wcs.is_celestial):
            return None
        ny = int(cutout_header["NAXIS2"])
        nx = int(cutout_header["NAXIS1"])
        yy, xx = np.mgrid[0:ny, 0:nx]
        ra, dec = target_wcs.all_pix2world(xx, yy, 0)
        sx, sy = source_wcs.all_world2pix(ra, dec, 0)
        if not (np.isfinite(sx).any() and np.isfinite(sy).any()):
            return None
        return map_coordinates(
            np.asarray(image, dtype=float),
            [sy, sx],
            order=1,
            cval=np.nan,
            mode="constant",
        )
    except Exception:
        return None


def _survey_stamp_template(content, cutout_header):
    """Read a survey FITS stamp and resample it onto the cutout grid.

    Returns ``None`` when the response is not a usable two-dimensional image
    or cannot be resampled.
    """
    from astropy.io import fits

    try:
        with fits.open(io.BytesIO(content)) as hdul:
            image = np.asarray(hdul[0].data, dtype=float)
            source_header = hdul[0].header.copy()
    except Exception:
        return None
    if image.ndim != 2 or not np.isfinite(image).any():
        return None
    template = _resample_to_cutout(image, source_header, cutout_header)
    if template is None or not np.isfinite(template).any():
        return None
    return template


def _ps1_band(filter_name):
    """Return the PS1 filter to request for *filter_name* (``r`` if absent)."""
    band = str(filter_name or "r").strip().lower()
    return band if band in PS1_FILTERS else "r"


def _fetch_ps1_cutout(
    cutout_header, filter_name, ra, dec, width_deg, height_deg, deadline
):
    """Fetch a template stamp from the PS1 Image Cutout Service.

    ``ps1filenames.py`` returns the skycell file covering the position for the
    requested filter, and ``fitscut.cgi`` extracts the stamp from it in FITS
    format. Returns ``(template, survey)``; raises
    ``HipsTemplateServiceError`` when the service cannot be reached.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HipsTemplateServiceError("no time left for the PS1 cutout service")
    band = _ps1_band(filter_name)
    try:
        response = requests.get(
            PS1_FILENAMES_URL,
            params={"ra": ra, "dec": dec, "filters": band},
            timeout=min(SURVEY_CUTOUT_TIMEOUT_SECONDS, remaining),
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise HipsTemplateServiceError(f"PS1 cutout service unreachable: {e}")
    try:
        listing = Table.read(response.text, format="ascii")
    except Exception:
        return None, None
    if len(listing) == 0 or "filename" not in listing.colnames:
        return None, None
    filename = str(listing["filename"][0]).strip()
    if not filename:
        return None, None

    # fitscut.cgi works in PS1 pixels (0.25 arcsec/pixel); ask for the same
    # field of view as the science cutout, capped at the 6000 px limit.
    size = int(round(max(width_deg, height_deg) * 3600.0 / PS1_PIXEL_SCALE_ARCSEC))
    size = int(np.clip(size, 1, 6000))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, None
    try:
        response = requests.get(
            PS1_FITSCUT_URL,
            params={
                "ra": ra,
                "dec": dec,
                "size": size,
                "format": "fits",
                "red": filename,
            },
            timeout=min(SURVEY_CUTOUT_TIMEOUT_SECONDS, remaining),
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise HipsTemplateServiceError(f"PS1 cutout service unreachable: {e}")

    template = _survey_stamp_template(response.content, cutout_header)
    if template is None:
        return None, None
    return template, PS1_CUTOUT_LABEL.format(band=band)


def _fetch_skymapper_cutout(
    cutout_header, filter_name, ra, dec, width_deg, height_deg, deadline
):
    """Fetch a template stamp from the SkyMapper DR4 cutout service.

    The Simple Image Access query lists the cutouts covering the position and
    the ``get_fits`` column holds the URL of each FITS stamp, which is then
    downloaded. Returns ``(template, survey)``; raises
    ``HipsTemplateServiceError`` when the service cannot be reached.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HipsTemplateServiceError(
            "no time left for the SkyMapper cutout service"
        )
    band = str(filter_name or "r").strip().lower()
    if band not in SKYMAPPER_FILTERS:
        band = "r"
    # The service restricts a cutout side to 10 arcmin.
    size = min(max(width_deg, height_deg), 10.0 / 60.0)
    try:
        response = requests.get(
            SKYMAPPER_SIAP_URL,
            params={
                "POS": f"{ra},{dec}",
                "SIZE": f"{size:.6f}",
                "BAND": band,
                "FORMAT": "image/fits",
                "INTERSECT": "CENTER",
                "RESPONSEFORMAT": "CSV",
            },
            timeout=min(SURVEY_CUTOUT_TIMEOUT_SECONDS, remaining),
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise HipsTemplateServiceError(f"SkyMapper cutout service unreachable: {e}")
    try:
        listing = pd.read_csv(io.StringIO(response.text))
    except Exception:
        return None, None
    if len(listing) == 0:
        return None, None
    url = None
    for column in ("get_fits", "get_image"):
        if column not in listing.columns:
            continue
        value = listing[column].iloc[0]
        if isinstance(value, str) and value.strip():
            url = value.strip()
            break
    if url is None:
        return None, None
    if url.startswith("/"):
        url = SKYMAPPER_HOST + url
    elif not url.lower().startswith("http"):
        return None, None

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, None
    try:
        response = requests.get(
            url, timeout=min(SURVEY_CUTOUT_TIMEOUT_SECONDS, remaining)
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise HipsTemplateServiceError(f"SkyMapper cutout service unreachable: {e}")

    template = _survey_stamp_template(response.content, cutout_header)
    if template is None:
        return None, None
    return template, SKYMAPPER_CUTOUT_LABEL.format(band=band)


def _fetch_survey_cutout(cutout_header, filter_name, dec_center, deadline):
    """Fetch the reference-survey stamp from the survey's own cutout service.

    The PS1 Image Cutout Service serves northern fields and the SkyMapper
    Image Cutout Service southern ones. Returns ``(template, survey)``;
    ``(None, None)`` when the service answers without usable pixels, and
    ``HipsTemplateServiceError`` when it cannot be reached.
    """
    geometry = _cutout_geometry(cutout_header)
    if geometry is None:
        return None, None
    ra, dec, width_deg, height_deg = geometry
    if dec_center < 0:
        return _fetch_skymapper_cutout(
            cutout_header, filter_name, ra, dec, width_deg, height_deg, deadline
        )
    return _fetch_ps1_cutout(
        cutout_header, filter_name, ra, dec, width_deg, height_deg, deadline
    )


def _fetch_hips_template(cutout_header, filter_name, dec_center):
    """Fetch a template matching *cutout_header*.

    Asks CDS hips2fits for the reference survey of the hemisphere first; when
    that does not yield a usable stamp, the same survey is requested from its
    own cutout service (PS1 north, SkyMapper south). The whole chain stays
    within ``HIPS_TEMPLATE_TIMEOUT_SECONDS``, and a service is abandoned on
    error, on no response, or when the field has no usable pixels in it.

    Returns ``(template, survey)`` with the survey identifier; ``template`` is
    None when the services answered but none had usable (finite, non-empty)
    data. Raises ``HipsTemplateServiceError`` when nothing answered.
    """
    if cutout_header is None:
        return None, None
    filter_name = filter_name or "r"
    deadline = time.monotonic() + HIPS_TEMPLATE_TIMEOUT_SECONDS
    answered = False
    failures = []

    try:
        template, survey = _fetch_hips_template_direct(
            cutout_header,
            _hips_template_surveys(filter_name, dec_center),
            deadline=deadline,
        )
    except HipsTemplateServiceError as e:
        failures.append(str(e))
    else:
        if template is not None:
            return template, survey
        answered = True

    try:
        template, survey = _fetch_survey_cutout(
            cutout_header, filter_name, dec_center, deadline
        )
    except HipsTemplateServiceError as e:
        failures.append(str(e))
    else:
        if template is not None:
            return template, survey
        answered = True

    if answered:
        return None, None
    raise HipsTemplateServiceError(
        "; ".join(failures) or "no template service answered"
    )


def _plot_match_cutouts(
    match_rows: pd.DataFrame,
    image: np.ndarray,
    header: Header,
    wcs: Any,
    output_dir: str,
    base_filename: str,
    filter_name: str,
    dec_center: float,
    *,
    name_col: str,
    type_col: str | None,
    classification_col: str | None,
    file_tag: str,
    label: str,
    interactive: bool = True,
) -> list[str]:
    """Plot and save the science/template cutout of each cross-matched row.

    Shared by the Astro-Colibri and TNS cutouts. With ``interactive`` the
    figure is also rendered in the Streamlit app; without it (batch jobs) only
    the PNG is written, so it ends up in the result archive.
    """
    import os

    saved_paths = []
    # One HiPS request per run: after an outage the remaining cutouts keep
    # their science frame only, and a coverage gap is noted just once.
    hips_service_down = False
    coverage_note_shown = False
    for i, (_, row) in enumerate(match_rows.iterrows()):
        # Build a minimal dict compatible with stdpipe's get_cutout
        ra = row.get("ra")
        dec = row.get("dec")
        if ra is None or dec is None or not (np.isfinite(ra) and np.isfinite(dec)):
            continue

        # Retrieve the best available magnitude / error for the title
        mag_val = select_astrocolibri_magnitude(row)
        mag_err_val = select_astrocolibri_magnitude_error(row)

        name = row.get(name_col, f"{label}_{i + 1}")
        if name is None or (isinstance(name, float) and not np.isfinite(name)):
            name = f"{label}_{i + 1}"
        match_type = row.get(type_col, "") if type_col else ""
        classification = (
            row.get(classification_col, "") if classification_col else ""
        )

        # Derive pixel position from the WCS so the cutout is always centred
        # on the matched source, whatever the photometry column naming is.
        try:
            x, y = wcs.all_world2pix(float(ra), float(dec), 0)
        except Exception as e:
            if interactive:
                st.info(f"Could not compute pixel position for {name}: {e}")
            continue
        if not (np.isfinite(x) and np.isfinite(y)):
            continue
        cand_dict = {"ra": ra, "dec": dec, "x": float(x), "y": float(y)}

        try:
            cutout = cutouts.get_cutout(image, cand_dict, 25, header=header)
        except Exception as e:
            if interactive:
                st.info(f"Could not create cutout for {name}: {e}")
            continue

        survey = None
        cutout["template"] = None
        if not hips_service_down:
            try:
                cutout["template"], survey = _fetch_hips_template(
                    cutout.get("header"), filter_name, float(dec)
                )
            except Exception:
                # HipsTemplateServiceError: no CDS host answered in time.
                hips_service_down = True
                if interactive:
                    st.info(HIPS_TEMPLATE_CONNECTION_MESSAGE)
            else:
                if cutout["template"] is None and not coverage_note_shown:
                    coverage_note_shown = True
                    if interactive:
                        st.info(HIPS_TEMPLATE_COVERAGE_MESSAGE)

        # Build a descriptive title
        title_parts = [str(name)]
        if match_type is not None and pd.notna(match_type) and str(match_type).strip():
            title_parts.append(str(match_type).strip())
        if (
            classification is not None
            and pd.notna(classification)
            and str(classification).strip()
        ):
            title_parts.append(str(classification).strip())
        if mag_val is not None:
            mag_str = f"mag={mag_val:.2f}"
            if mag_err_val is not None:
                mag_str += f" ± {mag_err_val:.3f}"
            title_parts.append(mag_str)
        if survey:
            title_parts.append(f"ref: {survey}")
        title = " | ".join(title_parts)

        fig = plot_cutout(
            cutout,
            planes=["image", "template"],
            qq=[1, 99],
            stretch="linear",
            title=title,
            mark_ra=ra,
            mark_dec=dec,
            mark_r=8,
        )
        if interactive:
            st.pyplot(fig)

        # Save PNG to output_dir so it ends up in the ZIP
        try:
            safe_name = sanitize_astrocolibri_name(name)
            png_filename = (
                f"{base_filename}_{file_tag}_{i + 1:02d}_{safe_name}.png"
            )
            png_path = os.path.join(output_dir, png_filename)
            fig.savefig(png_path, dpi=100, bbox_inches="tight")
            saved_paths.append(png_path)
        except Exception as e:
            if interactive:
                st.info(f"Could not save {label} cutout PNG: {e}")

        plt.close(fig)

    if saved_paths and interactive:
        st.success(
            f"Saved {len(saved_paths)} {label} cutout image(s) to the results archive."
        )

    return saved_paths


def plot_astrocolibri_cutouts(
    final_table: pd.DataFrame | None,
    image: np.ndarray | None,
    header: Header | dict[str, Any] | None,
    output_dir: str,
    base_filename: str,
    filter_name: str = "r",
    dec_center: float = 0.0,
    interactive: bool = True,
) -> list[str] | None:
    """Display and save cutout images for all Astro-Colibri cross-matches.

    Iterates over rows in *final_table* where ``astrocolibri_name`` is set,
    retrieves a HiPS survey template for the position, displays the image /
    template pair in the Streamlit app and saves a PNG to *output_dir* so it
    is included in the final ZIP archive.

    Parameters
    ----------
    final_table : pandas.DataFrame
        Enhanced photometry catalog (output of ``enhance_catalog``).
    image : numpy.ndarray
        2-D science image array.
    header : astropy FITS header
        Header of the science image (must contain WCS).
    output_dir : str
        Directory where PNG files are saved.
    base_filename : str
        Prefix for output file names.
    filter_name : str, optional
        Survey filter to use for the HiPS template (default: ``"r"``).
    dec_center : float, optional
        Declination of the field centre in degrees. Used to pick the
        hemisphere-appropriate survey (PanSTARRS north / SkyMapper south).
    interactive : bool, optional
        Render the figures in Streamlit (default). A batch run passes
        ``False`` and only writes the PNGs for the result archive.
    """
    if final_table is None or len(final_table) == 0:
        return

    # Select rows with an Astro-Colibri match
    if "astrocolibri_name" not in final_table.columns:
        return

    ac_rows = final_table[final_table["astrocolibri_name"].notna()].copy()
    if len(ac_rows) == 0:
        return

    if image is None:
        if interactive:
            st.info("Astro-Colibri cutouts skipped: no image data.")
        return []
    if header is None:
        if interactive:
            st.info("Astro-Colibri cutouts skipped: no celestial WCS header.")
        return []
    header, _ = fix_header(header)
    wcs, wcs_error, _ = safe_wcs_create(header)
    if wcs is None:
        if interactive:
            st.info(
                f"Astro-Colibri cutouts skipped: invalid celestial WCS: {wcs_error}"
            )
        return []

    if interactive:
        st.subheader("Astro-Colibri Match Cutouts")

    return _plot_match_cutouts(
        ac_rows,
        image,
        header,
        wcs,
        output_dir,
        base_filename,
        filter_name,
        dec_center,
        name_col="astrocolibri_name",
        type_col="astrocolibri_type",
        classification_col="astrocolibri_classification",
        file_tag="astrocolibri",
        label="Astro-Colibri",
        interactive=interactive,
    )


def plot_tns_cutouts(
    final_table: pd.DataFrame | None,
    image: np.ndarray | None,
    header: Header | dict[str, Any] | None,
    output_dir: str,
    base_filename: str,
    filter_name: str = "r",
    dec_center: float = 0.0,
    interactive: bool = True,
) -> list[str] | None:
    """Display and save cutout images for all TNS cross-matches.

    Mirrors :func:`plot_astrocolibri_cutouts` for rows carrying a
    ``tns_name``: each stamp pairs the science frame with the reference-survey
    template and is saved as ``<base>_tns_<NN>_<name>.png`` for the archive.
    """
    if final_table is None or len(final_table) == 0:
        return

    if "tns_name" not in final_table.columns:
        return

    tns_rows = final_table[final_table["tns_name"].notna()].copy()
    if len(tns_rows) == 0:
        return

    if image is None:
        if interactive:
            st.info("TNS cutouts skipped: no image data.")
        return []
    if header is None:
        if interactive:
            st.info("TNS cutouts skipped: no celestial WCS header.")
        return []
    header, _ = fix_header(header)
    wcs, wcs_error, _ = safe_wcs_create(header)
    if wcs is None:
        if interactive:
            st.info(f"TNS cutouts skipped: invalid celestial WCS: {wcs_error}")
        return []

    if interactive:
        st.subheader("TNS Match Cutouts")

    return _plot_match_cutouts(
        tns_rows,
        image,
        header,
        wcs,
        output_dir,
        base_filename,
        filter_name,
        dec_center,
        name_col="tns_name",
        type_col="tns_type",
        classification_col=None,
        file_tag="tns",
        label="TNS",
        interactive=interactive,
    )


def _imshow(
    image,
    qq=None,
    mask=None,
    show_colorbar=False,
    show_axis=False,
    stretch="linear",
    r0=None,
    ax=None,
    **kwargs,
):
    """Display a 2-D array with percentile-based intensity normalisation.

    This mirrors :func:`stdpipe.plots.imshow`, but computes the intensity
    limits itself and passes them to ``simple_norm`` as ``vmin``/``vmax``.

    stdpipe forwards them as ``min_cut``/``max_cut``, which astropy deprecated
    in 6.1 and removed in 8.0, so with recent astropy releases its version
    raises ``TypeError: simple_norm() got an unexpected keyword argument
    'min_cut'`` for any non-linear stretch (e.g. the ``asinh`` used for
    cutout images).
    """
    if ax is None:
        ax = plt.gca()

    image = np.asarray(image, dtype=np.double)
    good_idx = np.isfinite(image)
    if mask is not None:
        good_idx &= ~mask

    vmin = kwargs.pop("vmin", None)
    vmax = kwargs.pop("vmax", None)

    if np.any(good_idx):
        if r0 is not None and r0 > 0:
            image = convolve(image, Gaussian2DKernel(r0), mask=mask, boundary="extend")

        if qq is None and vmin is None and vmax is None:
            qq = [0.5, 99.5]

        if qq is not None:
            vmin, vmax = np.percentile(image[good_idx], qq)

        if "interpolation" not in kwargs:
            kwargs["interpolation"] = (
                "nearest"
                if image.shape[0] < 300 and image.shape[1] < 300
                else "bicubic"
            )

        if stretch and stretch != "linear":
            kwargs["norm"] = simple_norm(image, stretch, vmin=vmin, vmax=vmax, power=2)
        else:
            kwargs["vmin"] = vmin
            kwargs["vmax"] = vmax

    img = ax.imshow(image, **kwargs)
    if show_axis:
        ax.set_axis_on()
    else:
        ax.set_axis_off()

    if show_colorbar:
        plots.colorbar(img, ax=ax)
    else:
        clim = img.get_clim()
        if clim[0] == clim[1]:
            img.set_clim(clim[0] - 0.1, clim[1] + 0.1)

    return img


def plot_cutout(
    cutout,
    planes=["image", "template"],
    fig=None,
    axs=None,
    mark_x=None,
    mark_y=None,
    mark_r=5.0,
    mark_r2=None,
    mark_r3=None,
    mark_color="red",
    mark_lw=2,
    mark_ra=None,
    mark_dec=None,
    show_title=True,
    title=None,
    additional_title=None,
    qq=None,
    stretch="linear",
    r0=None,
    **kwargs,
):
    r"""Routine for displaying various image planes from the cutout structure returned by :func:`stdpipe.cutouts.get_cutout`.

    The cutout planes are displayed in a single row, in the order defined by `planes` paremeters. Optionally, circular mark may be overlayed over the planes at the specified pixel position inside the cutout.

    :param cutout: Cutout structure as returned by :func:`stdpipe.cutouts.get_cutout`
    :param planes: List of names of cutout planes to show
    :param fig: Matplotlib figure where to plot, optional
    :param axs: Matplotlib axes same length as planes, optional
    :param mark_x: `x` coordinate of the overlay mark in cutout coordinates, optional
    :param mark_y: `y` coordinate of the overlay mark in cutout coordinates, optional
    :param mark_r: Radius of the overlay mark in cutout coordinates in pixels, optional
    :param mark_color: Color of the overlay mark, optional
    :param mark_lw: Line width of the overlay mark, optional
    :param mark_ra: Sky coordinate of the overlay mark, overrides `mark_x` and `mark_y`, optional
    :param mark_dec: Sky coordinate of the overlay mark, overrides `mark_x` and `mark_y`, optional
    :param r0: Smoothing kernel size (sigma) to be applied to the image and template planes, optional
    :param show_title: Show title over cutout. Defaults to True.
    :param title: The title to show above the cutouts, optional. If not provided, the title will be constructed from various pieces of cutout metadata, plus the contents of `additoonal_title` field, if provided
    :param additional_title: Additional text to append to automatically generated title of the cutout figure.
    :param \**kwargs: All additional parameters will be directly passed to :func:`_imshow` calls on individual images

    """
    curplot = 1
    nplots = len([_ for _ in planes if _ in cutout])

    if fig is None:
        fig = plt.figure(figsize=[nplots * 4, 4 + 1.0], dpi=75, tight_layout=True)

    if axs is not None:
        if not len(axs) == len(planes):
            raise ValueError("Number of axes must be same as number of cutouts")

    for ii, name in enumerate(planes):
        if name in cutout and cutout[name] is not None:
            if axs is not None:
                ax = axs[ii]
            else:
                ax = fig.add_subplot(1, nplots, curplot)
            curplot += 1

            # Set up parameters for _imshow
            params = {
                "stretch": "asinh" if name in ["image", "template"] else "linear",
                "r0": r0 if name in ["image", "template"] else None,
                "cmap": "Blues_r",
                "show_colorbar": False,
                "show_axis": False,
            }

            # Override with user-provided qq or stretch
            if qq is not None:
                params["qq"] = qq
            if stretch is not None and name == "image":
                params["stretch"] = stretch

            # Update with any additional user kwargs
            params.update(kwargs)

            # Percentile-based, stretch-aware display (astropy-compatible)
            _imshow(cutout[name], ax=ax, **params)
            ax.set_title(name.upper())

            # Mark overlays
            if mark_ra is not None and mark_dec is not None and cutout.get("wcs"):
                mark_x, mark_y = cutout["wcs"].all_world2pix(mark_ra, mark_dec, 0)

            if mark_x is not None and mark_y is not None:
                ax.add_artist(
                    Circle(
                        (mark_x, mark_y),
                        mark_r,
                        edgecolor=mark_color,
                        facecolor="none",
                        ls="-",
                        lw=mark_lw,
                    )
                )
                for _ in [mark_r2, mark_r3]:
                    if _ is not None:
                        ax.add_artist(
                            Circle(
                                (mark_x, mark_y),
                                _,
                                edgecolor=mark_color,
                                facecolor="none",
                                ls="--",
                                lw=mark_lw / 2,
                            )
                        )

    if show_title:
        if title is None:
            title = cutout["meta"].get("name", "unnamed")
            if "time" in cutout["meta"]:
                title += " at %s" % cutout["meta"]["time"].to_value("iso")
            if "mag_filter_name" in cutout["meta"]:
                title += " : " + cutout["meta"]["mag_filter_name"]
                if (
                    "mag_color_name" in cutout["meta"]
                    and "mag_color_term" in cutout["meta"]
                    and cutout["meta"]["mag_color_term"] is not None
                ):
                    title += " " + photometry.format_color_term(
                        cutout["meta"]["mag_color_term"],
                        color_name=cutout["meta"]["mag_color_name"],
                    )
            if "mag_limit" in cutout["meta"]:
                title += " : limit %.2f" % cutout["meta"]["mag_limit"]
            if "mag_calib" in cutout["meta"]:
                title += r" : psf_mag = %.2f $\pm$ %.2f" % (
                    cutout["meta"].get("mag_calib", np.nan),
                    cutout["meta"].get(
                        "mag_calib_err", cutout["meta"].get("magerr", np.nan)
                    ),
                )
            if additional_title:
                title += " : " + additional_title
        fig.suptitle(title)

    return fig


# Versioned RAPAS band names as written by acquisition software in the FITS
# FILTER/FLT keyword, mapped to the canonical filter used by the finder.
_RAW_FILTER_ALIASES = {
    "rapasg": "G",
    "rapasgbp": "BP",
    "rapasgrp": "RP",
}

CALIBRATION_BAND_TO_FILTER = {
    "phot_g_mean_mag": "G",
    "phot_bp_mean_mag": "BP",
    "phot_rp_mean_mag": "RP",
    "u_jkc_mag": "U",
    "v_jkc_mag": "V",
    "b_jkc_mag": "B",
    "r_jkc_mag": "R",
    "i_jkc_mag": "I",
    "u_sdss_mag": "u",
    "gmag": "g",
    "rmag": "r",
    "imag": "i",
    "zmag": "z",
}

_KNOWN_FILTER_NAMES = (
    "u",
    "g",
    "r",
    "i",
    "z",
    "U",
    "B",
    "V",
    "R",
    "I",
    "G",
    "BP",
    "RP",
)


def normalize_calibration_filter(filter_mag, default="r"):
    """Return the canonical filter name (u,g,r,i,z,U,B,V,R,I,G,BP,RP).

    The calibration band is stored as a catalogue column name such as
    ``phot_g_mean_mag`` (Gaia G), ``phot_rp_mean_mag`` (Gaia RP) or
    ``rmag`` (PS1 r).  The former substring heuristic mistook Gaia RP for
    ``r`` and Gaia BP for nothing at all, and Gaia G for the PS1 ``g`` band,
    so the magnitudes were compared against the wrong catalogue column.
    """
    if not filter_mag:
        return default
    name = str(filter_mag).strip()
    compact = name.lower().replace(" ", "").replace("_", "").replace("-", "")
    if compact in _RAW_FILTER_ALIASES:
        return _RAW_FILTER_ALIASES[compact]
    if name in CALIBRATION_BAND_TO_FILTER:
        return CALIBRATION_BAND_TO_FILTER[name]
    stripped = name[:-3] if name.endswith("mag") else name
    if stripped in _KNOWN_FILTER_NAMES:
        return stripped
    lowered = name.lower()
    if "phot_bp" in lowered:
        return "BP"
    if "phot_rp" in lowered:
        return "RP"
    if "phot_g" in lowered:
        return "G"
    for filt in _KNOWN_FILTER_NAMES:
        if filt in stripped:
            return filt
    return stripped


def checker_fn(xobj, xcat, catname, filter_mag="r", mag_threshold=2.0):
    """Decide which reference-catalogue matches should *reject* a candidate.

    This is passed to :func:`stdpipe.pipeline.filter_transient_candidates` as
    its ``vizier_checker_fn``.  In stdpipe's contract the returned mask selects
    the catalogue entries that count as genuine matches - i.e. an entry marked
    ``True`` causes the corresponding detection to be **removed** from the
    candidate list, while ``False`` means "this is not really the same object,
    keep the detection as a candidate".

    The rule is therefore: a positional match is treated as the same object
    (``True``) unless the detected source is brighter than its catalogue
    counterpart by more than ``mag_threshold`` magnitudes, in which case the
    flux excess is a possible transient/variable and the detection is kept
    (``False``).  A common zero-point offset between the detection and the
    catalogue is removed first (median of the matched differences), so that
    the comparison reflects a real brightness excess rather than calibration
    differences.

    Parameters
    ----------
    xobj : astropy.table.Table or numpy.ndarray
        Detected objects with a 'mag_calib' column.
    xcat : astropy.table.Table or numpy.ndarray
        Reference catalogue for comparison.
    catname : str
        Name of the catalogue (for informational purposes).
    filter_mag : str, default 'r'
        Filter name (e.g., 'r', 'rmag', 'V', 'Vmag', 'phot_g_mean_mag').
    mag_threshold : float, default 2.0
        Minimum brightness excess (in magnitudes) required for a matched
        detection to remain a candidate.

    Returns
    -------
    numpy.ndarray
        Boolean mask over *xcat*: ``True`` = confirmed catalogue match (the
        detection is rejected), ``False`` = significant brightness excess (the
        detection is kept).  When no magnitude column can be identified, all
        entries are marked ``True`` (no brightening evidence, so nothing is
        rescued by this catalogue); entries with an unusable magnitude
        difference are kept instead.
    """
    # Default: treat every catalogue entry as a confirmed match (i.e. no
    # detection is rescued by this catalogue) unless a magnitude comparison
    # shows a genuine brightness excess below.
    xidx = np.ones_like(xobj, dtype=bool)

    fname = normalize_calibration_filter(filter_mag)

    # Find the corresponding magnitude column in the reference catalog
    cat_col_mag, _ = guess_catalogue_mag_columns(fname, xcat)

    # Log which catalog is being checked and result
    if cat_col_mag is not None:
        st.write(
            f"✓ {catname.upper()}: Found magnitude column '{cat_col_mag}' for filter '{fname}'"
        )
    else:
        st.write(f"✗ {catname.upper()}: No magnitude column found for filter '{fname}'")

    if cat_col_mag is not None:
        mag = xobj["mag_calib"].copy()

        # Apply AB magnitude corrections for Johnson-Cousins filters when using AB catalogs
        if fname in ["U", "B", "V", "R", "I"] and cat_col_mag not in [
            "Umag",
            "Bmag",
            "Vmag",
            "Rmag",
            "Imag",
        ]:
            mag += filter_ab_offset.get(fname, 0)

        # Compute magnitude difference: detected vs. catalog
        # Use np.array() to ensure we have a writable copy (astropy columns are read-only)
        diff = np.array(mag - xcat[cat_col_mag])

        # If sufficient valid measurements, remove systematic zeropoint offset
        # This accounts for photometric calibration differences
        if len(diff[np.isfinite(diff)]) > 10:
            median_diff = np.nanmedian(diff)
            diff -= median_diff

        # diff = detected - catalogue, so a source brighter than the catalogue
        # has diff < 0.  Mark a match as confirmed (True -> the detection is
        # removed) unless the excess is larger than mag_threshold.  Objects
        # whose difference cannot be evaluated (NaN magnitude) are kept as
        # candidates rather than being silently discarded.
        finite = np.isfinite(diff)
        xidx = np.where(finite, diff > -mag_threshold, False)

    return xidx


def guess_catalogue_mag_columns(fname, cat, augmented_only=False):
    """Find magnitude column in catalog, with fallback to closest filter alternative.

    Parameters
    ----------
    fname : str
        Filter name (e.g., 'g', 'r', 'BP', 'RP')
    cat : astropy.table.Table or similar
        Catalog with colnames attribute
    augmented_only : bool
        If True, raise error if exact filter not found in augmented catalogs

    Returns
    -------
    tuple
        (magnitude_column_name, magnitude_error_column_name) or (None, None)
    """
    # Map of filter similarities: if exact filter not found, try alternatives in order
    filter_alternatives = {
        "u": ["u", "U"],
        "g": ["g", "G", "gmag"],
        "r": ["r", "R", "rmag"],
        "i": ["i", "I", "imag"],
        "z": ["z"],
        "U": ["U", "u"],
        "B": ["g", "gmag", "BPmag"],
        "V": ["g", "G", "gmag"],
        "R": ["r", "rmag", "RPmag"],
        "I": ["i", "imag"],
        "BP": ["g", "gmag", "BPmag"],
        "G": ["G", "g", "gmag"],
        "RP": ["r", "rmag", "RPmag"],
    }

    cat_col_mag = None
    cat_col_mag_err = None

    # Most of augmented catalogues
    if f"{fname}mag" in cat.colnames:
        cat_col_mag = f"{fname}mag"
        if f"e_{fname}mag" in cat.colnames:
            cat_col_mag_err = f"e_{fname}mag"

    elif augmented_only:
        raise RuntimeError(f"Unsupported filter {fname} for this catalogue")

    # Gaia DR2/eDR3/DR3 from XMatch (check before PS1 as it's more specific)
    elif (
        "phot_bp_mean_mag" in cat.colnames
        and "phot_rp_mean_mag" in cat.colnames
        and "phot_g_mean_mag" in cat.colnames
    ):
        if fname in ["B", "U", "u"]:
            cat_col_mag = "phot_bp_mean_mag"  # BP is blue photometer
        elif fname in ["I", "i", "z"]:
            cat_col_mag = "phot_rp_mean_mag"  # RP is red photometer
        elif fname in ["g", "G", "V", "r", "R"]:
            cat_col_mag = "phot_g_mean_mag"  # G band (green) matches optical g,r
        elif fname == "BP":
            cat_col_mag = "phot_bp_mean_mag"
        elif fname == "RP":
            cat_col_mag = "phot_rp_mean_mag"
        else:
            cat_col_mag = "phot_g_mean_mag"
        if f"{cat_col_mag}_error" in cat.colnames:
            cat_col_mag_err = f"{cat_col_mag}_error"

    # Gaia DR2/eDR3/DR3 from Vizier
    elif "BPmag" in cat.colnames and "RPmag" in cat.colnames and "Gmag" in cat.colnames:
        if fname in ["U", "B", "u", "g", "BP"]:
            cat_col_mag = "BPmag"
        elif fname in ["I", "i", "z", "RP"]:
            cat_col_mag = "RPmag"
        else:
            # G, V, R, r: closest to the broad Gaia G band (same as XMatch)
            cat_col_mag = "Gmag"
        if f"e_{cat_col_mag}" in cat.colnames:
            cat_col_mag_err = f"e_{cat_col_mag}"

    # SDSS (ugriz system)
    elif "psfMag_u" in cat.colnames or "u" in cat.colnames:
        mag_map = {
            "u": "psfMag_u",
            "g": "psfMag_g",
            "r": "psfMag_r",
            "i": "psfMag_i",
            "z": "psfMag_z",
        }
        if fname in mag_map and mag_map[fname] in cat.colnames:
            cat_col_mag = mag_map[fname]
            err_col = mag_map[fname].replace("psfMag", "psfMagErr")
            if err_col in cat.colnames:
                cat_col_mag_err = err_col
        else:
            # Try alternatives from filter similarity map
            for alt_filter in filter_alternatives.get(fname, []):
                if alt_filter in mag_map and mag_map[alt_filter] in cat.colnames:
                    cat_col_mag = mag_map[alt_filter]
                    err_col = mag_map[alt_filter].replace("psfMag", "psfMagErr")
                    if err_col in cat.colnames:
                        cat_col_mag_err = err_col
                    break

    # APASS (also has mag errors)
    elif f"mag{fname}" in cat.colnames:
        cat_col_mag = f"mag{fname}"
        if f"e_mag{fname}" in cat.colnames:
            cat_col_mag_err = f"e_mag{fname}"
    else:
        # APASS fallback: try alternatives
        for alt_filter in filter_alternatives.get(fname, []):
            if f"mag{alt_filter}" in cat.colnames:
                cat_col_mag = f"mag{alt_filter}"
                if f"e_mag{alt_filter}" in cat.colnames:
                    cat_col_mag_err = f"e_mag{alt_filter}"
                break

    # ATLAS
    if cat_col_mag is None and "m" in cat.colnames:  # ATLAS uses 'm' for magnitude
        if fname in ["r", "i"] or fname in filter_alternatives.get(fname, []):
            cat_col_mag = "m"
            if "dm" in cat.colnames:
                cat_col_mag_err = "dm"

    # Non-augmented PS1 etc (check last as more generic)
    if cat_col_mag is None and "gmag" in cat.colnames and "rmag" in cat.colnames:
        if fname in ["U", "B", "V", "BP"]:
            cat_col_mag = "gmag"
        elif fname in ["R", "G"]:
            cat_col_mag = "rmag"
        elif fname in ["I", "RP"]:
            cat_col_mag = "imag"
        else:
            # Try filter alternatives
            for alt_filter in filter_alternatives.get(fname, []):
                if (
                    alt_filter in ["U", "B", "V", "BP", "G", "g"]
                    and "gmag" in cat.colnames
                ):
                    cat_col_mag = "gmag"
                    break
                elif alt_filter in ["R", "r"] and "rmag" in cat.colnames:
                    cat_col_mag = "rmag"
                    break
                elif alt_filter in ["I", "i"] and "imag" in cat.colnames:
                    cat_col_mag = "imag"
                    break

        if cat_col_mag and f"e_{cat_col_mag}" in cat.colnames:
            cat_col_mag_err = f"e_{cat_col_mag}"

    # SkyMapper
    if cat_col_mag is None and f"{fname}PSF" in cat.colnames:
        cat_col_mag = f"{fname}PSF"
        if f"e_{fname}PSF" in cat.colnames:
            cat_col_mag_err = f"e_{fname}PSF"
    elif cat_col_mag is None:
        # SkyMapper fallback: try alternatives
        for alt_filter in filter_alternatives.get(fname, []):
            if f"{alt_filter}PSF" in cat.colnames:
                cat_col_mag = f"{alt_filter}PSF"
                if f"e_{alt_filter}PSF" in cat.colnames:
                    cat_col_mag_err = f"e_{alt_filter}PSF"
                break

    return cat_col_mag, cat_col_mag_err
