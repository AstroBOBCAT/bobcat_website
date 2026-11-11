"""Unit tests for the pure logic in scripts/tap_summary.py.

No network and no stack: the statistics, column classification and report
rendering are all plain functions over in-memory values. The live-service side
is covered by tests/integration/test_tap_summary.py.
"""
import json

import numpy as np
import pytest

from tap_summary import (
    ColumnMeta,
    ColumnSummary,
    TableSummary,
    build_tap_url,
    format_number,
    format_text_report,
    is_identifier_column,
    is_numeric_datatype,
    main,
    parse_args,
    require_safe_name,
    select_columns,
    summaries_to_dict,
    summarize_values,
)


# ── datatype / UCD classification ────────────────────────────────────────────

@pytest.mark.parametrize(
    "content", ["short", "int", "long", "float", "double", "unsignedByte"]
)
def test_scalar_numeric_datatypes_are_numeric(content):
    assert is_numeric_datatype(content, "1")


@pytest.mark.parametrize("content", ["char", "unicodeChar", "boolean", None])
def test_non_numeric_datatypes_are_rejected(content):
    assert not is_numeric_datatype(content, "1")


def test_arraysize_none_or_one_counts_as_scalar():
    assert is_numeric_datatype("double", None)
    assert is_numeric_datatype("double", "1")
    assert is_numeric_datatype("double", "")


def test_array_valued_numeric_column_is_rejected():
    # A per-element mean of an array column is meaningless without context.
    assert not is_numeric_datatype("double", "*")
    assert not is_numeric_datatype("double", "3")


@pytest.mark.parametrize("ucd", ["meta.id", "meta.id;meta.main", "meta.id.cross"])
def test_identifier_ucds_are_detected(ucd):
    assert is_identifier_column(ucd)


@pytest.mark.parametrize(
    "ucd", ["phys.mass", "pos.eq.ra;meta.main", "stat.error;stat.max", "", None]
)
def test_non_identifier_ucds_are_not_detected(ucd):
    assert not is_identifier_column(ucd)


def test_identifier_detection_only_looks_at_the_primary_word():
    # 'meta.main' qualifies an identifier; on its own it marks the main
    # positional/physical column, which we do want summarized.
    assert not is_identifier_column("meta.main")


# ── summarize_values ─────────────────────────────────────────────────────────

def test_summarize_values_computes_expected_statistics():
    s = summarize_values("x", [1.0, 2.0, 3.0, 4.0], unit="deg", ucd="phys.mass",
                         datatype="double")
    assert (s.name, s.unit, s.ucd, s.datatype) == ("x", "deg", "phys.mass", "double")
    assert (s.n_rows, s.n_valid, s.n_null) == (4, 4, 0)
    assert (s.min, s.median, s.max, s.mean) == (1.0, 2.5, 4.0, 2.5)
    assert s.p25 == pytest.approx(1.75)
    assert s.p75 == pytest.approx(3.25)
    # Sample standard deviation (ddof=1), not the population one (1.118).
    assert s.stddev == pytest.approx(1.2909944, rel=1e-6)


def test_masked_values_are_excluded_and_counted_as_null():
    values = np.ma.masked_array([1.0, 2.0, 99.0], mask=[False, False, True])
    s = summarize_values("x", values)
    assert (s.n_rows, s.n_valid, s.n_null) == (3, 2, 1)
    assert (s.min, s.max, s.mean) == (1.0, 2.0, 1.5)


def test_nan_and_inf_are_treated_as_null():
    s = summarize_values("x", [1.0, float("nan"), float("inf"), 3.0])
    assert (s.n_valid, s.n_null) == (2, 2)
    assert (s.min, s.max) == (1.0, 3.0)


def test_all_null_column_reports_no_statistics():
    # Real case: bobcat.bib.year is entirely NULL in the dev database.
    s = summarize_values("year", np.ma.masked_array([0, 0], mask=[True, True]))
    assert (s.n_rows, s.n_valid, s.n_null) == (2, 0, 2)
    assert s.min is s.max is s.mean is s.median is s.stddev is None


def test_empty_column_reports_no_statistics():
    s = summarize_values("x", [])
    assert (s.n_rows, s.n_valid, s.n_null) == (0, 0, 0)
    assert s.mean is None


