"""Outbound email transport shared by the FastAPI backend and the batch worker.

The password-recovery route used to build and send its own SMTP message inside
``api/main.py``. Batch completion notices need the same transport from another
process: the worker runs outside a request, so it must not import the FastAPI
application object and must not raise HTTP exceptions into a queue loop.

The SMTP mechanics live here, in one place, with two entry points:

``send_email``
    Raises :class:`EmailNotConfigured` or :class:`EmailDeliveryError`. Used by
    the API, which maps each case onto the HTTP status code it already
    returned.

``try_send_email``
    Returns ``bool`` and never raises. Used by the worker, where an SMTP outage
    must neither fail nor stall a photometry job.

Settings are read from the optional top-level ``config`` module
(``SMTP_SERVER``, ``SMTP_PORT``, ``SMTP_USER``, ``SMTP_PASS_ENCODED``) exactly as
before. ``config.py`` is git-ignored and the application degrades gracefully
when it is absent.
"""

from __future__ import annotations

import base64
import smtplib
import ssl
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

SMTP_TIMEOUT_SECONDS = 15

try:  # pragma: no cover - optional SMTP configuration
    import config as _config  # type: ignore[import]
except ImportError:  # pragma: no cover - optional SMTP configuration
    _config = None


class EmailNotConfigured(RuntimeError):
    """Raised when the SMTP settings are missing or unusable."""


class EmailDeliveryError(RuntimeError):
    """Raised when the SMTP settings exist but the message could not be sent."""


@dataclass(frozen=True)
class SmtpSettings:
    """Validated SMTP connection settings."""

    server: str
    port: int
    user: str
    password: str


def load_settings() -> SmtpSettings:
    """Return the configured SMTP settings.

    Raises:
        EmailNotConfigured: if ``config`` is missing, incomplete, or the stored
            password is not valid base64.
    """
    if _config is None:
        raise EmailNotConfigured(
            "SMTP configuration module 'config' is not available."
        )

    server = getattr(_config, "SMTP_SERVER", None)
    port = getattr(_config, "SMTP_PORT", None)
    user = getattr(_config, "SMTP_USER", None)
    encoded_pass = getattr(_config, "SMTP_PASS_ENCODED", "")

    try:
        password = base64.b64decode(encoded_pass).decode() if encoded_pass else None
    except (ValueError, UnicodeDecodeError) as exc:
        raise EmailNotConfigured(
            "SMTP_PASS_ENCODED is not valid base64-encoded text."
        ) from exc

    if server is None or port is None or user is None or password is None:
        raise EmailNotConfigured(
            "SMTP_SERVER, SMTP_PORT, SMTP_USER and SMTP_PASS_ENCODED must be set."
        )

    try:
        return SmtpSettings(
            server=str(server),
            port=int(port),
            user=str(user),
            password=str(password),
        )
    except (TypeError, ValueError) as exc:
        raise EmailNotConfigured("SMTP_PORT must be an integer.") from exc


def is_configured() -> bool:
    """Return True when an email can at least be attempted.

    Used by the batch page to warn at submit time instead of promising a
    notification that cannot be sent.
    """
    try:
        load_settings()
    except EmailNotConfigured:
        return False
    return True


def send_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    settings: Optional[SmtpSettings] = None,
) -> None:
    """Send a plain-text email, raising on failure.

    Args:
        to_email: Recipient address.
        subject: Message subject.
        body: Plain-text body.
        settings: Optional pre-resolved settings; loaded from ``config`` when
            omitted (useful for tests and for a future settings cache).

    Raises:
        EmailNotConfigured: if the settings are unusable.
        EmailDeliveryError: if the message could not be handed to the server.
    """
    recipient = (to_email or "").strip()
    if not recipient or "@" not in recipient:
        raise EmailDeliveryError(f"Invalid recipient address: {to_email!r}")

    resolved = settings or load_settings()

    message = MIMEMultipart()
    message["From"] = resolved.user
    message["To"] = recipient
    message["Subject"] = subject
    message.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP(
            resolved.server, resolved.port, timeout=SMTP_TIMEOUT_SECONDS
        ) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(resolved.user, resolved.password)
            server.send_message(message)
    except (smtplib.SMTPException, OSError) as exc:
        raise EmailDeliveryError(
            f"Failed to send email to {recipient}: {exc}"
        ) from exc


def try_send_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    settings: Optional[SmtpSettings] = None,
) -> bool:
    """Send an email and report success, never raising.

    The worker uses this so that an unreachable SMTP server cannot fail or
    stall a queued analysis. The caller records the outcome as a ``JobEvent``.
    """
    try:
        send_email(to_email, subject, body, settings=settings)
    except (EmailNotConfigured, EmailDeliveryError):
        return False
    return True


__all__ = [
    "EmailDeliveryError",
    "EmailNotConfigured",
    "SMTP_TIMEOUT_SECONDS",
    "SmtpSettings",
    "is_configured",
    "load_settings",
    "send_email",
    "try_send_email",
]
