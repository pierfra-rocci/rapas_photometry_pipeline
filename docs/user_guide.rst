User Guide
==========

This guide describes the current end-user workflow for RAPAS Photometry
Pipeline. The application uses a staged interface: uploading a FITS file only
prepares it for analysis, and the scientific processing starts only after you
click **Start Analysis**.

Getting Started
---------------

Before opening the Streamlit app, start at least one backend:

- FastAPI backend (recommended): ``python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000``
- Legacy backend (compatibility mode): ``python backend.py``

Then launch the frontend:

- ``streamlit run frontend.py``
- or ``streamlit run pages/app.py``

The login page probes the available backends automatically. If the FastAPI
backend is reachable it is preferred; otherwise the frontend falls back to the
legacy backend.

Application Layout
------------------

The interface is divided into two main areas:

- Sidebar for account actions, analysis parameters, transient options, API key input, settings save, and archived-result browsing
- Main panel for FITS upload, image preview, processing progress, tables, plots, logs, and downloads

Step 1: Sign In
---------------

1. Open the login page.
2. Register a new account, or log in with an existing one using either the
   username or the email address given at registration.
3. Use password recovery if needed. Recovery codes are emailed when SMTP is
   configured, and the submitted address is matched regardless of its
   capitalisation.
4. Each successful sign-in is written to the service logs with a local
   timestamp and the pipeline version, for example
   ``[2026-10-18 18:46:22] RPP v1.9.0 - User 'intern1' logged in successfully (FastAPI backend).``
   The legacy backend and the frontend emit the same line tagged with their own
   origin (``legacy backend``, ``frontend, FastAPI backend`` or
   ``frontend, legacy backend``).

Step 2: Upload a FITS File
--------------------------

1. Select a science FITS file in the main upload area.
2. After upload, the file is staged and marked as ready.
3. At this stage the app does not yet run FITS loading, astrometry checks, or photometry.

Step 3: Configure Parameters
----------------------------

Use the sidebar to review or change:

- Estimated seeing, detection threshold, FWHM radius factor, and border mask size
- **Pixel scale override** (arcsec/pixel), only needed when the FITS header and WCS give no pixel scale; ``0`` means automatic
- Calibration filter band: ``RAPAS_G``, ``RAPAS_GBP`` or ``RAPAS_GRP`` for the versioned RAPAS (Gaia) filters, or a synthetic band labelled with its system, ``U``/``B``/``V``/``R``/``I (Johnson-Cousins)`` or ``u``/``g``/``r``/``i``/``z (SDSS)`` (the maximum calibration magnitude is fixed at 21, the GAIA catalogue limit). ``R (Johnson-Cousins)`` and ``r (SDSS)`` are different bands, not two spellings of one. Loading an image preselects the band named by its ``FILTER``/``FLT`` header (``RAPAS A``/``RAPAS C`` wheel positions, Johnson-Cousins and SDSS names, compact spellings such as ``rsdss``); a different value chosen in the sidebar wins. The ``FILTER``/``FLT`` header value is matched against these names. The analysis summary lists the calibration band directly above the zero point, since the same image has a different zero point in ``R (Johnson-Cousins)`` and in ``r (SDSS)``.
- **Astrometry check** to force solving or refining the WCS workflow
- **Transient Candidates** options to enable the transient finder and choose a reference filter
- Optional Astro-Colibri UID key

The application uses FITS-header coordinates, observation time, and site
latitude/longitude to calculate airmass when the header does not already
contain a valid airmass value. If required metadata are missing, it warns the
user, logs the missing fields, continues processing, and reports airmass as
``N/A``. The existing numeric zero fallback remains in use for calibration
calculations.

Step 4: Start Analysis
----------------------

1. Click **Start Analysis**.
2. The pipeline then performs the full scientific workflow.

Depending on the file and selected options, this can include:

- FITS loading and header validation
- WCS validation and optional local plate solving
- Source detection and FWHM estimation
- Aperture photometry and PSF photometry
- Catalog-based zero-point calibration and, when colors are available, a simple color-term correction
- Catalog enhancement through external services
- Optional transient-candidate search
- Packaging of outputs into downloadable files

.. _psf-photometry:

PSF Photometry
--------------

PSF photometry builds an empirical PSF (ePSF) from suitable field stars and
reports PSF-derived fluxes and magnitudes alongside the aperture measurements.
Candidate stars are filtered for shape, isolation and a flat local background;
the PSF is fitted in a compact region around each source while the ePSF itself
is extracted from a larger cutout so its wings are preserved, and the aperture
correction is derived from the exact model used for the fits.

If the run cannot use PSF photometry, it continues with calibrated aperture
photometry and displays the shared fallback message as an info note::

    PSF photometry is not available; using calibrated aperture photometry instead.

