#!/usr/bin/env python3
"""Capture, verify and compare golden results for RPP analyses.

Why this exists
---------------
The batch feature requires extracting the analysis orchestration out of
``pages/app.py`` into a callable service. That refactor is only safe if it can
be shown to produce the same science output as the current code. This script
records a *golden baseline*: a small JSON file holding a digest per result
artifact, so any later run can be compared against it without keeping the
original results around.

The repository ships no FITS images and the current application has no callable
entry point, so the sequence is:

1. Run three representative images through the application as usual (one
   analysis each). The results land in the archive directory as
   ``<base>_<timestamp>.zip``, and the WCS copy lands in
   ``rpp_data/fits/private_v2/user_<id>/YYYY/MM/<base>_wcs.fits``.
2. Capture one baseline per image::

       python scripts/capture_golden_baselines.py capture \\
           --label ngc1234_r \\
           --results rpp_results \\
           --fits rpp_data/fits/private_v2/user_7/2026/11/ngc1234_wcs.fits

3. After a refactor, verify a re-run against it::

       python scripts/capture_golden_baselines.py verify \\
           --baseline tests/baselines/ngc1234_r.json --results rpp_results

Comparison modes
----------------
Artifacts are compared according to their type, because byte equality is not
always the right question:

``fits``
    HDU count, per-HDU type, header cards (``CHECKSUM``, ``DATASUM`` and
    ``DATE`` dropped) and the raw data bytes. This proves the astrometric
    solution and the pixels are unchanged even if the file gains a checksum.
``csv``
    Header, row count and cell values. :func:`compare_results` can additionally
    allow a relative/absolute tolerance, because catalog-derived magnitudes are
    not bit-identical when the upstream services return slightly different
    source lists.
``text``
    Normalised before hashing: timestamps, absolute paths, durations, memory
    figures, UUIDs, temporary filenames and the pipeline version are masked, so
    a log that only differs by "when" and "where" still matches.
``exact``
    Raw bytes (plots, PDFs, arrays).

Note on determinism: a golden baseline is only meaningful when the upstream
catalog services return the same data. Persist the run's log next to the
baseline and re-capture deliberately, with ``--force``, when the catalogs
legitimately change.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import sys
import zipfile
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA_VERSION = 1
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE_DIR = PROJECT_ROOT / "tests" / "baselines"

#: FITS header cards that describe the file rather than the observation.
VOLATILE_FITS_KEYS = frozenset({"CHECKSUM", "DATASUM", "DATE"})

_CSV_SUFFIXES = frozenset({".csv"})
_FITS_SUFFIXES = frozenset({".fits", ".fit", ".fts"})
_TEXT_SUFFIXES = frozenset(
    {".txt", ".log", ".json", ".vot", ".xml", ".html", ".md", ".yaml", ".yml"}
)
_JUNK_NAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"']*")
_UNIX_PATH_RE = re.compile(
    r"/(?:home|tmp|Users|var|mnt|opt|root|private|Volumes|srv)/[^\s\"']*"
)
_HEX_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_TEMP_FILE_RE = re.compile(r"\.rpp-wcs-[A-Za-z0-9_]+")
_VERSION_RE = re.compile(r"RPP v\d+\.\d+\.\d+")
_DURATION_RE = re.compile(
    r"(?i)\b(?:took|elapsed|duration|completed in)\s*[:=]?\s*"
    r"\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|min|minutes)\b"
)
_MEMORY_RE = re.compile(
    r"(?i)\b(?:memory|ram)(?:\s+usage)?\s*[:=]\s*\d+(?:\.\d+)?\s*(?:B|KB|MB|GB)\b"
)
_SESSION_RE = re.compile(r"session_[0-9a-fA-F]{8,}")

_NORMALIZATIONS = (
    (_TIMESTAMP_RE, "<TIMESTAMP>"),
    (_UUID_RE, "<UUID>"),
    (_WINDOWS_PATH_RE, "<PATH>"),
    (_UNIX_PATH_RE, "<PATH>"),
    (_HEX_ADDRESS_RE, "<ADDR>"),
    (_TEMP_FILE_RE, "<TMP>"),
    (_VERSION_RE, "RPP v<VERSION>"),
    (_DURATION_RE, "<DURATION>"),
    (_MEMORY_RE, "<MEMORY>"),
    (_SESSION_RE, "<SESSION>"),
)


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def normalize_text(text: str) -> str:
    """Mask run-specific details so that equivalent outputs compare equal.

    Only used for human-readable artifacts (logs, headers, JSON). Catalogs are
    compared cell by cell instead, and binary artifacts byte for byte.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    for pattern, replacement in _NORMALIZATIONS:
        text = pattern.sub(replacement, text)
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _digest(text: str | bytes) -> str:
    payload = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha256(payload).hexdigest()


