"""Client utilities for talking to the FastAPI backend."""

from __future__ import annotations

import os
import logging
from typing import Any, Dict, Optional

import requests  # type: ignore[import]
from requests.auth import HTTPBasicAuth  # type: ignore[import]

DEFAULT_API_URL = os.getenv("RPP_API_URL", "http://localhost:8000")
DEFAULT_LEGACY_URL = os.getenv("RPP_LEGACY_URL", "http://localhost:5000")
_REQUEST_TIMEOUT = 15
_UPLOAD_TIMEOUT = 300


def can_view_pipeline_logs(user_id: object) -> bool:
    """Check the operator-configured account IDs allowed to view global logs."""
    if type(user_id) is not int:
        return False
    configured = os.getenv("RPP_LOG_ADMIN_USER_IDS", "").strip()
    if not configured:
        return False
    values = [value.strip() for value in configured.split(",")]
    if any(
        not value.removeprefix("-").isascii() or not value.removeprefix("-").isdecimal()
        for value in values
    ):
        logging.getLogger(__name__).error(
            "Invalid RPP_LOG_ADMIN_USER_IDS; pipeline log access is disabled."
        )
        return False
    try:
        return user_id in {int(value) for value in values}
    except ValueError:
        logging.getLogger(__name__).error(
            "Invalid RPP_LOG_ADMIN_USER_IDS; pipeline log access is disabled."
        )
        return False


def _build_backend_info(
    mode: str,
    api_url: str,
    legacy_url: str,
    message: str,
) -> Dict[str, str]:
    """Return the normalized backend selection payload."""
    return {
        "mode": mode,
        "api_base_url": api_url,
        "legacy_backend_url": legacy_url,
        "message": message,
    }


