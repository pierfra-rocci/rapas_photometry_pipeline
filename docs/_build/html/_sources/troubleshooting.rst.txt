Troubleshooting
===============

This section addresses common issues and provides solutions for the current
RAPAS Photometry Pipeline workflow.

Installation & Setup Issues
---------------------------

**Error: Python version mismatch (Expected Python 3.12)**

*   **Problem**: The project is tested against Python 3.12, but a different
    Python version is active.
*   **Solution**:

    1.  Check your Python version: ``python --version``
    2.  Install Python 3.12 from python.org or your package manager.
    3.  Create a new virtual environment with Python 3.12:
        ``python3.12 -m venv .venv``
    4.  Activate the environment and reinstall dependencies:
        ``pip install -e .``

**Error: ImportError: No module named '...'**

*   **Problem**: Required Python packages are not installed or are not found in
    the current environment.
*   **Solution**:

    1.  Ensure your virtual environment is activated.
    2.  Verify you are using Python 3.12.
    3.  Run ``pip install -e .`` from the project root.
    4.  If issues persist, try ``pip install --upgrade --force-reinstall -e .``.

**Error: Could not connect to the backend**

*   **Problem**: The selected backend is not running or is inaccessible.
*   **Solution**:

    1.  Open a separate terminal in the project root.
    2.  Activate the virtual environment.
    3.  Start either ``python -m uvicorn api.main:app --reload --host 127.0.0.1 --port 8000``
        or ``python backend.py``.
    4.  Check the terminal output for errors and confirm the expected port is
        available.
    5.  If needed, set ``RPP_API_URL`` or ``RPP_LEGACY_URL`` to match your
        environment.
    6.  If the FastAPI server is running but ``GET /health`` returns HTTP 500
        after a Python or library upgrade, treat that as a backend dependency
        problem rather than a missing legacy server. Reinstall the environment
        from the project root with ``pip install --upgrade --force-reinstall -e .``
        and verify that ``anyio`` was reinstalled cleanly.

**Error: ``FastAPI.__call__() missing 1 required positional argument: 'send'``**

*   **Problem**: The FastAPI app was started with plain Gunicorn WSGI workers,
    for example ``gunicorn api.main:app``, so requests such as ``GET /health``
    fail before they reach FastAPI.
*   **Solution**:

    1.  Start the API with Uvicorn directly: ``python -m uvicorn api.main:app --host 127.0.0.1 --port 8000``.
    2.  Or start it with Gunicorn using the ASGI worker:
        ``gunicorn -k uvicorn.workers.UvicornWorker api.main:app``.
    3.  If you launch Gunicorn from the project root, the repository's
        ``gunicorn.conf.py`` now sets ``uvicorn.workers.UvicornWorker`` by
        default.

**Error: DLL load failed while importing...** (Windows)

*   **Problem**: Missing C++ runtime libraries required by some Python packages.
*   **Solution**: Install the latest Microsoft Visual C++ Redistributable
    packages for Visual Studio from the official Microsoft website.

Login & Registration Issues
---------------------------

**Error: "Username or email is already taken."**

*   **Problem**: The chosen username or email address already exists in the
    database.
*   **Solution**: Choose a different username and/or email address.

**Error: "Invalid username or password."**

*   **Problem**: Incorrect password, or an identifier that does not match any
    account.
*   **Solution**:

    1.  The *Login* field accepts the account username **or** the email address
        used at registration. Try the email if you no longer remember the
        username.
    2.  Verify the password, and use the password recovery option if you forgot
        it.

**Where can I see who logged in?**

*   **Solution**: every successful login writes a timestamped line with the
    pipeline version to the service log, for example
    ``[2026-10-18 18:46:22] RPP v1.9.0 - User 'intern1' logged in successfully (FastAPI backend).``
    The FastAPI backend, the legacy backend and the frontend each emit their
    own line, so a login appears in both the backend and frontend logs.
    Operators whose account IDs are explicitly listed in the Streamlit
    ``RPP_LOG_ADMIN_USER_IDS`` environment variable can open the in-app *Pipeline Logs* page
    (``pages/showlogs.py``) to read the last 200 lines of
    ``fastapi_backend.log`` and ``streamlit_frontend.log``.