The transient finder shows the same short message above the Aladin viewer; the
aperture it relies on (the calibrated 1.1 x FWHM aperture magnitude) is named in
the transient table::

    PSF photometry is not available; using calibrated aperture photometry instead.

This single wording makes it clear that aperture measurements replace PSF
photometry in both workflows, while the transient message identifies the
specific 1.1 x FWHM aperture used for its candidates.

To help verify that the two methods agree, each run reports the median
``psf_mag - aperture_mag`` offset per aperture and shows an info note when it
exceeds 0.15 mag. Because the aperture fluxes are corrected to the same
total-flux scale as the PSF, the offset should be near zero; a large value
points to an ePSF shape/normalisation or local-background problem.

The per-source difference is also written to the catalog for every aperture as
``psf_minus_aperture_mag_X_X`` (with filter-prefixed aliases). It is NaN for
sources measured by only one of the two methods.

The results view plots this offset as well: per aperture it shows the offset
against the calibrated PSF magnitude (with the median and zero lines) next to
the offset histogram, and saves the figure as ``<base>_psf_aperture_offset.png``
in your results folder.

Astrometry Behavior
-------------------

- If a valid WCS is already present, the application can continue with that solution.
- If WCS is missing or the user enables **Astrometry check**, the app attempts local plate solving.
- The solver aims for at least 20 detected stars. If fewer are found, the detection threshold is lowered from 3 to 2 and then 1 sigma, and the solve is retried at the deeper threshold if it fails.
- If forced solving fails but an existing WCS is still valid, the pipeline falls back to the existing WCS rather than stopping the whole run.

Catalog Enhancement
-------------------

After photometry, the catalog can be enriched with matches from services such
as:

- GAIA DR3
- SIMBAD
- SkyBoT
- AAVSO VSX
- Milliquas
- Astro-Colibri, when an API key is provided
- TNS (Transient Name Server), from its public catalogue (no API key needed)

SIMBAD, Gaia TAP, and VizieR requests (including AAVSO VSX and the VizieR
ASU-TSV fallback) share a 30-second timeout for each primary or fallback
request. If a mirror times out or otherwise fails, the query tries its
configured fallback with the same limit. This is a per-request limit, not a
30-second budget for the complete mirror chain; if all mirrors fail, catalog
enrichment continues without that service's results.

Astro-Colibri and TNS are the two transient services. Both use a progressive
match radius - 5, 10, 15, 20 and 30 arcsec - that pairs a transient with its
closest detected source, keep the closest object when several claim the same
source, and warn when an association is found only in the loose tiers
(15 arcsec and beyond for Astro-Colibri, 20 arcsec and beyond for TNS).
Astro-Colibri matches are exported as ``astrocolibri_*`` columns and TNS
matches as ``tns_name``, ``tns_type``, ``tns_ra`` and ``tns_dec``. Every
annotation column is created before the services are queried, so it is present
in the export even when that service is unreachable or returns nothing; the
columns stay empty instead of disappearing, and repeated runs of the same image
export the same set of columns.
The TNS query uses the public catalogue staged daily by the TNS
(``tns_public_objects.csv.zip``), downloaded with a plain ``GET`` and no API
key. One copy is shared by every user: the first run of the day downloads it,
the others read it, and a copy older than 24 hours is downloaded again and
overwritten.
The TNS status panel under each result shows the catalogue state as a caption,
built from the cached file and from the background download started when the app
opens:

- ``TNS catalogue: downloaded 3.5 h ago, refresh in 20.5 h.`` - the age of the
  cached copy and when it will be replaced (``min`` under an hour, otherwise
  ``h``; ``just now`` right after a download).
- ``TNS catalogue: download in progress in the background.`` - nothing is cached
  yet and the first download is running; the next analysis waits for it instead
  of starting a second one.
- ``TNS catalogue: downloaded 3.0 h ago, refreshing in the background.`` - a
  refresh is running while the current copy still serves the analyses.
- ``TNS catalogue: downloaded X h ago, refresh on the next load.`` - the copy is
  past 24 hours and will be replaced by the next catalogue load.
- ``TNS catalogue: not downloaded yet.`` - no copy is cached and no download is
  running, so the next analysis downloads it.

A shared mirror of the catalogue can be queried instead of downloading it by
setting ``RPP_TNS_MIRROR_URL`` to a ``tns-mirror`` HTTP API: it answers once per
detected source through ``GET /v1/nearest``, is authoritative when it answers,
and falls back to the daily catalogue on any failure.
If the catalogue cannot be downloaded, the TNS Search API is queried when
``TNS_API_KEY`` plus ``TNS_BOT_ID``/``TNS_BOT_NAME`` (bot) or
``TNS_USER_ID``/``TNS_USER_NAME`` (user) are configured (a cone search over the
field, then one ``get/object`` call per object found, up to 100);
``RPP_TNS_SANDBOX=1`` selects the TNS sandbox.
The CSV and VOTable outputs carry the same ``tns_name`` and ``tns_type``
columns whichever source was used.

