#!/usr/bin/env python3
"""Summarize the numerical contents of the BOBcat catalog over IVOA TAP.

Talks to the DaCHS service (see ../dachs/README.md) exactly the way an outside
VO client would -- VOSI table metadata plus sync ADQL over HTTP -- so what it
prints is what a TOPCAT/pyvo user would actually get, not what the Django ORM
sees.

Usage (stack up, see ../README.md):

    python3 scripts/tap_summary.py
    python3 scripts/tap_summary.py --table bobcat.binary_model --json out.json
    BOBCAT_BASE_URL=https://bobcat.example.org python3 scripts/tap_summary.py

For each table it reports the row count and, per numeric column, the number of
valid/null values and min/median/max/mean/stddev. Columns are discovered from
the service's own VOSI metadata rather than hardcoded, so a new column in
dachs/inputs/bobcat/q.rd shows up here without a code change.

Note on units: masses are log10(M_sun) in this catalog (q.rd declares the unit
per column, and it is echoed in the report) -- the statistics are computed on
the stored values, so a "mean" mass is a mean of logarithms.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import warnings
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

import numpy as np

# DaCHS's VOTable/metadata documents are standards-compliant but trip pedantic
# astropy/pyvo warnings on some versions; same filters as
# tests/integration/test_tap_protocol.py.
warnings.filterwarnings("ignore", category=Warning, module=r"pyvo\..*")
warnings.filterwarnings("ignore", category=Warning, module=r"astropy\.io\.votable\..*")

DEFAULT_SCHEMA = "bobcat"
DEFAULT_MAX_ROWS = 100_000

# nginx rate-limits /tap (10 r/s, burst 20 -- see ../nginx/nginx.conf) and
# answers 429 when a client runs over. Summarizing every table is a burst of
# small queries, so back off and retry rather than failing the run. POST has to
# be opted into explicitly: urllib3 won't retry it by default, but TAP /sync is
# a POST and re-running a SELECT is harmless.
DEFAULT_RETRIES = 5
RETRY_BACKOFF = 0.5  # seconds; doubles each attempt
RETRY_STATUSES = (429, 500, 502, 503, 504)

# VOTable datatypes (column.datatype.content) that carry numbers worth
# summarizing. 'boolean', 'char'/'unicodeChar' and the complex types are not
# numeric for our purposes; 'bit' and 'unsignedByte' are, but DaCHS never emits
# them for this RD -- listing them costs nothing and avoids a silent omission.
NUMERIC_DATATYPES = frozenset(
    {"short", "int", "long", "float", "double", "unsignedByte"}
)

# Identifier columns (primary/foreign keys). Statistics over surrogate keys are
# noise, so they are excluded unless --include-ids is given.
IDENTIFIER_UCD_PREFIXES = ("meta.id",)

# Schema/table names reach ADQL as string literals and quoted identifiers, and
# they can come from the command line, so they are whitelisted rather than
# escaped.
SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")


# ── pure summarizing logic (no network; unit-tested) ─────────────────────────

@dataclass(frozen=True)
class ColumnMeta:
    """One column's declared metadata, as the service reports it."""

    name: str
    datatype: str | None = None
    arraysize: str | None = None
    unit: str | None = None
    ucd: str | None = None


@dataclass(frozen=True)
class ColumnSummary:
    """Statistics for one numeric column."""

    name: str
    unit: str | None
    ucd: str | None
    datatype: str | None
    n_rows: int
    n_valid: int
    n_null: int
    min: float | None = None
    p25: float | None = None
    median: float | None = None
    p75: float | None = None
    max: float | None = None
    mean: float | None = None
    stddev: float | None = None


@dataclass
class TableSummary:
    """Row count plus per-column statistics for one table."""

    name: str
    n_rows_total: int
    n_rows_read: int
    truncated: bool
    columns: list[ColumnSummary] = field(default_factory=list)
    skipped_columns: list[str] = field(default_factory=list)
    error: str | None = None


def is_numeric_datatype(content: str | None, arraysize: str | None = None) -> bool:
    """True for scalar numeric VOTable datatypes.

    Arrays (arraysize other than None/'1') are rejected: a per-element summary
    is meaningless without knowing what the elements are.
    """
    if content not in NUMERIC_DATATYPES:
        return False
    if arraysize not in (None, "", "1"):
        return False
    return True


def is_identifier_column(ucd: str | None) -> bool:
    """True for key-like columns, per their UCD (meta.id, meta.id.cross, ...)."""
    if not ucd:
        return False
    first = ucd.split(";")[0].strip().lower()
    return any(
        first == prefix or first.startswith(prefix + ".")
        for prefix in IDENTIFIER_UCD_PREFIXES
    )