**Error: "Email already registered." while the account cannot be reached**

*   **Problem**: The address is already attached to an account, but the login
    identifier does not match it.
*   **Solution**:

    1.  Log in with the email address itself instead of a username.
    2.  Reset the password through *Password Recovery*, then log in with the
        email address and the new password.

**Password Recovery Fails / No Email Received**

*   **Problem**: Email sending is not configured correctly on the backend.
*   **Solution**:

    1.  Ensure the active backend is running.
    2.  Verify that SMTP settings are correctly configured, especially
        ``SMTP_SERVER``, ``SMTP_PORT``, ``SMTP_USER``, and
        ``SMTP_PASS_ENCODED``.
    3.  Check the backend terminal output for email sending errors.
    4.  Check your email spam folder.
    5.  Ensure your email provider allows sending via SMTP.

.. note::

    For privacy, the recovery request always reports success, even when no
    account uses the submitted address. The address must therefore be exactly
    the one attached to an account. Matching ignores capitalisation and
    surrounding spaces, so any spelling of the address that resolves to the
    registered mailbox works.

Image Loading & Processing Issues
---------------------------------

**Error: Could not read FITS file / No image data found**

*   **Problem**: The file is corrupted, not a valid FITS file, or uses an
    unsupported format or compression mode.
*   **Solution**:

    *   Verify the file opens correctly in other FITS viewers.
    *   Ensure the file has a standard extension such as ``.fits`` or
        ``.fits.gz``.
    *   If it is a multi-extension FITS, ensure image data exists in at least
        one nonempty numeric image HDU with at least two axes. Tables and
        one-dimensional arrays are not selected as images.

**A wrong image or header appears, or a previous file seems to persist**

*   **Problem**: The preview shows a header or file that is not the one you
    just uploaded.
*   **Solution**:

    *   Click **Reset** once. The uploader is re-created on every reset, so
        the previous file is dropped immediately; a second press is no longer
        needed.
    *   Each browser session now works in its own ``work_<id>`` folder, so
        files of other users or tabs cannot leak into your analysis. If the
        problem persists, reload the page and report the file name and time.
    *   Leftover temporary files from closed browsers or abandoned analyses
        are removed automatically after 24 hours; archived ZIP results are
        never deleted by this cleanup.

**The FITS file uploads but nothing starts immediately**

*   **Problem**: This is expected behavior in the current interface.
*   **Solution**:

    *   Uploading stages the file only.
    *   Click **Start Analysis** to trigger FITS loading, WCS checks,
        astrometry, and photometry.

**Error: Missing required WCS keywords / WCS creation error**

*   **Problem**: The FITS header lacks the necessary keywords for
    ``astropy.wcs`` to build a coordinate system.
*   **Solution**:

    *   Enable plate solving using Astrometry.net.
    *   Alternatively, use external software to add WCS information to the FITS
        header before uploading.
    *   With a usable pixel scale, a failed solve can still produce an
        instrumental catalog in pixel coordinates. It will not contain
        calibrated magnitudes or sky positions; sky-dependent operations are
        skipped. If the scale is unavailable, supply the pixel scale override.
        A structurally valid WCS should still be checked against reference stars.

**Astrometry Check / WCS Refinement Fails**

*   **Problem**: The SCAMP refinement or blind-solving process could not
    find enough matches, or the initial WCS was too inaccurate.
*   **Solution**:

    *   Ensure the initial WCS is roughly correct.
    *   Ensure the ``scamp`` binary is installed and on ``PATH``, or point
        ``RPP_SCAMP_EXECUTABLE`` at it. The refinement runs SCAMP directly.
    *   Check internet connectivity when catalog access is needed.
    *   Try adjusting the seeing parameter, as it affects detection.
    *   The solver already lowers its detection threshold (3, 2, then 1 sigma)
        to reach about 20 stars (it also tries 2 sigma when 3 sigma gives
        fewer than 100 sources); fewer than 20 stars (or fewer than 5, which
        is fatal) means the field is too sparse, too short an exposure, or
        the image is saturated or out of focus.
    *   If the field is very sparse or very crowded, refinement may struggle.
    *   If **Astrometry Check** was enabled on an image that already had valid
        WCS, the app may fall back to the original WCS when the forced solve
        fails.