**Which annotation columns are exported.** The curated export keeps these
annotation columns, always present and in this order: ``astrocolibri_name``,
``astrocolibri_type``, ``astrocolibri_classification``, ``astrocolibri_ra``,
``astrocolibri_dec``, ``tns_name``, ``tns_type``, ``tns_ra``, ``tns_dec``,
``simbad_main_id``, ``simbad_otype``, ``simbad_B``, ``simbad_V``,
``skybot_NAME``, ``skybot_OBJECT_TYPE``, ``skybot_MAGV``, ``aavso_Name``,
``aavso_Type``, ``aavso_Period`` and ``catalog_matches``, followed by the pixel
positions ``x_center`` and ``y_center``. The other annotation columns stay in
the session, where they feed the Aladin popups, the TNS status panel and the
transient finder: ``tns_separation_arcsec``, ``simbad_ids``, ``qso_name``,
``qso_redshift``, ``qso_Rmag``, ``pc10_name``, ``pc10_type``, ``pc10_Gmag``,
``pc10_GBPmag`` and ``pc10_GRPmag``. They are not written to the CSV/VOTable.

These services are best-effort integrations. Timeouts, empty responses, or
temporary network failures are reported in the logs and info notes, and the
pipeline continues whenever partial results are still usable.

Transient Candidates
--------------------

If enabled, the transient workflow runs after the main photometry and catalog
steps. It compares the detected sources against reference-survey data and then
applies additional filtering, including Solar System object rejection through
SkyBoT.

Survey selection is based on the field declination in the current code path:

- Northern fields use PanSTARRS references
- Southern fields use SkyMapper references

Candidate finding detects sources with SExtractor and matches them to the pipeline
photometry catalog within a seeing-based radius (the FWHM, clamped to
1-4 arcsec), then rejects detections that coincide with reference-survey or
Vizier sources. Matched detections use the calibrated PSF magnitudes; when PSF
photometry is unavailable (missing columns or non-finite values), the finder
falls back to the calibrated 1.1 x FWHM aperture magnitude instead of aborting
and shows the shared PSF fallback message described in :ref:`psf-photometry`,
followed
by ``Transient candidates use the calibrated 1.1 x FWHM aperture magnitude.``
The catalog matching radius is half the seeing FWHM, and a source that
coincides with a catalog entry is kept only when it is a genuine
brightness excess - more than ``mag_threshold`` (default 2.0 magnitudes)
brighter than that entry. Unreliable detections (edge-truncated, deblended,
or with a bad aperture) are discarded.

The transient workflow applies no minimum S/N cutoff. Low-S/N detections remain
eligible if they pass the other catalog, known-source, and Solar System-object
filters.

Results and Downloads
---------------------

The main panel can show:

- Image previews and diagnostic plots
- Source and calibration tables
- Processing logs
- Interactive Aladin views, with an automatic jsDelivr fallback if the CDS
  viewer script cannot be downloaded
- Download buttons for result archives

**Statistics section**: the target field center RA and DEC are shown in both
decimal degrees and sexagesimal format (HH:MM:SS / ±DD:MM:SS). The same dual
format is written into the processing log file.

**Magnitude Error vs Magnitude plot**: the Y-axis uses a logarithmic scale so
that photometric precision is readable across the full magnitude range of the
catalog.

Result ZIP archives typically contain the generated catalogs, logs, plots, and
other analysis products created during the run.

When the matched calibration stars include a usable catalog color, the exported
catalog may also contain additional color-corrected magnitude columns such as
``psf_mag_colorcorr`` or ``aperture_mag_1_3_colorcorr``. These are written in
parallel with the standard zero-point-calibrated magnitudes, not in place of
them. The catalog may also include trace columns such as ``source_color``,
``color_term_label``, ``color_term_value``, and ``color_term_offset``.

Saved Settings and Archives
---------------------------

- Use **Save Settings** to persist analysis parameters and the optional Astro-Colibri key to your account; the FastAPI and legacy backends restore them automatically the next time you log in.
- Use the archived-results area to review previously stored FITS uploads and ZIP outputs tied to your account.
- In the archived-results sidebar browser, ZIP content is loaded only when you click to download a specific archive, reducing rerun overhead while keeping the full archive list visible.

Practical Tips
--------------

- Check the logs first when a catalog or network-backed enrichment step is missing.
- Install Astrometry.net locally if you want reliable blind solving for files without WCS.
- Treat remote-service enrichments and transient screening as optional enhancements, not guaranteed steps.
- If a field is crowded or sparse, adjust the seeing and detection threshold before rerunning the pipeline.