# ---------------------------------------------------------------------------
# Artifact readers
# ---------------------------------------------------------------------------


def mode_for(name: str) -> str:
    """Return the comparison mode implied by an artifact's filename."""
    suffix = Path(name).suffix.lower()
    if suffix in _FITS_SUFFIXES:
        return "fits"
    if suffix in _CSV_SUFFIXES:
        return "csv"
    if suffix in _TEXT_SUFFIXES:
        return "text"
    return "exact"


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace")


def read_csv_rows(data: bytes) -> list[list[str]]:
    """Parse CSV bytes into stripped rows, dropping trailing blank rows."""
    import csv

    rows = [
        [cell.strip() for cell in row]
        for row in csv.reader(io.StringIO(_decode(data)))
        if any(cell.strip() for cell in row)
    ]
    return rows


def _csv_artifact(data: bytes) -> tuple[str, dict[str, Any]]:
    rows = read_csv_rows(data)
    columns = rows[0] if rows else []
    canonical = "\n".join("\x1f".join(row) for row in rows)
    detail = {"columns": columns, "rows": max(len(rows) - 1, 0)}
    return _digest(f"{len(columns)}\x1e{len(rows)}\x1e{canonical}"), detail


def _fits_artifact(data: bytes) -> tuple[str, dict[str, Any]]:
    """Digest a FITS file structurally, ignoring file-level bookkeeping cards."""
    import numpy as np
    from astropy.io import fits

    parts: list[str] = []
    hdus: list[dict[str, Any]] = []
    with fits.open(
        io.BytesIO(data), memmap=False, do_not_scale_image_data=True
    ) as hdul:
        for index, hdu in enumerate(hdul):
            header_lines = [
                f"{key}={normalize_text(str(value))}"
                for key, value in hdu.header.items()
                if key not in VOLATILE_FITS_KEYS
            ]
            if hdu.data is None:
                data_digest = "-"
                nbytes = 0
            else:
                array = np.ascontiguousarray(hdu.data)
                data_digest = hashlib.sha256(array.tobytes()).hexdigest()
                nbytes = int(array.nbytes)
            parts.append(
                f"#{index}:{type(hdu).__name__}\n"
                + "\n".join(header_lines)
                + f"\ndata:{data_digest}"
            )
            hdus.append(
                {
                    "index": index,
                    "type": type(hdu).__name__,
                    "cards": len(hdu.header),
                    "bytes": nbytes,
                }
            )
    return _digest("\n\n".join(parts)), {"hdus": hdus}


def describe_artifact(name: str, data: bytes) -> dict[str, Any]:
    """Return the JSON-serialisable description of one artifact."""
    mode = mode_for(name)
    if mode == "fits":
        digest, detail = _fits_artifact(data)
    elif mode == "csv":
        digest, detail = _csv_artifact(data)
    elif mode == "text":
        text = normalize_text(_decode(data))
        digest, detail = _digest(text), {"lines": text.count("\n") + bool(text)}
    else:
        digest, detail = _digest(data), {}
    return {
        "name": name,
        "mode": mode,
        "size": len(data),
        "digest": digest,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# Collecting a results directory
# ---------------------------------------------------------------------------


def _is_junk(path: Path) -> bool:
    return path.name in _JUNK_NAMES or path.suffix.lower() == ".pyc"


def collect_sources(
    results_dir: Path, extra_results: Sequence[Path] = ()
) -> dict[str, bytes]:
    """Map artifact name to raw bytes for a results directory.

    Loose result files are collected first. Members of any ZIP found in the
    directory are then added under their bare filename, because
    ``zip_results_on_exit`` removes the loose files once it has archived them.
    A loose file always wins over a ZIP member of the same name.
    """
    results_dir = Path(results_dir)
    if not results_dir.is_dir():
        raise NotADirectoryError(f"Results directory not found: {results_dir}")

    sources: dict[str, bytes] = {}
    for path in sorted(p for p in results_dir.rglob("*") if p.is_file()):
        if _is_junk(path) or path.suffix.lower() == ".zip":
            continue
        sources[path.relative_to(results_dir).as_posix()] = path.read_bytes()

    for zip_path in sorted(results_dir.rglob("*.zip")):
        with zipfile.ZipFile(zip_path) as archive:
            for info in sorted(archive.infolist(), key=lambda item: item.filename):
                if info.is_dir():
                    continue
                name = Path(info.filename).name
                if not name or name in sources or _is_junk(Path(name)):
                    continue
                if Path(name).suffix.lower() == ".zip":
                    continue
                sources[name] = archive.read(info)

    for path in extra_results:
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"Extra result file not found: {path}")
        sources.setdefault(path.name, path.read_bytes())

    return sources


# ---------------------------------------------------------------------------
# Capture and verify
# ---------------------------------------------------------------------------


