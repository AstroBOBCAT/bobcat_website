"""Integration tests for scripts/tap_summary_astropy.py against the live service.

Needs the stack up (`docker compose up`) — opt in with `-m network`. Base URL
defaults to http://localhost; override with BOBCAT_BASE_URL.

The point of these is equivalence: the astropy transport must produce the same
numbers and the same report as the pyvo one in
tests/integration/test_tap_summary_live.py, and must surface the service's own
error messages rather than the bare HTTP status astropy's Table.read gives.
"""
import json
import os

import pytest

pytest.importorskip("pyvo")  # the comparison tests need the pyvo script too

import tap_summary  # noqa: E402
import tap_summary_astropy  # noqa: E402
from tap_summary_astropy import (  # noqa: E402
    TAPError,
    build_tap_url,
    connect,
    discover_columns,
    discover_tables,
    summarize_service,
    summarize_table,
)

BASE_URL = os.environ.get("BOBCAT_BASE_URL", "http://localhost").rstrip("/")
TAP_URL = build_tap_url(BASE_URL)

EXPECTED_TABLES = [
    "bobcat.candidate",
    "bobcat.bib",
    "bobcat.binary_model",
    "bobcat.obs_period",
    "bobcat.binary_model_error",
    "bobcat.evidence_subcategory",
    "bobcat.model_evidence",
]

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def service():
    return connect(TAP_URL)


@pytest.fixture(scope="module")
def pyvo_service():
    return tap_summary.connect(TAP_URL)


# ── the astropy transport on its own ─────────────────────────────────────────

def test_run_sync_returns_an_astropy_table(service):
    table = service.run_sync('SELECT TOP 5 "jra", "jdec" FROM bobcat.candidate').to_table()
    assert table.colnames == ["jra", "jdec"]
    assert len(table) == 5


def test_discovery_works_through_the_astropy_transport(service):
    assert sorted(discover_tables(service)) == sorted(EXPECTED_TABLES)


def test_declared_metadata_comes_through(service):
    columns = {c.name: c for c in discover_columns(service, "bobcat.binary_model")}
    assert columns["mtot"].datatype == "double"
    assert columns["mtot"].unit == "log(Msun)"
    assert columns["mtot"].ucd == "phys.mass"
    assert columns["binary_model_id"].ucd == "meta.id;meta.main"


def test_null_values_arrive_masked_and_are_counted(service):
    # bobcat.candidate.rating is entirely NULL in the catalog.
    columns = {c.name: c for c in summarize_table(service, "bobcat.candidate").columns}
    rating = columns["rating"]
    assert rating.n_valid == 0
    assert rating.n_null == rating.n_rows > 0
    assert rating.mean is None


def test_reserved_word_columns_are_quoted_in_the_generated_adql(service):
    # 'value' is an ADQL reserved word; DaCHS answers 500 if it is not quoted.
    summary = summarize_table(service, "bobcat.obs_period")
    assert "value" in [c.name for c in summary.columns]
    assert summary.error is None


def test_max_rows_truncates_and_says_so(service):
    summary = summarize_table(service, "bobcat.candidate", max_rows=3)
    assert summary.n_rows_read == 3
    assert summary.truncated is True


def test_identifier_columns_are_excluded_by_default_and_opt_in(service):
    assert summarize_table(service, "bobcat.model_evidence").columns == []
    with_ids = summarize_table(service, "bobcat.model_evidence", include_ids=True)
    assert [c.name for c in with_ids.columns] == [
        "model_evidence_id", "binary_model_id", "subcategory_id",
    ]


# ── error reporting (the reason the bytes are fetched by hand) ────────────────

def test_the_services_own_adql_diagnostic_is_reported(service):
    """A bad query must yield DaCHS's message, not just 'HTTP Error 500'."""
    with pytest.raises(TAPError) as excinfo:
        # Unquoted reserved word: the service explains exactly what it rejected.
        service.run_sync("SELECT TOP 2 value FROM bobcat.obs_period")
    message = str(excinfo.value)
    assert "Could not parse your query" in message
    assert "500" not in message


def test_table_read_would_have_lost_that_diagnostic():
    """Pin the astropy limitation this script exists to work around."""
    import urllib.parse

    from astropy.table import Table

    url = f"{TAP_URL}/sync?" + urllib.parse.urlencode(
        {
            "REQUEST": "doQuery",
            "LANG": "ADQL",
            "FORMAT": "votable",
            "QUERY": "SELECT TOP 2 value FROM bobcat.obs_period",
        }
    )
    with pytest.raises(Exception) as excinfo:
        Table.read(url, format="votable")
    # All astropy reports is the status code; the VOTable body with the real
    # message is discarded. If this ever starts carrying the diagnostic, the
    # hand-rolled fetch in _request() can be reconsidered.
    assert "500" in str(excinfo.value)
    assert "Could not parse your query" not in str(excinfo.value)


def test_overflow_is_detected_on_a_live_truncated_query(service):
    result = service.run_sync('SELECT "jra" FROM bobcat.candidate', maxrec=2)
    assert result.overflowed is True
    assert len(result.to_table()) == 2


def test_a_bad_table_is_reported_without_aborting_the_run(service):
    summaries = summarize_service(service, ["bobcat.candidate", "bobcat.not_a_table"])
    assert summaries[0].error is None and summaries[0].columns
    assert summaries[1].error is not None


# ── equivalence with the pyvo implementation ─────────────────────────────────

def test_discovery_agrees_with_pyvo(service, pyvo_service):
    assert discover_tables(service) == tap_summary.discover_tables(pyvo_service)


def test_column_metadata_agrees_with_pyvo(service, pyvo_service):
    for table in EXPECTED_TABLES:
        assert discover_columns(service, table) == tap_summary.discover_columns(
            pyvo_service, table
        ), table


def test_statistics_agree_with_pyvo_for_every_table(service, pyvo_service):
    for table in EXPECTED_TABLES:
        mine = summarize_table(service, table)
        theirs = tap_summary.summarize_table(pyvo_service, table)
        assert mine == theirs, table


def test_text_reports_are_identical(capsys):
    assert tap_summary_astropy.main(["--url", BASE_URL]) == 0
    astropy_report = capsys.readouterr().out
    assert tap_summary.main(["--url", BASE_URL]) == 0
    pyvo_report = capsys.readouterr().out
    # Everything but the generation timestamp on the first line.
    assert astropy_report.split("\n")[1:] == pyvo_report.split("\n")[1:]


def test_json_payloads_are_identical(capsys):
    assert tap_summary_astropy.main(["--url", BASE_URL, "--json"]) == 0
    mine = json.loads(capsys.readouterr().out)
    assert tap_summary.main(["--url", BASE_URL, "--json"]) == 0
    theirs = json.loads(capsys.readouterr().out)
    for payload in (mine, theirs):
        payload.pop("generated_utc")
    assert mine == theirs


def test_cli_exits_nonzero_when_a_table_fails(capsys):
    assert tap_summary_astropy.main(["--url", BASE_URL, "--table", "not_a_table"]) == 2
    assert "ERROR" in capsys.readouterr().out