def _valid_floats(values: Any) -> np.ndarray:
    """Finite, unmasked values as a 1-D float array.

    Handles plain sequences, numpy arrays, numpy masked arrays and astropy
    Columns/MaskedColumns alike. NULLs arrive as either a mask or a NaN
    depending on datatype and VOTable serialization, so both are dropped.
    """
    arr = np.ma.masked_invalid(np.ma.asarray(values, dtype=float))
    return np.asarray(arr.compressed(), dtype=float)


def summarize_values(
    name: str,
    values: Any,
    *,
    unit: str | None = None,
    ucd: str | None = None,
    datatype: str | None = None,
) -> ColumnSummary:
    """Summarize one column's values. NULL/NaN are excluded from statistics."""
    n_rows = len(values)
    valid = _valid_floats(values)
    n_valid = int(valid.size)
    base = {
        "name": name,
        "unit": unit or None,
        "ucd": ucd or None,
        "datatype": datatype,
        "n_rows": n_rows,
        "n_valid": n_valid,
        "n_null": n_rows - n_valid,
    }
    if n_valid == 0:
        return ColumnSummary(**base)
    p25, median, p75 = (float(v) for v in np.percentile(valid, [25, 50, 75]))
    return ColumnSummary(
        **base,
        min=float(valid.min()),
        p25=p25,
        median=median,
        p75=p75,
        max=float(valid.max()),
        mean=float(valid.mean()),
        # Sample stddev; undefined for a single value.
        stddev=float(valid.std(ddof=1)) if n_valid > 1 else None,
    )


# ── report rendering (no network; unit-tested) ───────────────────────────────

def format_number(value: float | None, width: int = 0) -> str:
    """Format a statistic compactly, switching to exponent notation as needed."""
    if value is None:
        return "-".rjust(width)
    if value == 0:
        text = "0"
    elif math.isnan(value):
        text = "nan"
    elif 1e-4 <= abs(value) < 1e6:
        text = f"{value:.4g}"
    else:
        text = f"{value:.3e}"
    return text.rjust(width)


_STAT_COLUMNS = (
    ("min", "min"),
    ("p25", "25%"),
    ("median", "median"),
    ("p75", "75%"),
    ("max", "max"),
    ("mean", "mean"),
    ("stddev", "stddev"),
)


def format_text_report(
    tables: Sequence[TableSummary], *, service_url: str | None = None
) -> str:
    """Render summaries as a plain-text report."""
    lines: list[str] = []
    if service_url:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        lines += [f"BOBcat TAP numerical summary  ({service_url}, {stamp})", ""]

    for table in tables:
        if table.error:
            lines += [f"{table.name}: ERROR - {table.error}", ""]
            continue

        header = f"{table.name}  -  {table.n_rows_total} row(s)"
        if table.truncated:
            header += f", summarizing first {table.n_rows_read}"
        lines += [header, "-" * len(header)]

        if not table.columns:
            note = "no numeric columns"
            if table.skipped_columns:
                note += f" (skipped: {', '.join(table.skipped_columns)})"
            lines += [f"  {note}", ""]
            continue

        name_w = max(6, *(len(c.name) for c in table.columns))
        unit_w = max(4, *(len(c.unit or "") for c in table.columns))
        cells = [
            [format_number(getattr(c, attr)) for attr, _ in _STAT_COLUMNS]
            for c in table.columns
        ]
        stat_w = [
            max(len(label), *(len(row[i]) for row in cells))
            for i, (_, label) in enumerate(_STAT_COLUMNS)
        ]

        lines.append(
            "  "
            + "column".ljust(name_w)
            + "  " + "unit".ljust(unit_w)
            + "  " + "valid".rjust(5)
            + "  " + "null".rjust(5)
            + "".join("  " + label.rjust(w) for (_, label), w in zip(_STAT_COLUMNS, stat_w))
        )
        for col, row in zip(table.columns, cells):
            lines.append(
                "  "
                + col.name.ljust(name_w)
                + "  " + (col.unit or "").ljust(unit_w)
                + "  " + str(col.n_valid).rjust(5)
                + "  " + str(col.n_null).rjust(5)
                + "".join("  " + text.rjust(w) for text, w in zip(row, stat_w))
            )
        if table.skipped_columns:
            lines.append(f"  (non-numeric: {', '.join(table.skipped_columns)})")
        lines.append("")

    ok = [t for t in tables if not t.error]
    failed = [t for t in tables if t.error]
    lines.append(
        f"{len(ok)} table(s) summarized, "
        f"{sum(len(t.columns) for t in ok)} numeric column(s), "
        f"{sum(t.n_rows_total for t in ok)} row(s) total"
        + (f"; {len(failed)} table(s) failed" if failed else "")
    )
    return "\n".join(lines)