def _legacy_backend_reachable(legacy_url: str, timeout: float) -> bool:
    """Best-effort probe for the legacy Flask backend.

    The legacy service has no dedicated health route. A GET on the POST-only
    /login endpoint should normally return 405 when the server is alive.
    """
    try:
        response = requests.get(
            f"{legacy_url}/login",
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException:
        return False
    return response.status_code in {200, 400, 401, 405}


class ApiError(Exception):
    """Raised when the API returns an error response."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class ApiClient:
    """Thin wrapper around HTTP calls to the FastAPI service."""

    def __init__(self, base_url: Optional[str] = None) -> None:
        root = base_url or DEFAULT_API_URL
        self.base_url = root.rstrip("/")
        self.username: Optional[str] = None
        self.user_id: Optional[int] = None

    # ------------------------------------------------------------------
    # Authentication helpers
    # ------------------------------------------------------------------
    def login(self, username: str, password: str) -> str:
        """Validate credentials against the API."""
        payload = {"username": username, "password": password}
        response = self._post("/api/login", json=payload, auth=None)
        try:
            data = response.json()
        except ValueError:
            data = None
        canonical_username = data.get("username") if isinstance(data, dict) else None
        self.username = (
            canonical_username if isinstance(canonical_username, str) else None
        )
        user_id = data.get("user_id") if isinstance(data, dict) else None
        self.user_id = user_id if type(user_id) is int else None
        return self._extract_message(response)

    def register(self, username: str, password: str, email: str) -> str:
        """Register a new user."""
        payload = {"username": username, "password": password, "email": email}
        response = self._post("/api/register", json=payload, auth=None)
        return self._extract_message(response)

    def request_password_recovery(self, email: str) -> str:
        """Trigger password recovery email."""
        payload = {"email": email}
        response = self._post("/api/recovery/request", json=payload, auth=None)
        return self._extract_message(response)

    def confirm_password_recovery(
        self,
        email: str,
        code: str,
        new_password: str,
    ) -> str:
        """Complete password reset using a recovery code."""
        payload = {
            "email": email,
            "code": code,
            "new_password": new_password,
        }
        response = self._post("/api/recovery/confirm", json=payload, auth=None)
        return self._extract_message(response)

    # ------------------------------------------------------------------
    # Configuration endpoints
    # ------------------------------------------------------------------
    def get_config(
        self,
        username: str,
        password: str,
    ) -> Optional[Dict[str, Any]]:
        """Fetch stored user configuration."""
        response = self._get(
            "/api/config",
            auth=HTTPBasicAuth(username, password),
        )
        data = response.json()
        return data.get("config") if isinstance(data, dict) else None

    def save_config(
        self,
        username: str,
        password: str,
        config: Dict[str, Any],
    ) -> str:
        """Persist user configuration."""
        payload = {"config": config}
        response = self._post(
            "/api/config",
            json=payload,
            auth=HTTPBasicAuth(username, password),
        )
        return self._extract_message(response)

    # ------------------------------------------------------------------
    # Batch queue endpoints
    # ------------------------------------------------------------------
    def upload_fits(
        self,
        username: str,
        password: str,
        filename: str,
        content: bytes,
    ) -> Dict[str, Any]:
        """Upload one FITS image and return the stored record.

        The route is idempotent: identical bytes answer ``200`` with
        ``duplicate: true`` and the existing id, so a retried batch just reuses
        the record.
        """
        try:
            response = requests.post(
                f"{self.base_url}/api/upload/fits",
                files={"file": (filename, content, "application/fits")},
                auth=HTTPBasicAuth(username, password),
                timeout=_UPLOAD_TIMEOUT,
            )
        except requests.RequestException as exc:  # pragma: no cover
            raise ApiError(status_code=0, message=str(exc)) from exc
        self._raise_for_status(response)
        data = response.json()
        return data if isinstance(data, dict) else {}

    def submit_batch(
        self,
        username: str,
        password: str,
        fits_ids: list[int],
        parameters: Dict[str, Any],
        label: Optional[str] = None,
        notify: bool = True,
    ) -> Dict[str, Any]:
        """Queue one analysis job per FITS id."""
        payload = {
            "fits_ids": fits_ids,
            "parameters": parameters,
            "label": label,
            "notify": notify,
        }
        response = self._post(
            "/api/batches",
            json=payload,
            auth=HTTPBasicAuth(username, password),
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def list_batches(self, username: str, password: str) -> list[Dict[str, Any]]:
        """Return the caller's batches, newest first."""
        response = self._get(
            "/api/batches", auth=HTTPBasicAuth(username, password)
        )
        data = response.json()
        batches = data.get("batches") if isinstance(data, dict) else None
        return batches if isinstance(batches, list) else []

    def get_batch(
        self, username: str, password: str, batch_id: int
    ) -> Dict[str, Any]:
        """Return one batch with its per-image rows."""
        response = self._get(
            f"/api/batches/{batch_id}", auth=HTTPBasicAuth(username, password)
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def cancel_batch(
        self, username: str, password: str, batch_id: int
    ) -> Dict[str, Any]:
        """Cancel every image of a batch that has not started yet."""
        response = self._post(
            f"/api/batches/{batch_id}/cancel",
            json=None,
            auth=HTTPBasicAuth(username, password),
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def cancel_job(
        self, username: str, password: str, job_id: int
    ) -> Dict[str, Any]:
        """Cancel one image that is still waiting in the queue."""
        response = self._post(
            f"/api/jobs/{job_id}/cancel",
            json=None,
            auth=HTTPBasicAuth(username, password),
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def retry_job(
        self, username: str, password: str, job_id: int
    ) -> Dict[str, Any]:
        """Queue a failed or cancelled image again with its stored parameters."""
        response = self._post(
            f"/api/jobs/{job_id}/retry",
            json=None,
            auth=HTTPBasicAuth(username, password),
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def queue_stats(self, username: str, password: str) -> Dict[str, Any]:
        """Return deployment-wide queue health (counts, ages, backlog)."""
        response = self._get(
            "/api/queue/stats", auth=HTTPBasicAuth(username, password)
        )
        data = response.json()
        return data if isinstance(data, dict) else {}

    def download_archive(
        self, username: str, password: str, archive_id: int
    ) -> bytes:
        """Fetch one result archive's bytes for a download button."""
        try:
            response = requests.get(
                f"{self.base_url}/api/archives/{archive_id}/download",
                auth=HTTPBasicAuth(username, password),
                timeout=_UPLOAD_TIMEOUT,
            )
        except requests.RequestException as exc:  # pragma: no cover
            raise ApiError(status_code=0, message=str(exc)) from exc
        self._raise_for_status(response)
        return response.content

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _get(
        self,
        path: str,
        auth: Optional[HTTPBasicAuth],
    ) -> requests.Response:
        try:
            response = requests.get(
                f"{self.base_url}{path}",
                auth=auth,
                timeout=_REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:  # pragma: no cover
            raise ApiError(status_code=0, message=str(exc)) from exc
        self._raise_for_status(response)
        return response

    def _post(
        self,
        path: str,
        json: Optional[Dict[str, Any]],
        auth: Optional[HTTPBasicAuth],
    ) -> requests.Response:
        try:
            response = requests.post(
                f"{self.base_url}{path}",
                json=json,
                auth=auth,
                timeout=_REQUEST_TIMEOUT,
            )
        except requests.RequestException as exc:  # pragma: no cover
            raise ApiError(status_code=0, message=str(exc)) from exc
        self._raise_for_status(response)
        return response

    @staticmethod
    def _extract_message(response: requests.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            return response.text or ""
        if isinstance(data, dict) and "message" in data:
            return str(data["message"])
        return response.text or ""

    @staticmethod
    def _raise_for_status(response: requests.Response) -> None:
        if response.ok:
            return
        message = ApiClient._extract_error_message(response)
        raise ApiError(status_code=response.status_code, message=message)

    @staticmethod
    def _extract_error_message(response: requests.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            return response.text or "Unexpected error"
        if isinstance(data, dict):
            if "detail" in data:
                detail = data["detail"]
                if isinstance(detail, str):
                    return detail
                if isinstance(detail, dict) and "msg" in detail:
                    return str(detail["msg"])
            if "message" in data:
                return str(data["message"])
        return response.text or "Unexpected error"


def detect_backend(timeout: float = 2.0) -> Dict[str, str]:
    """Determine which backend should be used by probing the API."""
    api_url_env = os.getenv("RPP_API_URL")
    legacy_url_env = os.getenv("RPP_LEGACY_URL")

    api_url = (api_url_env or DEFAULT_API_URL).rstrip("/")
    legacy_url = (legacy_url_env or DEFAULT_LEGACY_URL).rstrip("/")

    health_url = f"{api_url}/health"
    try:
        response = requests.get(health_url, timeout=timeout)
        if response.ok:
            return _build_backend_info(
                mode="api",
                api_url=api_url,
                legacy_url=legacy_url,
                message="",
            )

        if _legacy_backend_reachable(legacy_url, timeout):
            return _build_backend_info(
                mode="legacy",
                api_url=api_url,
                legacy_url=legacy_url,
                message=(
                    "API backend unhealthy "
                    f"(GET /health returned {response.status_code}). "
                    "Using legacy server"
                ),
            )

        return _build_backend_info(
            mode="unavailable",
            api_url=api_url,
            legacy_url=legacy_url,
            message=(
                "API backend reachable but unhealthy "
                f"(GET /health returned {response.status_code}). "
                "Legacy backend not detected."
            ),
        )
    except requests.RequestException as exc:
        if _legacy_backend_reachable(legacy_url, timeout):
            return _build_backend_info(
                mode="legacy",
                api_url=api_url,
                legacy_url=legacy_url,
                message="API backend not reachable. Using legacy server",
            )

        return _build_backend_info(
            mode="unavailable",
            api_url=api_url,
            legacy_url=legacy_url,
            message=(
                "No backend available. "
                f"API probe failed: {exc}. Legacy backend not detected."
            ),
        )
