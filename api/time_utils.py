"""Timestamp helpers shared by the FastAPI and legacy Flask backends.

Recovery codes live in a plain ``DATETIME`` column, and SQLite has no
timezone-aware storage, so both backends agree on one convention: the stored
value is a *naive UTC* datetime.  These helpers produce that value and parse
tolerantly, because rows may have been written with or without microseconds,
with a ``T`` separator, or with an explicit UTC offset.
"""

from __future__ import annotations

from datetime import datetime, timezone

# Formats written by the two backends or by SQLAlchemy's SQLite dialect.
_NAIVE_FORMATS = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
)

# Same layout the legacy backend has always written, to keep rows comparable
# as text in SQL.
STORAGE_FORMAT = "%Y-%m-%d %H:%M:%S"


def utcnow() -> datetime:
    """Return the current UTC time as a naive datetime."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc_naive(value: datetime) -> datetime:
    """Convert an aware datetime to naive UTC; leave a naive one untouched."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def format_db_timestamp(value: datetime) -> str:
    """Render a datetime in the naive-UTC layout both backends store."""
    return as_utc_naive(value).strftime(STORAGE_FORMAT)


def parse_db_timestamp(raw: object) -> datetime:
    """Parse a stored timestamp into a naive UTC datetime.

    Accepts ``datetime`` objects and strings with a space or ``T`` separator,
    optional microseconds and an optional ``Z`` or numeric UTC offset.  Raises
    :class:`ValueError`/:class:`TypeError` when the value is not a timestamp.
    """
    if isinstance(raw, datetime):
        return as_utc_naive(raw)
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        raise TypeError(f"Unsupported timestamp value: {raw!r}")

    text = raw.strip()
    if not text:
        raise ValueError("Empty timestamp")

    # ``fromisoformat`` handles offsets, the ``T`` separator and microseconds.
    # Normalize a trailing ``Z`` first for older Python versions.
    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        return as_utc_naive(datetime.fromisoformat(iso_text))
    except ValueError:
        pass

    for fmt in _NAIVE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized timestamp format: {raw!r}")
