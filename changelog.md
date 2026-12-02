# Changelog

## Version 2.0.0

**Released: November 29, 2026**

### Batch analysis queue

- New **Batch Analysis** page (`pages/batch.py`): upload several FITS images,
  review them, apply one parameter set and queue them, then close the tab.
  `scripts/run_worker.py` processes the queue in a separate process, and a
  single email can report the outcome.
- `POST /api/batches` validates parameters, FITS ids, duplicate base filenames
  and the per-user queue ceiling before writing anything; each image becomes an
  `analysis_jobs` row with progress and an event trail (`GET /api/jobs/{id}`).
- Cancel a queued batch or image (`CANCELLED` terminal state, `409` while an
  image is running) and retry a failed or cancelled image without re-uploading
  the night.
- `GET /api/queue/stats` reports queue depth, the oldest queued age, the last
  worker heartbeat and batches awaiting their summary; the page renders it as a
  four-metric health row and warns when work is stuck.
- A submission that leaves `filter_band` out calibrates each image in the band
  named by its own `FILTER` header (`RAPAS A` selects Gaia G, `RAPAS C` selects
  Gaia RP), so a mixed g/RP night runs as one batch; an explicit band still
  applies to every image.
- The worker writes completion/results archives through the same
  `run_analysis()` path as the interactive page, and `deploy/` documents systemd
  and NSSM services for one worker per database.

### Catalog cross-matching

- The annotation columns (`catalog_matches`, `tns_*`, `simbad_*`, `skybot_*`,
  `aavso_*`, `qso_*`, `pc10_*`, `astrocolibri_*`) are now created before the
  services are queried, so a SkyBoT request that fails, an unavailable TNS
  catalogue or a VizieR mirror returning nothing leaves them empty instead of
  dropping them. Repeated runs of the same image export the same columns.

### FITS header handling

- The pixel scale is now read from the celestial WCS when the header carries no
  `PIXSCALE`/`SECPIX`, no `CD` matrix and no pixel size + focal length. Solver
  headers such as STDPIPE's, which store the scale in a `PC` matrix with
  `CDELT1 = CDELT2 = 1.0`, no longer stop the run with "Pixel scale could not be
  determined".
- `RAPAS A` and `RAPAS C`, the filter-wheel positions written by the RAPAS
  acquisition software, are recognised as the g and RP bands. The filter note
  logged at the start of a run uses the same table.
- Compact SDSS r spellings (`rsdss`, `sdssr`, `ps1r`) map to `rmag` instead of
  falling back to Gaia G, so the batch and interactive pages preselect the same
  band for them.

### User interface

- The interactive page preselects the calibration band named by the loaded
  image's `FILTER`/`FLT` header (RAPAS A → Gaia G, RAPAS C → Gaia RP); a band
  chosen in the sidebar afterwards is kept.
- The batch page's reference-band menu adds SDSS `r` and preselects the band
  from the uploaded files' headers. Uploads naming different filters keep the
  current selection and show a warning.
- Both pages now resolve a `FILTER` header through one table, so a bare `R`
  selects Johnson-Cousins R (`r_jkc_mag`) everywhere instead of SDSS r on the
  batch page; the batch menu gained a Cousins R entry for it, and a batch
  submitted without `filter_band` follows the header for Cousins R and SDSS r
  frames too.
- Calibration menu labels name the photometric system (`R (Johnson-Cousins)`
  versus `r (SDSS)`) so the two red bands cannot be confused. The catalogue
  column prefixes are pinned explicitly, so the new labels left existing
  column names unchanged.
- The batch page's reference-band menu now lists every band the interactive
  page offers (RAPAS, Johnson-Cousins UBVRI, SDSS ugriz) instead of Gaia G/BP/RP
  plus SDSS r, so a V, B or SDSS i frame preselects its own band.
- The analysis summary shows the calibration band as its first row, above the
  zero point, because the same image has a different zero point in
  Johnson-Cousins R and in SDSS r.

### Password recovery

- The FastAPI and legacy Flask backends now store recovery-code expiries as
  naive UTC through one shared helper. The legacy reader accepts fractional
  seconds, ISO `T` separators and explicit UTC offsets, and expired-code
  cleanup compares against the same UTC clock. A code issued by the FastAPI
  backend no longer makes `/recover_confirm` return 500, and a code's lifetime
  no longer shifts by the machine's UTC offset between the two backends.

### Release metadata and documentation

- Updated the project version to 2.0.0 and rebuilt the published documentation,
  including the new batch analysis pages.

## Version 1.9.6

**Released: November 24, 2026**

### Release metadata and documentation

- Updated the project version to 1.9.6 and rebuilt the published documentation.

## Version 1.9.5

**Released: November 22, 2026**

### Catalog query timeouts and fallback

- SIMBAD, VizieR and Gaia TAP requests are limited to 30 seconds per mirror.
- When a primary request times out or fails, the configured fallback mirror is
  tried with the same timeout. If all attempts fail, catalog enrichment
  continues without that service's results, preserving the rest of the
  processing pipeline.

### Survey cutout-service fallback for template cutouts

- When CDS hips2fits cannot deliver the reference-survey template for a
  transient-candidate or Astro-Colibri cutout, the same survey is requested
  from its own cutout service: the PS1 Image Cutout Service for northern
  fields and the SkyMapper Image Cutout Service for southern ones. The stamp
  is resampled onto the science cutout so both panels stay aligned.
- The SDSS and DSS2 HiPS fallbacks were removed: the reference survey is the
  only template source, served by hips2fits or by its cutout service.

### Catalog-specific zero-point calibration plots

- Both calibration plots identify the selected catalog in their titles and
  legends: **Gaia DR3**, **GAIA Synthetic**, **PanSTARRS**, or **SkyMapper**.
  The selected filter remains identified on the plot axes.