def summaries_to_dict(
    tables: Sequence[TableSummary], *, service_url: str | None = None
) -> dict[str, Any]:
    """JSON-serializable form of the report."""
    return {
        "service": service_url,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tables": [asdict(t) for t in tables],
    }


# ── TAP access ───────────────────────────────────────────────────────────────

def build_tap_url(base_url: str) -> str:
    """Turn a site base URL into the TAP endpoint nginx routes to DaCHS."""
    url = base_url.rstrip("/")
    return url if url.endswith("/tap") else f"{url}/tap"


def make_session(retries: int = DEFAULT_RETRIES):
    """An HTTP session that retries throttled/transient TAP responses."""
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry

    retry = Retry(
        total=retries,
        # Status retries are the point (429); a refused connection means the
        # stack is down, so fail fast there instead of backing off five times.
        connect=min(1, retries),
        status=retries,
        backoff_factor=RETRY_BACKOFF,
        status_forcelist=RETRY_STATUSES,
        allowed_methods=frozenset({"GET", "HEAD", "POST"}),
        # Honour nginx's Retry-After when it sends one.
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def connect(tap_url: str, *, retries: int = DEFAULT_RETRIES):
    """Create a pyvo TAPService (imported lazily so --help works without pyvo)."""
    from pyvo.dal import TAPService

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return TAPService(tap_url, session=make_session(retries))


def require_safe_name(name: str, *, kind: str = "table") -> str:
    """Return `name` if it is a plain (dotted) identifier, else raise."""
    if not SAFE_IDENTIFIER.match(name or ""):
        raise ValueError(f"unsafe {kind} name: {name!r}")
    return name


def _text(value: Any) -> str | None:
    """A TAP_SCHEMA cell as a plain string, with NULL and '' both becoming None."""
    if value is None or value is np.ma.masked:
        return None
    text = str(value).strip()
    return text or None


def discover_tables(service, schema: str = DEFAULT_SCHEMA) -> list[str]:
    """Names of the service's tables in `schema`, from TAP_SCHEMA.

    TAP_SCHEMA rather than pyvo's VOSI /tables helper on purpose: this is one
    ADQL query through our retrying session, where the VOSI path issues a
    separate HTTP request per table through a session pyvo builds itself
    (pyvo 1.9 doesn't pass ours down to VOSITables), which the rate limiter on
    /tap is quick to reject.
    """
    require_safe_name(schema, kind="schema")
    rows = service.run_sync(
        "SELECT table_name FROM tap_schema.tables "
        f"WHERE schema_name = '{schema}' ORDER BY table_name"
    ).to_table()
    return [str(name) for name in rows["table_name"]]


def discover_columns(service, table_name: str) -> list[ColumnMeta]:
    """Declared metadata for one table's columns, in resource-descriptor order."""
    require_safe_name(table_name)
    rows = service.run_sync(
        'SELECT column_name, datatype, arraysize, unit, ucd '
        "FROM tap_schema.columns "
        f"WHERE table_name = '{table_name}' ORDER BY column_index"
    ).to_table()
    if not len(rows):
        raise LookupError(f"no such table in TAP_SCHEMA: {table_name}")
    return [
        ColumnMeta(
            name=str(row["column_name"]),
            datatype=_text(row["datatype"]),
            arraysize=_text(row["arraysize"]),
            unit=_text(row["unit"]),
            ucd=_text(row["ucd"]),
        )
        for row in rows
    ]


def select_columns(
    columns: Sequence[ColumnMeta], include_ids: bool = False
) -> tuple[list[ColumnMeta], list[str]]:
    """Split a table's columns into (numeric to summarize, skipped names)."""
    numeric, skipped = [], []
    for col in columns:
        if not is_numeric_datatype(col.datatype, col.arraysize):
            skipped.append(col.name)
        elif not include_ids and is_identifier_column(col.ucd):
            skipped.append(col.name)
        else:
            numeric.append(col)
    return numeric, skipped


def count_rows(service, table_name: str) -> int:
    """Total rows in the table, via ADQL COUNT(*)."""
    require_safe_name(table_name)
    result = service.run_sync(f'SELECT COUNT(*) AS n FROM {table_name}').to_table()
    return int(result["n"][0])


def fetch_columns(service, table_name: str, column_names: Iterable[str], max_rows: int):
    """Fetch the named columns as an astropy Table, at most `max_rows` rows.

    Identifiers are double-quoted: several real column names here ('value') are
    ADQL reserved words and DaCHS rejects them bare.
    """
    require_safe_name(table_name)
    select_list = ", ".join(
        f'"{require_safe_name(name, kind="column")}"' for name in column_names
    )
    query = f"SELECT TOP {int(max_rows)} {select_list} FROM {table_name}"
    return service.run_sync(query).to_table()


def summarize_table(
    service, table_name: str, *, include_ids: bool = False, max_rows: int = DEFAULT_MAX_ROWS
) -> TableSummary:
    """Row count plus per-numeric-column statistics for one TAP table."""
    numeric, skipped = select_columns(
        discover_columns(service, table_name), include_ids=include_ids
    )
    n_rows_total = count_rows(service, table_name)

    if not numeric:
        return TableSummary(
            name=table_name,
            n_rows_total=n_rows_total,
            n_rows_read=0,
            truncated=False,
            skipped_columns=skipped,
        )

    data = fetch_columns(service, table_name, (c.name for c in numeric), max_rows)
    n_read = len(data)
    return TableSummary(
        name=table_name,
        n_rows_total=n_rows_total,
        n_rows_read=n_read,
        truncated=n_read < n_rows_total,
        skipped_columns=skipped,
        columns=[
            summarize_values(
                col.name,
                data[col.name],
                unit=col.unit,
                ucd=col.ucd,
                datatype=col.datatype,
            )
            for col in numeric
        ],
    )


def summarize_service(
    service,
    table_names: Sequence[str],
    *,
    include_ids: bool = False,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> list[TableSummary]:
    """Summarize each table, recording per-table failures instead of aborting."""
    summaries = []
    for name in table_names:
        try:
            summaries.append(
                summarize_table(service, name, include_ids=include_ids, max_rows=max_rows)
            )
        except Exception as exc:  # noqa: BLE001 - one bad table shouldn't kill the run
            summaries.append(
                TableSummary(
                    name=name,
                    n_rows_total=0,
                    n_rows_read=0,
                    truncated=False,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
    return summaries


# ── CLI ──────────────────────────────────────────────────────────────────────

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize the numerical contents of the BOBcat catalog over IVOA TAP.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("BOBCAT_BASE_URL", "http://localhost"),
        help="site base URL (or the TAP endpoint itself); env: BOBCAT_BASE_URL",
    )
    parser.add_argument(
        "--schema", default=DEFAULT_SCHEMA, help="TAP schema to discover tables in"
    )
    parser.add_argument(
        "--table",
        action="append",
        dest="tables",
        metavar="NAME",
        help="summarize only this table (repeatable); schema prefix optional",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=DEFAULT_MAX_ROWS,
        help="cap on rows fetched per table",
    )
    parser.add_argument(
        "--include-ids",
        action="store_true",
        help="also summarize identifier columns (primary/foreign keys)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help="retries per request on HTTP 429/5xx (the TAP endpoint is rate-limited)",
    )
    parser.add_argument(
        "--json",
        nargs="?",
        const="-",
        metavar="FILE",
        help="emit JSON instead of text ('-' or no value: stdout)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.max_rows < 1:
        print("--max-rows must be at least 1", file=sys.stderr)
        return 2

    tap_url = build_tap_url(args.url)
    try:
        service = connect(tap_url, retries=max(0, args.retries))
        if args.tables:
            table_names = [
                t if "." in t else f"{args.schema}.{t}" for t in args.tables
            ]
        else:
            table_names = discover_tables(service, args.schema)
    except ImportError:
        print("pyvo is required: python3 -m pip install pyvo", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - connection/metadata failure
        print(f"could not reach TAP service at {tap_url}: {exc}", file=sys.stderr)
        return 1

    if not table_names:
        print(f"no tables found in schema '{args.schema}' at {tap_url}", file=sys.stderr)
        return 1

    summaries = summarize_service(
        service, table_names, include_ids=args.include_ids, max_rows=args.max_rows
    )

    if args.json:
        payload = json.dumps(
            summaries_to_dict(summaries, service_url=tap_url), indent=2
        )
        if args.json == "-":
            print(payload)
        else:
            with open(args.json, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            print(f"wrote {args.json}", file=sys.stderr)
    else:
        print(format_text_report(summaries, service_url=tap_url))

    return 2 if any(t.error for t in summaries) else 0


if __name__ == "__main__":
    sys.exit(main())