def _pipeline_version() -> str | None:
    try:
        from src.__version__ import version  # noqa: PLC0415 - optional import
    except Exception:  # pragma: no cover - version module is expected to exist
        return None
    return str(version)


def build_payload(
    label: str, results_dir: Path, extra_results: Sequence[Path] = ()
) -> dict[str, Any]:
    """Build the baseline payload for one analysis run."""
    sources = collect_sources(results_dir, extra_results)
    return {
        "schema": SCHEMA_VERSION,
        "label": label,
        "pipeline_version": _pipeline_version(),
        "source": str(results_dir),
        "artifacts": {
            name: describe_artifact(name, data)
            for name, data in sorted(sources.items())
        },
    }


def write_baseline(payload: dict[str, Any], path: Path, *, force: bool = False) -> Path:
    """Write a baseline, refusing to replace an existing one silently."""
    path = Path(path)
    if path.exists() and not force:
        raise FileExistsError(
            f"{path} already exists; pass --force to replace the golden baseline"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True)
    path.write_text(serialized + "\n", encoding="utf-8")
    return path


def verify_payload(
    baseline: dict[str, Any],
    results_dir: Path,
    extra_results: Sequence[Path] = (),
) -> list[str]:
    """Compare a results directory against a baseline payload.

    Returns a list of human-readable findings. Entries starting with
    ``warning:`` are informational; any other entry is a mismatch.
    """
    problems: list[str] = []

    captured_version = baseline.get("pipeline_version")
    current_version = _pipeline_version()
    if captured_version and current_version and captured_version != current_version:
        problems.append(
            f"warning: baseline captured with RPP v{captured_version}, "
            f"current version is RPP v{current_version}"
        )

    expected: dict[str, Any] = baseline.get("artifacts", {})
    actual = {
        name: describe_artifact(name, data)
        for name, data in collect_sources(results_dir, extra_results).items()
    }

    for name in sorted(set(expected) - set(actual)):
        problems.append(f"missing artifact: {name}")
    for name in sorted(set(actual) - set(expected)):
        problems.append(f"unexpected artifact: {name}")

    for name in sorted(set(expected) & set(actual)):
        want, got = expected[name], actual[name]
        if want.get("mode") != got["mode"]:
            problems.append(
                f"{name}: comparison mode changed "
                f"({want.get('mode')} -> {got['mode']})"
            )
            continue
        if want.get("digest") == got["digest"]:
            continue
        problems.append(f"{name}: content differs ({_describe_difference(want, got)})")

    return problems


def _describe_difference(want: dict[str, Any], got: dict[str, Any]) -> str:
    want_detail, got_detail = want.get("detail", {}), got.get("detail", {})
    if want.get("mode") == "csv":
        want_columns = want_detail.get("columns", [])
        got_columns = got_detail.get("columns", [])
        if want_columns == got_columns and want_detail.get("rows") == got_detail.get(
            "rows"
        ):
            return (
                f"same shape ({len(want_columns)} columns x "
                f"{want_detail.get('rows')} rows), values differ"
            )
        return (
            f"columns {len(want_columns)} -> {len(got_columns)}, rows "
            f"{want_detail.get('rows')} -> {got_detail.get('rows')}"
        )
    if want.get("mode") == "fits":
        return (
            f"{len(want_detail.get('hdus', []))} HDU -> "
            f"{len(got_detail.get('hdus', []))} HDU, "
            f"{want.get('size')} -> {got.get('size')} bytes"
        )
    return f"{want.get('size')} -> {got.get('size')} bytes"


# ---------------------------------------------------------------------------
# Tolerant comparison of two runs
# ---------------------------------------------------------------------------


def _cells_equal(left: str, right: str, rtol: float, atol: float) -> bool:
    if left == right:
        return True
    try:
        a, b = float(left), float(right)
    except ValueError:
        return False
    if math.isnan(a) or math.isnan(b):
        return math.isnan(a) and math.isnan(b)
    return math.isclose(a, b, rel_tol=rtol, abs_tol=atol)


def compare_results(
    dir_a: Path,
    dir_b: Path,
    *,
    rtol: float = 0.0,
    atol: float = 0.0,
    extra_a: Sequence[Path] = (),
    extra_b: Sequence[Path] = (),
) -> list[str]:
    """Compare two result sets, allowing a tolerance on catalog values.

    This is the acceptance check for the service-layer extraction: run the same
    image through the interactive path and through ``run_analysis()`` and assert
    the catalogs agree. ``rtol``/``atol`` exist because upstream catalog
    services can return marginally different source lists between runs.
    """
    problems: list[str] = []
    sources_a = collect_sources(dir_a, extra_a)
    sources_b = collect_sources(dir_b, extra_b)

    for name in sorted(set(sources_a) - set(sources_b)):
        problems.append(f"only in {dir_a}: {name}")
    for name in sorted(set(sources_b) - set(sources_a)):
        problems.append(f"only in {dir_b}: {name}")

    for name in sorted(set(sources_a) & set(sources_b)):
        data_a, data_b = sources_a[name], sources_b[name]
        mode = mode_for(name)
        if mode == "csv":
            problems.extend(
                _compare_csv(name, data_a, data_b, rtol=rtol, atol=atol)
            )
            continue
        digest_a = describe_artifact(name, data_a)["digest"]
        digest_b = describe_artifact(name, data_b)["digest"]
        if digest_a != digest_b:
            problems.append(f"{name}: content differs")

    return problems


