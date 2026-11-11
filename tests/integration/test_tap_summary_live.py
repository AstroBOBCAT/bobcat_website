"""Integration tests for scripts/tap_summary.py against the live TAP service.

Needs the stack up (`docker compose up`) — opt in with `-m network`, same
convention as the other tests in this directory. Base URL defaults to
http://localhost; override with BOBCAT_BASE_URL.

These check the parts the unit tests can't: that table/column discovery works
against DaCHS's real VOSI metadata, that the generated ADQL is accepted, and
that the statistics agree with what the service computes server-side.
"""
import json
import os

import pytest

pytest.importorskip("pyvo")

from tap_summary import (  # noqa: E402
    build_tap_url,
    connect,
    discover_columns,
    discover_tables,
    main,
    summarize_service,
    summarize_table,
)

BASE_URL = os.environ.get("BOBCAT_BASE_URL", "http://localhost").rstrip("/")
TAP_URL = build_tap_url(BASE_URL)

# Views exposed by dachs/inputs/bobcat/q.rd.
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


def test_discover_tables_finds_every_bobcat_view(service):
    assert sorted(discover_tables(service)) == sorted(EXPECTED_TABLES)


def test_discover_tables_excludes_the_tap_schema(service):
    # tap_schema.* is DaCHS's own metadata, not catalog content.
    assert not any(t.startswith("tap_schema.") for t in discover_tables(service))


def test_discover_columns_reports_declared_types_units_and_ucds(service):
    columns = {c.name: c for c in discover_columns(service, "bobcat.candidate")}
    assert columns["jra"].datatype == "double"
    assert columns["jra"].unit == "deg"
    assert columns["jra"].ucd == "pos.eq.ra;meta.main"
    # Variable-length text: arraysize '*' and no unit.
    assert columns["name"].datatype == "char"
    assert columns["name"].arraysize == "*"
    assert columns["name"].unit is None


def test_discover_columns_rejects_an_unknown_table(service):
    with pytest.raises(LookupError):
        discover_columns(service, "bobcat.not_a_table")


def test_candidate_summary_covers_the_expected_numeric_columns(service):
    summary = summarize_table(service, "bobcat.candidate")
    assert summary.n_rows_total > 0
    # 'name' is text and 'created_at' a timestamp; both are reported as skipped.
    assert [c.name for c in summary.columns] == [
        "jra", "jdec", "redshift", "lum_dist", "rating",
    ]
    assert "name" in summary.skipped_columns
    assert "created_at" in summary.skipped_columns


def test_units_come_through_from_the_resource_descriptor(service):
    columns = {c.name: c for c in summarize_table(service, "bobcat.binary_model").columns}
    # q.rd declares masses in log10 solar masses; the report must say so.
    assert columns["mtot"].unit == "log(Msun)"
    assert columns["orb_period"].unit == "yr"


def test_coordinate_ranges_are_physically_sane(service):
    columns = {c.name: c for c in summarize_table(service, "bobcat.candidate").columns}
    ra, dec = columns["jra"], columns["jdec"]
    assert ra.n_valid > 0 and dec.n_valid > 0
    assert 0.0 <= ra.min <= ra.max <= 360.0
    assert -90.0 <= dec.min <= dec.max <= 90.0


def test_valid_and_null_counts_add_up_to_the_rows_read(service):
    summary = summarize_table(service, "bobcat.binary_model")
    assert summary.columns
    for column in summary.columns:
        assert column.n_rows == summary.n_rows_read
        assert column.n_valid + column.n_null == summary.n_rows_read


def test_statistics_agree_with_server_side_aggregates(service):
    """Cross-check our numpy statistics against ADQL's own aggregates."""
    summary = summarize_table(service, "bobcat.candidate")
    jra = next(c for c in summary.columns if c.name == "jra")
    row = service.run_sync(
        'SELECT MIN("jra") AS lo, MAX("jra") AS hi, AVG("jra") AS mean_jra, '
        'COUNT("jra") AS n FROM bobcat.candidate'
    ).to_table()[0]
    assert jra.n_valid == int(row["n"])
    assert jra.min == pytest.approx(float(row["lo"]))
    assert jra.max == pytest.approx(float(row["hi"]))
    assert jra.mean == pytest.approx(float(row["mean_jra"]), rel=1e-9)


def test_reserved_word_column_names_are_queried_successfully(service):
    # bobcat.obs_period.value: 'VALUE' is an ADQL reserved word, so the
    # generated select list has to quote identifiers or DaCHS rejects it.
    summary = summarize_table(service, "bobcat.obs_period")
    assert "value" in [c.name for c in summary.columns]
    assert summary.error is None


def test_identifier_columns_are_excluded_by_default_and_opt_in(service):
    without = summarize_table(service, "bobcat.model_evidence")
    assert without.columns == []
    assert "binary_model_id" in without.skipped_columns

    with_ids = summarize_table(service, "bobcat.model_evidence", include_ids=True)
    assert [c.name for c in with_ids.columns] == [
        "model_evidence_id", "binary_model_id", "subcategory_id",
    ]


def test_max_rows_truncates_and_says_so(service):
    summary = summarize_table(service, "bobcat.candidate", max_rows=3)
    assert summary.n_rows_read == 3
    assert summary.truncated is True
    assert summary.n_rows_total > 3
    assert all(c.n_rows == 3 for c in summary.columns)


def test_a_bad_table_name_is_reported_without_aborting_the_run(service):
    summaries = summarize_service(service, ["bobcat.candidate", "bobcat.not_a_table"])
    assert summaries[0].error is None and summaries[0].columns
    assert summaries[1].error is not None


def test_cli_text_report_covers_every_table(capsys):
    assert main(["--url", BASE_URL]) == 0
    out = capsys.readouterr().out
    for table in EXPECTED_TABLES:
        assert table in out
    assert "table(s) summarized" in out


def test_cli_json_output_is_valid_and_complete(capsys):
    assert main(["--url", BASE_URL, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["service"] == TAP_URL
    assert sorted(t["name"] for t in payload["tables"]) == sorted(EXPECTED_TABLES)
    candidate = next(t for t in payload["tables"] if t["name"] == "bobcat.candidate")
    jra = next(c for c in candidate["columns"] if c["name"] == "jra")
    assert jra["unit"] == "deg"
    assert jra["n_valid"] > 0


def test_cli_json_output_can_be_written_to_a_file(tmp_path, capsys):
    out_file = tmp_path / "summary.json"
    assert main(["--url", BASE_URL, "--table", "obs_period", "--json", str(out_file)]) == 0
    payload = json.loads(out_file.read_text())
    assert [t["name"] for t in payload["tables"]] == ["bobcat.obs_period"]


def test_cli_exits_nonzero_when_a_table_fails(capsys):
    assert main(["--url", BASE_URL, "--table", "not_a_table"]) == 2
    assert "ERROR" in capsys.readouterr().out