def test_single_value_has_stats_but_no_stddev():
    s = summarize_values("x", [7.0])
    assert (s.min, s.median, s.max, s.mean) == (7.0, 7.0, 7.0, 7.0)
    assert s.stddev is None


def test_integer_column_is_summarized_as_float():
    s = summarize_values("n", [1, 2, 3], datatype="long")
    assert s.mean == pytest.approx(2.0)
    assert isinstance(s.mean, float)


# ── select_columns ───────────────────────────────────────────────────────────

def _binary_model_like():
    # Mirrors the real shape of bobcat.binary_model in dachs/inputs/bobcat/q.rd.
    return [
        ColumnMeta("binary_model_id", "long", "", None, "meta.id;meta.main"),
        ColumnMeta("candidate_id", "char", "*", None, "meta.id.cross"),
        ColumnMeta("mtot", "double", "", "log(Msun)", "phys.mass"),
        ColumnMeta("summary", "char", "*", None, "meta.note"),
    ]


def test_select_columns_keeps_numeric_and_skips_text_and_ids():
    numeric, skipped = select_columns(_binary_model_like())
    assert [c.name for c in numeric] == ["mtot"]
    assert skipped == ["binary_model_id", "candidate_id", "summary"]


def test_select_columns_include_ids_keeps_numeric_keys_only():
    numeric, skipped = select_columns(_binary_model_like(), include_ids=True)
    # The text foreign key stays skipped - it is not numeric regardless.
    assert [c.name for c in numeric] == ["binary_model_id", "mtot"]
    assert skipped == ["candidate_id", "summary"]


def test_select_columns_preserves_declared_column_order():
    columns = [
        ColumnMeta("b", "double"), ColumnMeta("a", "double"), ColumnMeta("c", "double"),
    ]
    numeric, _ = select_columns(columns)
    assert [c.name for c in numeric] == ["b", "a", "c"]


def test_select_columns_on_an_all_text_table():
    columns = [ColumnMeta("category", "char", "*"), ColumnMeta("name", "char", "*")]
    numeric, skipped = select_columns(columns)
    assert numeric == []
    assert skipped == ["category", "name"]


# ── identifier whitelisting ──────────────────────────────────────────────────

@pytest.mark.parametrize(
    "name", ["bobcat", "candidate", "bobcat.candidate", "tap_schema.columns", "_x1"]
)
def test_require_safe_name_accepts_plain_identifiers(name):
    assert require_safe_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "bobcat.candidate'; DROP TABLE x --",
        "bobcat candidate",
        "1candidate",
        "bobcat..candidate",
        'bobcat."candidate"',
        "",
        None,
    ],
)
def test_require_safe_name_rejects_anything_else(name):
    # Table/schema names are interpolated into ADQL, so they are whitelisted.
    with pytest.raises(ValueError):
        require_safe_name(name)


# ── formatting ───────────────────────────────────────────────────────────────

def test_format_number_uses_four_significant_digits():
    assert format_number(1234.5678) == "1235"
    assert format_number(0.123456) == "0.1235"


def test_format_number_switches_to_exponent_notation_at_the_extremes():
    assert format_number(6.864e-15) == "6.864e-15"
    assert format_number(1.483e4) == "1.483e+04"
    assert format_number(0.0) == "0"


def test_format_number_renders_missing_statistics_as_a_dash():
    assert format_number(None) == "-"
    assert format_number(None, width=5) == "    -"


def _report_tables():
    return [
        TableSummary(
            name="bobcat.candidate",
            n_rows_total=49,
            n_rows_read=10,
            truncated=True,
            columns=[
                summarize_values("jra", [1.0, 2.0, 3.0], unit="deg"),
                summarize_values("rating", np.ma.masked_array([0], mask=[True])),
            ],
            skipped_columns=["name"],
        ),
        TableSummary(
            name="bobcat.model_evidence", n_rows_total=94, n_rows_read=0,
            truncated=False, skipped_columns=["model_evidence_id"],
        ),
        TableSummary(
            name="bobcat.nope", n_rows_total=0, n_rows_read=0, truncated=False,
            error="KeyError: no such table",
        ),
    ]