Local solver attempts share a wall-clock budget of 180 seconds. To change it,
set ``RPP_LOCAL_ASTROMETRY_TIMEOUT_SECONDS`` to a positive number in the
Streamlit process environment. A timeout stops the local solver processes and
skips further local retries before the online fallback. Source detection,
process cleanup, online requests, and SCAMP refinement are not hard-bounded by
this budget.

When the local Astrometry.net solve fails, RPP can optionally try the online
Astrometry.net service using the detected source list (not the FITS image). Set
``ASTROMETRY_API_KEY`` in the environment of the Streamlit process, or configure
``api_key`` under ``[astrometry_net]`` in Astroquery's
``~/.astropy/config/astroquery.cfg``. Online solving is skipped when no key is
available; the original local-solve failure and WCS fallback behavior remain
unchanged. Submitted source lists are marked private where supported by the
service.

**No Sources Found / Few Sources Found**

*   **Problem**: Detection parameters may be unsuitable for the image.
*   **Solution**:

    *   Lower the detection threshold to detect fainter sources.
    *   Ensure the seeing estimate is reasonable.
    *   Check if the border mask is too large.
    *   Verify the image is not blank or excessively noisy.

**Zero Point Calculation Fails / No Gaia Matches**

*   **Problem**: The app could not match detected sources to the GAIA catalog
    or calculate a reliable zero point.
*   **Solution**:

    *   Verify WCS accuracy.
    *   Check internet connectivity for GAIA queries.
    *   Adjust the filter magnitude limit.
    *   Ensure the selected filter band is appropriate for the image filter.
    *   The field may genuinely lack suitable GAIA stars in the specified
        magnitude range.

**Unrealistic S/N or Magnitude Errors / Gain Reported as Ignored**

*   **Problem**: The info note "... is outside the plausible effective-gain
    range" appears, or bright-source magnitude errors look far too small (and
    the cosmic-ray mask covers a large part of the frame). On several CMOS
    cameras the FITS ``GAIN`` keyword stores an abstract *driver* setting
    rather than an e-/ADU conversion factor: QHY uses a 0-100 scale (a QHY268M
    at ``GAIN=56`` is ≈0.77 e-/ADU) and ZWO ASI uses a 0.1 dB value.
*   **Solution**:

    *   RPP already recognises QHY/ZWO/ASI cameras (see
        ``DRIVER_GAIN_INSTRUMENT_PATTERNS``) and ignores their bare ``GAIN``,
        falling back to ``EGAIN``/``CVF``, the frame's photon-transfer estimate,
        or ``effective_gain = 1``.
    *   For the most accurate errors, set *Detector Gain* in the sidebar (or
        ``RPP_EFFECTIVE_GAIN`` for headless runs) to the true e-/ADU conversion
        factor for the gain setting in use, read from the manufacturer's
        gain-vs-e-/ADU chart.
    *   If the header carries a genuine conversion factor, provide it as
        ``EGAIN``/``CCDGAIN`` (e-/ADU) or ``CVF``
        (RPP uses :math:`\mathrm{gain}=1/\mathrm{CVF}`).

**PSF photometry is skipped, or the log says "Cannot normalize ePSF"**

*   **Problem**: ``EPSFBuilder`` stopped with ``Cannot normalize ePSF: the data
    sum (...) is not finite and positive`` and the run continued with aperture
    photometry only. This comes from the ePSF-to-star fits: photutils weights
    them by ``1 / error²``, so an error map that does not describe the frame
    down-weights the star cores, the fitted fluxes come back negative, and the
    next ePSF is built inverted. The failure is in the error model, not in the
    ePSF itself (the first iteration is usually fine). On the frame this was
    reported for, a normalised float stack (sky ~0.01, no ``BUNIT``/``GAIN``)
    had been given a genuine e-/ADU gain, which made the Poisson term ~1e5
    times the measured sky variance.