def _compare_csv(
    name: str, data_a: bytes, data_b: bytes, *, rtol: float, atol: float
) -> list[str]:
    rows_a = read_csv_rows(data_a)
    rows_b = read_csv_rows(data_b)
    problems: list[str] = []

    if not rows_a or not rows_b:
        return [] if rows_a == rows_b else [f"{name}: one file is empty"]

    if rows_a[0] != rows_b[0]:
        problems.append(f"{name}: header differs")
    if len(rows_a) != len(rows_b):
        problems.append(
            f"{name}: row count {len(rows_a) - 1} -> {len(rows_b) - 1}"
        )

    reported = 0
    for line, (row_a, row_b) in enumerate(zip(rows_a[1:], rows_b[1:]), start=2):
        if len(row_a) != len(row_b):
            problems.append(f"{name}: row {line} has a different column count")
            reported += 1
            continue
        for column, (cell_a, cell_b) in enumerate(zip(row_a, row_b)):
            if _cells_equal(cell_a, cell_b, rtol, atol):
                continue
            if reported < 10:
                problems.append(
                    f"{name}: row {line}, column {column + 1}: "
                    f"{cell_a!r} -> {cell_b!r}"
                )
            reported += 1
    if reported > 10:
        problems.append(f"{name}: {reported - 10} further cell differences")
    return problems


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Capture, verify or compare golden RPP results.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--results",
            type=Path,
            required=True,
            help="directory holding the run's result files or its ZIP archive",
        )
        sub.add_argument(
            "--fits",
            type=Path,
            nargs="*",
            default=(),
            help="extra FITS files to include, e.g. the *_wcs.fits in rpp_data/fits/",
        )

    capture = subparsers.add_parser("capture", help="record a golden baseline")
    capture.add_argument("--label", required=True, help="baseline name, e.g. ngc1234_r")
    add_common(capture)
    capture.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_BASELINE_DIR,
        help=f"baseline directory (default: {DEFAULT_BASELINE_DIR})",
    )
    capture.add_argument(
        "--force",
        action="store_true",
        help="replace an existing baseline (destroys the golden reference)",
    )

    verify = subparsers.add_parser("verify", help="check a run against a baseline")
    verify.add_argument("--baseline", type=Path, required=True)
    add_common(verify)

    compare = subparsers.add_parser(
        "compare", help="compare two runs, with an optional numeric tolerance"
    )
    compare.add_argument("--a", type=Path, required=True)
    compare.add_argument("--b", type=Path, required=True)
    compare.add_argument("--rtol", type=float, default=0.0)
    compare.add_argument("--atol", type=float, default=0.0)

    return parser


def _report(problems: Iterable[str], scope: str) -> int:
    problems = list(problems)
    failures = [line for line in problems if not line.startswith("warning:")]
    for line in problems:
        print(f"  {line}")
    if failures:
        print(f"FAIL: {len(failures)} difference(s) in {scope}")
        return 1
    print(f"OK: {scope} matches" + (" (with warnings)" if problems else ""))
    return 0


def _run(args: argparse.Namespace) -> int:
    if args.command == "capture":
        payload = build_payload(args.label, args.results, args.fits)
        if not payload["artifacts"]:
            print(f"FAIL: no result artifacts found in {args.results}")
            return 1
        path = write_baseline(payload, args.out / f"{args.label}.json", force=args.force)
        print(f"Captured {len(payload['artifacts'])} artifact(s) -> {path}")
        for name in payload["artifacts"]:
            print(f"  {name}")
        return 0

    if args.command == "verify":
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        if baseline.get("schema") != SCHEMA_VERSION:
            print(
                f"FAIL: baseline schema {baseline.get('schema')} "
                f"is not {SCHEMA_VERSION}; re-capture it"
            )
            return 1
        return _report(
            verify_payload(baseline, args.results, args.fits),
            f"{args.baseline.name} vs {args.results}",
        )

    return _report(
        compare_results(args.a, args.b, rtol=args.rtol, atol=args.atol),
        f"{args.a} vs {args.b}",
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _run(args)
    except (FileExistsError, FileNotFoundError, NotADirectoryError) as exc:
        print(f"FAIL: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
