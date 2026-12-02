Backend API
===========

RPP exposes a FastAPI backend in ``api/main.py``. The Streamlit frontend uses
this backend for account management, configuration persistence, and FITS file
storage. A legacy backend still exists for compatibility, but the FastAPI
service is the primary documented interface.

Authentication Model
--------------------

- Registration and login are initiated through JSON requests.
- Authenticated routes use the current backend security layer from ``api/security.py``.
- The Streamlit frontend handles credential storage and request formatting through ``pages/api_client.py``.
- Successful login returns the canonical username and numeric account ID.
  The legacy login returns the ID in ``X-RPP-User-Id`` and the UTF-8 username
  in ``X-RPP-Username-Encoded``. The frontend requires these identities for
  isolated storage; older backends must be updated before use.

Core Endpoints
--------------

Health and Authentication
^^^^^^^^^^^^^^^^^^^^^^^^^

- ``GET /health``
- ``POST /api/register``
- ``POST /api/login``
- ``POST /api/recovery/request``
- ``POST /api/recovery/confirm``

Configuration
^^^^^^^^^^^^^

- ``GET /api/config``
- ``POST /api/config``

FITS Storage
^^^^^^^^^^^^

- ``POST /api/upload/fits``
- ``GET /api/fits``

Batch Queue and Archives
^^^^^^^^^^^^^^^^^^^^^^^^

- ``POST /api/batches`` submits one job per FITS id with a shared parameter set
  (``201``; ``404`` unknown id, ``400`` colliding base filename, ``422``
  invalid parameters, ``429`` over the per-user queue ceiling)
- ``GET /api/batches`` lists the account's batches with counts and progress
- ``GET /api/batches/{batch_id}`` returns the batch with its per-image jobs
- ``POST /api/batches/{batch_id}/cancel`` cancels every image of the batch that
  has not started (``409`` when none is queued; a ``RUNNING`` image is kept)
- ``GET /api/jobs/{job_id}`` returns one job and its event trail
- ``POST /api/jobs/{job_id}/cancel`` cancels one queued image (``409`` when it is
  no longer queued)
- ``POST /api/jobs/{job_id}/retry`` queues a failed or cancelled image again
  with its stored parameters (``409`` for any other state, ``429`` over the
  per-user queue ceiling); the batch is reopened so its summary is sent once
  the retried image ends
- ``GET /api/archives`` lists the account's result archives
- ``GET /api/archives/{archive_id}/download`` streams a finished ZIP
- ``GET /api/queue/stats`` reports deployment-wide queue depth: job counts per
  status (including ``cancelled``), the oldest queued age, the last worker
  heartbeat age and how many finished batches still await their closing
  notification. Authenticated, but deliberately free of account, filename and
  label detail.

See :doc:`batch_analysis` for the workflow and the worker that drains the
queue.

Behavior Notes
--------------

- FITS uploads are written to user-scoped storage paths under ``rpp_data/fits/``.
- Configuration blobs are stored per user in the database.
- Duplicate FITS uploads are rejected when the backend detects the same stored hash.
- The backend returns schema-driven JSON responses defined in ``api/schemas.py``.
- Every successful ``POST /api/login`` (FastAPI) or ``POST /login`` (legacy)
  writes a timestamped line with the pipeline version to the service log, for
  example
  ``[2026-10-18 18:46:22] RPP v1.9.0 - User 'intern1' logged in successfully (FastAPI backend).``

Configuration Persistence
-------------------------

The **Save Settings** button in ``pages/app.py`` serializes the whole
``analysis_parameters`` dictionary (every sidebar control, including
*Max Magnitude Error* ``mag_err_max`` and *Detector Gain* ``effective_gain``)
together with ``colibri_api_key`` into a single JSON blob::

    {
      "analysis_parameters": { ... },
      "colibri_api_key": "..."
    }

The frontend picks a persistence path from ``st.session_state.backend_mode``.
On the next login, ``pages/login.py`` fetches the blob and restores the
``analysis_parameters`` and ``colibri_api_key`` entries. Both backends remove
the deprecated ``observatory_data`` key from configuration reads and writes;
existing database rows and the database schema are left unchanged.
``initialize_session_state`` in ``src/tools_app.py`` fills in any missing
analysis-parameter defaults. Because the entire parameters dictionary is
stored verbatim, every sidebar control round-trips without the backend needing
to know its individual fields.

FastAPI backend (recommended)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

- Selected when ``backend_mode == "api"``.
- ``POST /api/config`` with body ``{"config": { ... }}`` writes the blob to the
  ``users.config_json`` column of the SQLAlchemy-managed database.
- ``GET /api/config`` returns ``{"config": { ... }}``, or ``{"config": null}``
  when the user has no stored configuration yet.
- Authenticated with HTTP Basic; the client helpers are ``save_config`` /
  ``get_config`` in ``pages/api_client.py``.
- Implementation: ``api/main.py`` (``save_config`` / ``get_config``),
  model in ``api/models.py``, schemas in ``api/schemas.py``.

Legacy Flask backend
^^^^^^^^^^^^^^^^^^^^

- Selected when ``backend_mode == "legacy"``.
- ``POST /save_config`` accepts ``{"username": ..., "config_json": "<json string>"}``
  and stores the string in the ``users.config_json`` column.
- ``GET /get_config`` returns the stored JSON string, or ``{}`` when none is set.
- Authenticated with HTTP Basic. The server derives the username from the
  credentials via ``authenticate_request()``; the ``username`` body field is
  ignored.
- Storage: SQLite file ``users.db`` (``users_dev.db`` when
  ``APP_ENV=development``), created and migrated by ``backend.py``.
- Note: importing ``backend.py`` runs ``init_db()`` at module scope, and the
  module depends on ``flask`` / ``flask-cors``; these are not part of the
  FastAPI install, so the legacy backend should be treated as optional.

Both backends store the blob as text in a ``config_json`` column, so no schema
change is required when new sidebar parameters are added to
``analysis_parameters``. Round-trip coverage for both paths lives in
``tests/test_config_persistence.py``.

Main Backend Modules
--------------------

``api/main.py``
   FastAPI application, route definitions, upload handling, and response wiring.

``api/models.py``
   SQLAlchemy ORM models for users, recovery codes, uploaded FITS files, and
   related tracking tables.

``api/schemas.py``
   Pydantic request and response models used by the API.

``api/storage.py``
   User-scoped storage-path generation for uploaded FITS files.

``api/database.py``
   Database engine, session creation, and SQLAlchemy base setup.

``api/security.py``
   Authentication helpers and dependency wiring for protected routes.

``api/time_utils.py``
   Timestamp helpers shared by the FastAPI and legacy Flask backends. Recovery
   codes are stored in a plain SQLite ``DATETIME`` column, which cannot hold a
   timezone, so both backends store **naive UTC**: ``utcnow()`` produces it,
   ``format_db_timestamp()`` writes the seconds-resolution layout, and
   ``parse_db_timestamp()`` reads back rows written with or without
   microseconds or an offset.

``backend.py``
   Legacy Flask backend providing equivalent registration, login, recovery and
   configuration endpoints for compatibility with older deployments. Stores its
   data in SQLite (``users.db``) and requires ``flask`` / ``flask-cors``.

Programmatic Use
----------------

For frontend-integrated usage, the simplest client surface is the helper layer
in ``pages/api_client.py``. For broader codebase entry points, see
``api_reference.rst`` for the surrounding module map.