*   **Solution**:

    *   Update RPP: ``resolve_poisson_gain`` now detects that the gain cannot
        describe the data's units and re-derives it from the sky level and its
        RMS (:math:`\mathrm{gain}=\mathrm{sky\_level}/\mathrm{RMS}^2`),
        reporting it with the message
        "Using the background-consistent gain ...". The same repaired map also
        restores the aperture S/N and magnitude errors of such frames.
    *   For an exact error model, supply the gain in the *units of the data*:
        a frame in counts (ADU/electrons) with ``EGAIN``/``CCDGAIN``/``CVF`` in
        the header, or the matching *Detector Gain* value.
    *   A frame that is already sky-subtracted gives no sky level to check
        against, so set the gain explicitly or analyse a frame in counts.
    *   If PSF photometry is still skipped, check the PSF star count in the
        log: 10 stars is the hard minimum and 25 the quality target.

Catalog Query Issues (SIMBAD, SkyBoT, etc.)
-------------------------------------------

**Info note: "Query failed: Network error / Timeout"**

*   **Problem**: A temporary network issue occurred or the external catalog
    service is down or slow.
*   **Solution**:

    *   SIMBAD, VizieR and Gaia TAP requests are limited to 30 seconds per
        mirror. If the primary request times out or fails, the configured
        fallback mirror is tried with the same timeout. The log records when a
        fallback is used.
    *   If all attempts fail, the pipeline continues without results from that
        catalog; other processing and available catalog results are retained.
    *   Wait and try processing the image again later.
    *   Check your internet connection.
    *   Review the generated log file to see which catalog step timed out or was
        skipped.
    *   Note that the pipeline may continue with partial results rather than
        failing completely.

**Warning: "No sources found..." for a specific catalog**

*   **Problem**: The catalog genuinely contains no known objects matching the
    criteria within your image field.
*   **Solution**: This is expected for many fields. The message is informational.

**SkyBoT parse error: "not well-formed (invalid token)"**

*   **Problem**: SkyBoT returned a malformed or non-XML payload for the query,
    so parsing failed.
*   **Solution**:

    *   The pipeline now treats this as a non-fatal info note and continues
        without SkyBoT matches.
    *   Re-run later to retry the external service response.
    *   If the preview starts with ``# Flag: -1``, SkyBoT reports a service-side
        error. Keep the accompanying ticket number and report it to IMCCE if the
        error persists.
    *   The pipeline requests VOTable output for Astroquery's parser. A
        ``No sources found from 10 Parsec catalog`` message is a separate
        VizieR query result and is not caused by the SkyBoT response.

**Astro-Colibri: No matches or Error**

*   **Problem**: Invalid or missing API key, network issue, or no recent events
    in the field.
*   **Solution**:

    *   Ensure you have entered the correct Astro-Colibri UID key in the
        sidebar.
    *   Check internet connectivity.
    *   Check the Astro-Colibri service status.
    *   HTTP 429 means the daily quota (100 requests/day) is exhausted; the
        log message states the reason returned by the API.
    *   An info note about the 15, 20 or 30 arcsec tier means the association
        is loose: check it visually in Aladin.

**TNS: No matches, skipped or Error**

*   **Problem**: Network issue, or no public transient in the field. The TNS
    catalogue itself is public and needs no API key, only the ``tns_marker``
    user agent, so a restricted proxy or an unreachable staging URL is the usual
    cause of a failed download.
