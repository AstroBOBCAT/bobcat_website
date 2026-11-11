#!/usr/bin/env python3
"""Summarize the numerical contents of the BOBcat catalog over IVOA TAP,
using astropy instead of pyvo for the query layer.

A replica of tap_summary.py: same discovery rules, same statistics, same
report. The only difference is how it talks to the service -- here the TAP
protocol is driven directly with `urllib` + `astropy.io.votable`, where
tap_summary.py hands that job to pyvo. Run either and diff the output:

    python3 scripts/tap_summary.py          > a.txt
    python3 scripts/tap_summary_astropy.py  > b.txt   # identical but timestamp

The statistics, column classification and report rendering are imported from
tap_summary rather than copied -- they contain no network code, so there is
nothing astropy-specific to re-do there and a second copy would only drift.
What is genuinely different, and what this file is, is everything below
"TAP over astropy": HTTP, VOTable parsing, QUERY_STATUS handling and retries.

ERRORS ENCOUNTERED WRITING THIS (details at each workaround below)
  1. astropy has no TAP client at all. `astropy.io.votable` parses the
     responses and `astropy.table.Table` holds them, but request building,
     QUERY_STATUS checking and overflow detection have to be written by hand.
     (astroquery.utils.tap.TapPlus does cover this, but astroquery is a
     separate package from astropy.)
  2. `Table.read(<tap url>, format="votable")` works for successful queries
     but throws the error body away on failure -- see _request().
  3. `get_first_table()` raises a bare IndexError on an error document -- see
     _check_query_status().
  4. QUERY_STATUS is reported *twice* on a truncated query -- see
     _find_query_status().
  5. HTTP 429 from the rate limiter needs hand-rolled backoff -- see _request().
  6. astropy does not recognize this catalog's log(Msun) unit -- see
     to_table().
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from dataclasses import dataclass
from typing import Any, Sequence

from astropy.io.votable import parse as parse_votable
from astropy.table import Table

# The network-free half of the pyvo implementation, reused verbatim.
from tap_summary import (  # noqa: F401 - re-exported for tests and symmetry
    DEFAULT_MAX_ROWS,
    DEFAULT_RETRIES,
    DEFAULT_SCHEMA,
    RETRY_BACKOFF,
    RETRY_STATUSES,
    ColumnMeta,
    ColumnSummary,
    TableSummary,
    build_tap_url,
    count_rows,
    discover_columns,
    discover_tables,
    fetch_columns,
    format_text_report,
    is_identifier_column,
    is_numeric_datatype,
    require_safe_name,
    select_columns,
    summaries_to_dict,
    summarize_service,
    summarize_table,
    summarize_values,
)

DEFAULT_TIMEOUT = 300  # seconds; matches nginx's proxy_read_timeout for /tap

# astropy's VOTable reader is pedantic about DaCHS's (valid) documents on some
# versions; same filters as tap_summary.py and the integration tests.
warnings.filterwarnings("ignore", category=Warning, module=r"astropy\.io\.votable\..*")


class TAPError(RuntimeError):
    """A TAP request failed, or the service reported an ADQL error."""


# ── TAP over astropy ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class VOTableResult:
    """A parsed TAP response.

    Exposes `.to_table()` so the summarizing code in tap_summary.py -- written
    against pyvo's result object -- works unchanged against this transport.
    """

    votable: Any
    overflowed: bool = False

    def to_table(self) -> Table:
        """The first TABLE of the response as an `astropy.table.Table`.

        ERROR 6: astropy parses this catalog's mass unit, log(Msun), into a
        UnrecognizedUnit rather than a real one (q.rd declares log10 solar
        masses, which is not an IVOA/FITS unit string). It round-trips as a
        string, which is all the report needs, so this is left alone -- but it
        means the values must never be fed to astropy's unit arithmetic.
        Nothing here does; the statistics run on the bare numbers.
        """
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            # use_names_over_ids: DaCHS sets both name and ID on each FIELD;
            # the name is the real column name and the one the report expects.
            return self.votable.get_first_table().to_table(use_names_over_ids=True)


class AstropyTAPService:
    """Minimal TAP client: ADQL in, `astropy.table.Table` out.

    Deliberately shaped like the slice of `pyvo.dal.TAPService` that
    tap_summary.py uses -- a `run_sync()` returning something with
    `.to_table()` -- so the two implementations share everything above the
    protocol.
    """

    def __init__(
        self,
        tap_url: str,
        *,
        retries: int = DEFAULT_RETRIES,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.baseurl = tap_url.rstrip("/")
        self.retries = max(0, retries)
        self.timeout = timeout

    # ── HTTP ─────────────────────────────────────────────────────────────

    def _request(self, params: dict[str, str]) -> bytes:
        """POST a TAP request and return the raw response body.

        ERROR 2: the obvious astropy one-liner,

            Table.read(f"{tap_url}/sync?REQUEST=doQuery&LANG=ADQL&QUERY=...",
                       format="votable")

        does work for queries that succeed, but it is unusable for a tool that
        has to report failures: DaCHS answers a bad query with HTTP 500 whose
        *body* is a VOTable carrying the real diagnostic, and astropy's URL
        reader raises `HTTPError: HTTP Error 500: Internal Server Error` and
        discards that body. A malformed-ADQL run reported only "500" instead
        of "Could not parse your query: Expected select list, found 'v' (at
        char 13)". So the bytes are fetched here and parsed below, which keeps
        the error documents. (It also allows POST, which astropy's reader
        cannot do and which a long ADQL query needs.)

        ERROR 5: /tap is rate-limited by nginx to 10 r/s, burst 20, answering
        429 (nginx.conf sets limit_req_status). Summarizing every table is a
        burst of small queries: measured 20 rejections out of 60 rapid
        requests. urllib has no retry of its own and nginx sends no
        Retry-After header, so throttled and transient-5xx responses are
        retried here with exponential backoff -- the same policy pyvo gets
        from the urllib3 Retry adapter in tap_summary.make_session().
        """
        data = urllib.parse.urlencode(params).encode("utf-8")
        url = f"{self.baseurl}/sync"
        last_error: str | None = None

        for attempt in range(self.retries + 1):
            request = urllib.request.Request(
                url, data=data, headers={"Accept": "application/x-votable+xml"}
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                body = exc.read()
                # A 500 here is usually an ADQL error with a parseable body,
                # not a transient fault; hand it on to be parsed for the real
                # message. Only the throttle/transient codes are retried.
                if exc.code not in RETRY_STATUSES or exc.code == 500:
                    return body
                last_error = f"HTTP {exc.code}"
            except urllib.error.URLError as exc:
                # Connection refused means the stack is down: fail fast rather
                # than backing off through every attempt.
                raise TAPError(f"could not reach {url}: {exc.reason}") from exc

            if attempt < self.retries:
                time.sleep(RETRY_BACKOFF * (2**attempt))

        raise TAPError(f"{url} kept failing after {self.retries} retries ({last_error})")

    # ── VOTable ──────────────────────────────────────────────────────────

    @staticmethod
    def _find_query_status(votable) -> list[tuple[str, str]]:
        """Every QUERY_STATUS INFO in the response, as (value, message) pairs.

        ERROR 4: a truncated query reports QUERY_STATUS *twice* -- 'OK' in the
        leading INFOs and 'OVERFLOW' in a trailing one, which is what the TAP
        standard prescribes and what DaCHS does (verified with MAXREC=2). Code
        that stops at the first match silently misses the overflow, so all of
        them are collected and the caller decides.
        """
        statuses = []
        for resource in votable.resources:
            for info in resource.infos:
                if info.name == "QUERY_STATUS":
                    statuses.append((info.value or "", info.content or ""))
        return statuses

    def _check_query_status(self, votable) -> bool:
        """Raise on a reported ADQL error; return True if results were cut off.

        ERROR 3: an error response is a valid VOTable with no TABLE in it, so
        reaching for the data first gives `IndexError: No table found in
        VOTABLE file.` -- which says nothing about what was wrong with the
        query. QUERY_STATUS is therefore checked before the table is touched.
        """
        statuses = self._find_query_status(votable)
        for value, message in statuses:
            if value.upper() == "ERROR":
                raise TAPError(message.strip() or "service reported QUERY_STATUS=ERROR")
        if not statuses:
            raise TAPError("malformed TAP response: no QUERY_STATUS reported")
        return any(value.upper() == "OVERFLOW" for value, _ in statuses)

    def run_sync(self, query: str, *, maxrec: int | None = None) -> VOTableResult:
        """Run an ADQL query synchronously and return the parsed response."""
        params = {
            "REQUEST": "doQuery",
            "LANG": "ADQL",
            "FORMAT": "votable",
            "QUERY": query,
        }
        if maxrec is not None:
            params["MAXREC"] = str(int(maxrec))

        body = self._request(params)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                votable = parse_votable(io.BytesIO(body))
        except Exception as exc:  # noqa: BLE001 - non-VOTable body (e.g. an
            # nginx error page) would otherwise surface as an XML parse error
            # with no hint of what was actually returned.
            raise TAPError(
                f"could not parse the service response as VOTable: {exc}"
            ) from exc

        overflowed = self._check_query_status(votable)
        return VOTableResult(votable=votable, overflowed=overflowed)


def connect(
    tap_url: str, *, retries: int = DEFAULT_RETRIES, timeout: int = DEFAULT_TIMEOUT
) -> AstropyTAPService:
    """Create the astropy-backed TAP client (mirrors tap_summary.connect)."""
    return AstropyTAPService(tap_url, retries=retries, timeout=timeout)


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """This script's own parser: tap_summary.py's options plus --timeout."""
    import os

    parser = argparse.ArgumentParser(
        description=(
            "Summarize the numerical contents of the BOBcat catalog over IVOA "
            "TAP, querying with astropy (urllib + astropy.io.votable) instead "
            "of pyvo."
        ),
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
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help="per-request timeout in seconds",
    )
    parser.add_argument(
        "--json",
        nargs="?",
        const="-",
        metavar="FILE",
        help="emit JSON instead of text ('-' or no value: stdout)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_rows < 1:
        print("--max-rows must be at least 1", file=sys.stderr)
        return 2

    tap_url = build_tap_url(args.url)
    service = connect(tap_url, retries=max(0, args.retries), timeout=args.timeout)

    try:
        if args.tables:
            table_names = [t if "." in t else f"{args.schema}.{t}" for t in args.tables]
        else:
            table_names = discover_tables(service, args.schema)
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
        payload = json.dumps(summaries_to_dict(summaries, service_url=tap_url), indent=2)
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
