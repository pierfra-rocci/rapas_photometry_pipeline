"""Tests for the shared SMTP transport in :mod:`api.notifications`."""

from __future__ import annotations

import base64
from email.message import Message

import pytest

from api import notifications


class _FakeSMTP:
    """Records the SMTP conversation of a successful send."""

    instances: list["_FakeSMTP"] = []

    def __init__(self, server: str, port: int, timeout: int | None = None) -> None:
        self.server = server
        self.port = port
        self.timeout = timeout
        self.started_tls = False
        self.credentials: tuple[str, str] | None = None
        self.message: Message | None = None
        _FakeSMTP.instances.append(self)

    def __enter__(self) -> "_FakeSMTP":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def starttls(self, context: object = None) -> None:
        self.started_tls = True

    def login(self, user: str, password: str) -> None:
        self.credentials = (user, password)

    def send_message(self, message: Message) -> None:
        self.message = message


class _FailingSMTP(_FakeSMTP):
    def login(self, user: str, password: str) -> None:
        raise OSError("connection refused")


@pytest.fixture(autouse=True)
def _clear_instances() -> None:
    _FakeSMTP.instances.clear()


@pytest.fixture
def settings() -> notifications.SmtpSettings:
    return notifications.SmtpSettings(
        server="smtp.example.com",
        port=587,
        user="sender@example.com",
        password="secret",
    )


@pytest.fixture
def smtp_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FakeSMTP)


def test_send_email_builds_and_sends_the_message(
    smtp_module: None, settings: notifications.SmtpSettings
) -> None:
    notifications.send_email(
        "user@example.com", "Subject line", "Body text", settings=settings
    )

    sent = _FakeSMTP.instances[-1]
    assert (sent.server, sent.port) == ("smtp.example.com", 587)
    assert sent.started_tls is True
    assert sent.credentials == ("sender@example.com", "secret")
    assert sent.message is not None
    assert sent.message["To"] == "user@example.com"
    assert sent.message["Subject"] == "Subject line"


def test_recipient_is_stripped(
    smtp_module: None, settings: notifications.SmtpSettings
) -> None:
    notifications.send_email(
        "  user@example.com  ", "Subject", "Body", settings=settings
    )

    assert _FakeSMTP.instances[-1].message["To"] == "user@example.com"


@pytest.mark.parametrize("recipient", ["", "   ", "not-an-address"])
def test_invalid_recipient_is_a_delivery_error(
    recipient: str, settings: notifications.SmtpSettings
) -> None:
    with pytest.raises(notifications.EmailDeliveryError):
        notifications.send_email(recipient, "Subject", "Body", settings=settings)


def test_missing_configuration_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications, "_config", None)

    with pytest.raises(notifications.EmailNotConfigured):
        notifications.load_settings()


def test_incomplete_configuration_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Partial:
        SMTP_SERVER = "smtp.example.com"
        SMTP_PORT = 587
        SMTP_USER = "sender@example.com"
        SMTP_PASS_ENCODED = ""

    monkeypatch.setattr(notifications, "_config", _Partial)

    with pytest.raises(notifications.EmailNotConfigured):
        notifications.load_settings()


def test_password_is_base64_decoded(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded = base64.b64encode(b"app-password").decode()

    class _Complete:
        SMTP_SERVER = "smtp.example.com"
        SMTP_PORT = "587"
        SMTP_USER = "sender@example.com"
        SMTP_PASS_ENCODED = encoded

    monkeypatch.setattr(notifications, "_config", _Complete)

    loaded = notifications.load_settings()

    assert loaded.port == 587
    assert loaded.password == "app-password"
    assert notifications.is_configured() is True


def test_is_configured_false_without_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications, "_config", None)

    assert notifications.is_configured() is False


def test_try_send_email_reports_failure_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch, settings: notifications.SmtpSettings
) -> None:
    monkeypatch.setattr(notifications.smtplib, "SMTP", _FailingSMTP)

    sent = notifications.try_send_email(
        "user@example.com", "S", "B", settings=settings
    )

    assert sent is False


def test_try_send_email_reports_success(
    smtp_module: None, settings: notifications.SmtpSettings
) -> None:
    sent = notifications.try_send_email(
        "user@example.com", "S", "B", settings=settings
    )

    assert sent is True


def test_recovery_route_maps_missing_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from api import main as api_main

    def _boom(*args: object, **kwargs: object) -> None:
        raise notifications.EmailNotConfigured("no config")

    monkeypatch.setattr(api_main, "send_email", _boom)

    with pytest.raises(HTTPException) as excinfo:
        api_main._send_recovery_email("user@example.com", "123456")

    assert excinfo.value.status_code == 500
    assert excinfo.value.detail == "Email service is not configured."


def test_recovery_route_maps_delivery_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from api import main as api_main

    def _boom(*args: object, **kwargs: object) -> None:
        raise notifications.EmailDeliveryError("smtp down")

    monkeypatch.setattr(api_main, "send_email", _boom)

    with pytest.raises(HTTPException) as excinfo:
        api_main._send_recovery_email("user@example.com", "123456")

    assert excinfo.value.status_code == 500
    assert excinfo.value.detail == "Failed to send recovery email."


def test_recovery_route_sends_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from api import main as api_main

    captured: list[tuple[str, str]] = []
    monkeypatch.setattr(
        api_main,
        "send_email",
        lambda to_email, subject, body: captured.append((subject, body)),
    )

    api_main._send_recovery_email("user@example.com", "654321")

    assert captured == [("Password Recovery Code", "Your recovery code is: 654321")]