def test_text_report_shows_rows_columns_and_truncation():
    report = format_text_report(_report_tables(), service_url="http://x/tap")
    assert "http://x/tap" in report
    assert "bobcat.candidate  -  49 row(s), summarizing first 10" in report
    assert "jra" in report and "deg" in report
    assert "(non-numeric: name)" in report


def test_text_report_notes_tables_without_numeric_columns():
    report = format_text_report(_report_tables())
    assert "no numeric columns (skipped: model_evidence_id)" in report


def test_text_report_reports_per_table_errors_and_counts_them():
    report = format_text_report(_report_tables())
    assert "bobcat.nope: ERROR - KeyError: no such table" in report
    # Totals cover only the tables that succeeded.
    assert "2 table(s) summarized, 2 numeric column(s), 143 row(s) total" in report
    assert "1 table(s) failed" in report


def test_text_report_is_rectangular():
    # Every data row must line up under the header row of its table block.
    report = format_text_report(_report_tables())
    # Take just the bobcat.candidate block: drop the remainder of its title
    # line and the underline, and stop at the blank line that ends the block.
    tail = report.split("bobcat.candidate")[1].splitlines()[2:]
    block = tail[: tail.index("")]
    rows = [line for line in block if line.startswith("  ") and "non-numeric" not in line]
    header, *data = rows
    assert data and all(len(line) == len(header) for line in data)


def test_json_payload_round_trips_and_keeps_column_statistics():
    payload = summaries_to_dict(_report_tables(), service_url="http://x/tap")
    decoded = json.loads(json.dumps(payload))
    assert decoded["service"] == "http://x/tap"
    assert [t["name"] for t in decoded["tables"]] == [
        "bobcat.candidate", "bobcat.model_evidence", "bobcat.nope",
    ]
    jra = decoded["tables"][0]["columns"][0]
    assert jra["name"] == "jra" and jra["mean"] == 2.0
    assert decoded["tables"][0]["columns"][1]["mean"] is None
    assert decoded["tables"][2]["error"] == "KeyError: no such table"


def test_column_summary_is_immutable():
    # Summaries are reported, never patched after the fact.
    with pytest.raises(Exception):
        ColumnSummary(
            name="x", unit=None, ucd=None, datatype=None,
            n_rows=0, n_valid=0, n_null=0,
        ).mean = 1.0


# ── URL handling and CLI parsing ─────────────────────────────────────────────

@pytest.mark.parametrize(
    "base,expected",
    [
        ("http://localhost", "http://localhost/tap"),
        ("http://localhost/", "http://localhost/tap"),
        ("http://localhost/tap", "http://localhost/tap"),
        ("http://localhost/tap/", "http://localhost/tap"),
        ("https://bobcat.example.org", "https://bobcat.example.org/tap"),
    ],
)
def test_build_tap_url_appends_tap_exactly_once(base, expected):
    assert build_tap_url(base) == expected


def test_parse_args_defaults(monkeypatch):
    monkeypatch.delenv("BOBCAT_BASE_URL", raising=False)
    args = parse_args([])
    assert args.url == "http://localhost"
    assert args.schema == "bobcat"
    assert args.tables is None
    assert args.include_ids is False
    assert args.json is None


def test_parse_args_reads_base_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("BOBCAT_BASE_URL", "https://bobcat.example.org")
    assert parse_args([]).url == "https://bobcat.example.org"


def test_parse_args_collects_repeated_table_flags():
    args = parse_args(["--table", "candidate", "--table", "bobcat.bib"])
    assert args.tables == ["candidate", "bobcat.bib"]


def test_json_flag_defaults_to_stdout_but_accepts_a_path():
    assert parse_args(["--json"]).json == "-"
    assert parse_args(["--json", "out.json"]).json == "out.json"


def test_main_rejects_a_nonpositive_row_cap(capsys):
    assert main(["--max-rows", "0"]) == 2
    assert "--max-rows must be at least 1" in capsys.readouterr().err


def test_main_reports_an_unreachable_service_without_traceback(capsys):
    # Port 9 (discard) refuses connections; no stack needed for this path.
    assert main(["--url", "http://localhost:9"]) == 1
    assert "could not reach TAP service" in capsys.readouterr().err