*   **Solution**:

    *   The catalogue is downloaded from
        ``https://www.wis-tns.org/sites/default/files/tns_public_objects/``
        (the older ``/system/files/`` path is tried next) with a plain ``GET``
        carrying only the ``tns_marker`` header; ``RPP_TNS_MARKER_NAME`` sets
        the name sent in the guest marker.
    *   One copy is cached for every user: the first run of the day downloads
        it, the others read it, and a copy older than 24 hours is downloaded
        again and overwritten. ``RPP_TNS_CACHE_DIR`` moves the cache (use the
        shared cache drive) and removing ``tns_public_objects.csv`` forces a
        refresh. If the refresh fails the previous copy is still used and an
        info note gives its age.
    *   ``RPP_TNS_CATALOG_PATH`` uses a CSV or ZIP catalogue already on disk and
        skips the download entirely.
    *   ``RPP_TNS_MIRROR_URL`` queries a shared ``tns-mirror`` API instead of
        reading the catalogue, once per detected source. A ``WARNING`` naming
        the mirror means the queries failed and the daily catalogue was used:
        check that the URL is the API root (``/v1/nearest`` is appended) and
        that the service is reachable. Fields with more than 500 sources use
        the catalogue directly.
    *   When the catalogue download fails and ``TNS_API_KEY`` plus
        ``TNS_BOT_ID``/``TNS_BOT_NAME`` (bot) or ``TNS_USER_ID``/
        ``TNS_USER_NAME`` (user) are set, the TNS Search API is queried instead
        (``INFO: TNS: querying the Search API instead.``). A ``Search API
        failed`` message gives the reason (HTTP status, network error or rate
        limit); a field holding more than 100 objects is truncated with an
        info note. ``RPP_TNS_SANDBOX=1`` targets ``sandbox.wis-tns.org``, whose
        keys differ from production.
    *   An HTTP 403/401 on the staging URL means the request was refused (check
        the proxy and the marker); on the Search API it means the key or the
        ``tns_marker`` is invalid. HTTP 429 is the TNS rate limit.
    *   An info note about the 20 or 30 arcsec tier means the association is
        loose:
        transient positions are not always astrometrically accurate, so check
        it visually in Aladin.
    *   The step is best-effort: without the catalogue the ``tns_*`` columns
        stay empty in the export (they are always present, so a missing
        catalogue no longer changes the catalog's columns) and the rest of the
        run is unaffected.

**Cross-match fails entirely**

*   **Problem**: An unexpected error stops the cross-match step (for example a
    service response the parser cannot handle).
*   **Solution**:

    *   The app shows ``Cross-match failed``, and the catalogue is still written
        without the cross-match columns. Download it from the results.
    *   The transient finder runs independently; its failure does not prevent
        the catalogue export.
    *   If the calibration cross-match or zero point fails, the ZIP contains
        ``*_instrumental_catalog.csv`` and ``.vot`` instead. These measurements
        are not calibrated; valid WCS coordinates are retained when available.
        Transient finding is skipped without calibrated magnitudes.

Database and Migration Issues
-----------------------------

**Need to add 1.6.0 tracking tables to an existing database**

*   **Problem**: Older databases may not contain the WCS FITS and ZIP archive
    tracking tables.
*   **Solution**:

    *   Run ``python scripts/migrate_add_wcs_zip_tables.py``.
    *   Keep the generated backup before applying changes to production data.

**Need to convert a legacy Streamlit SQLite database to the API schema**

*   **Problem**: A legacy database layout may not match the SQLAlchemy-backed
    FastAPI schema.
*   **Solution**:

    *   Run ``python scripts/migrate_legacy_db.py`` with the appropriate
        arguments.
    *   Prefer a dry run and backup before migrating live data.

**Pixel scale could not be determined**

*   **Problem**: The run stops with "Pixel scale could not be determined from
    the FITS header".
*   **Solution**: The header has no usable ``PIXSCALE``/``SECPIX``, CD matrix, or
    pixel size + focal length, and the WCS itself could not provide a scale
    either (the pipeline reads the celestial WCS, including a ``PC`` matrix
    combined with ``CDELT``). Enter the value in the sidebar (**Parameters >
    Pixel scale override**, arcsec/pixel) and start the analysis again.

**Login password not taken into account in Firefox**

*   **Problem**: After typing the password, the value is not taken into account.
*   **Solution**: Press Enter in the password field before clicking **Login**.

Transient and Astro-Colibri Template Cutouts
--------------------------------------------

**The reference template panel is missing from a cutout**

*   **Problem**: the science cutout is shown without the HiPS template and a
    one-line note says why.
*   **Solution**: the template follows a chain: PanSTARRS (north) or SkyMapper
    (south) through CDS hips2fits, then the same survey's own cutout service
    (the PS1 Image Cutout Service in the north, the SkyMapper Image Cutout
    Service in the south).

    *   ``No cutouts: no reference-survey coverage at this position.``: the
        field is outside the survey footprint (low Galactic latitude, for
        example) in both services. The cutout keeps its science frame and the
        candidates are unaffected.
    *   ``No cutouts: connection problem with the survey image services.``:
        neither CDS hips2fits nor the survey cutout service could be
        contacted. Every request has an explicit timeout and the whole chain
        stops after 30 seconds; the exported files are unaffected.

Aladin Lite Viewer Issues
-------------------------

**The Aladin viewer stays empty although the image layer is listed**

*   **Problem**: The widget appears (layer and zoom controls) but the sky image
    is never drawn, and the application log reports nothing.
*   **Solution**: The widget now prints the reason on a red line just above the
    viewer. Read that line first:

    *   ``This browser provides no WebGL2 context ...``: Aladin Lite v3 paints
        the sky with WebGL2. Enable hardware acceleration; on Firefox set
        ``webgl.force-enabled`` to ``true`` in ``about:config`` and restart the
        browser; or use Chrome/Edge. A blocklisted or outdated GPU driver has
        the same effect.
    *   If the CDS ``aladin.js`` download or initialization fails or times
        out, the widget imports the ES module from jsDelivr using
        ``https://cdn.jsdelivr.net/npm/aladin-lite@3.8.2/dist/aladin.js``.
        If both sources fail, the red line reports the failure; check the
        proxy, firewall, HTTPS-Only mode, or connection.
        The fallback covers the JavaScript library only; sky imagery still
        needs a reachable HiPS server, but the CDS-listed mirrors of the survey
        are tried before the viewer switches surveys.
    *   Expand ``Source coordinates (available without Aladin)`` above the
        viewer to inspect positions without the library or sky imagery. The
        science-image preview also remains available.
    *   No red line and still a black view: open the browser console (F12) and
        look for failed requests to ``alasky.cds.unistra.fr``, which serves the
        HiPS tiles. The analysis itself and the exported files are unaffected.
    *   The console also logs ``[RPP Aladin] version ...`` with the Aladin Lite
        release actually loaded. The widget tries the CDS latest script first
        (``.../api/v3/latest/aladin.js``), then the pinned jsDelivr v3.8.2
        module if the CDS download or initialization fails or times out.

**Aladin falls back to a mirror or a second survey, or shows none at all**

*   **Problem**: The requested HiPS (``CDS/P/DSS2/color`` by default) cannot be
    fetched or is too slow, so the view stays empty.
*   **Solution**: The widget probes the HiPS ``properties`` document with a
    12 second timeout. When the CDS server cannot be read, the CDS-listed
    mirror servers are probed for the same survey (DSS, 2MASS, SDSS9,
    PanSTARRS and AllWISE); the first reachable mirror replaces the base layer.
    Only if every mirror fails does it switch to ``CDS/P/DSS2/red``:

    *   Using a mirror is silent, since the requested survey is still shown;
        the switch appears only in the browser console. The switch to the
        second survey is reported above the viewer as ``Survey <survey> could
        not be loaded; trying <fallback> instead.``, again with a console
        entry.
    *   When the mirrors and the fallback are unreachable too, the message says
        so instead of leaving a blank canvas.
    *   Change the second survey with the ``fallback_survey`` argument of
        ``display_catalog_in_aladin``. An empty string disables the fallback.
        The known survey identifiers and full HiPS URLs can be checked; other
        identifiers are not guessed as paths, and an uncheckable survey is
        reported. A survey passed as a full URL is probed and gets the known
        mirrors when its URL matches a CDS root. A third-party HiPS URL must
        allow cross-origin browser requests.
