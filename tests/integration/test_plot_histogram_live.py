"""Integration tests for scripts/plot_histogram.py.

Needs the stack up (`docker compose up`) -- opt in with `-m network`. The
script reads the database through scripts/bobcat_db.py and writes a PNG, so
there is very little in it that can be tested without both.

Skipped automatically if matplotlib is not installed on the host (it is not a
project dependency; see scripts/README.md).
"""
import struct

import numpy as np
import pytest

pytest.importorskip("matplotlib")

from bobcat_db import connection  # noqa: E402
from plot_histogram import AXIS_LABELS, fetch_column, main, plot  # noqa: E402

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def conn():
    with connection() as connection_:
        yield connection_


def _png_size(path):
    """Width and height from the PNG header, without needing an image library."""
    header = path.read_bytes()[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return struct.unpack(">II", header[16:24])


# ── fetch_column ─────────────────────────────────────────────────────────────

def test_fetch_column_returns_values_and_the_null_count(conn):
    values, n_missing = fetch_column(conn, "candidate", "redshift")
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*), COUNT(redshift) FROM candidate")
        total, non_null = cur.fetchone()
    assert len(values) == non_null
    assert n_missing == total - non_null
    assert values.dtype == np.float64


def test_fetched_values_are_all_finite(conn):
    values, _ = fetch_column(conn, "binary_model", "mtot")
    assert values.size > 0
    assert np.isfinite(values).all()


def test_an_all_null_column_yields_no_values(conn):
    # candidate.rating is entirely NULL in the catalog.
    values, n_missing = fetch_column(conn, "candidate", "rating")
    assert values.size == 0
    assert n_missing > 0


def test_a_text_column_is_refused_with_its_type(conn):
    with pytest.raises(ValueError, match="character varying"):
        fetch_column(conn, "candidate", "name")


def test_an_unknown_column_is_refused(conn):
    with pytest.raises(ValueError, match="no column 'nope'"):
        fetch_column(conn, "candidate", "nope")


@pytest.mark.parametrize(
    "column", ["redshift; DROP TABLE candidate", 'redshift"', "re dshift", "1redshift"]
)
def test_identifiers_are_whitelisted_not_escaped(conn, column):
    with pytest.raises(ValueError, match="not a plain identifier"):
        fetch_column(conn, "candidate", column)


# ── plot ─────────────────────────────────────────────────────────────────────

def test_plot_writes_a_png_of_the_expected_size(tmp_path, conn):
    out = tmp_path / "hist.png"
    values, n_missing = fetch_column(conn, "candidate", "redshift")
    plot(values, table="candidate", column="redshift", bins=12,
         out_path=str(out), n_missing=n_missing)
    assert out.exists()
    assert _png_size(out) == (1080, 660)  # 7.2x4.4in at 150dpi


def test_plot_handles_a_single_bin(tmp_path, conn):
    out = tmp_path / "one.png"
    values, n_missing = fetch_column(conn, "candidate", "redshift")
    plot(values, table="candidate", column="redshift", bins=1,
         out_path=str(out), n_missing=n_missing)
    assert out.stat().st_size > 0


def test_the_log_mass_columns_have_an_axis_label_stating_the_convention():
    # The unit cannot be carried machine-readably (see TAP-06 in
    # dachs/TAP_todo.xml), so the axis label has to say it.
    for column in ("m1", "m2", "mtot", "mc"):
        assert "log_{10}" in AXIS_LABELS[column]
        assert "M_\\odot" in AXIS_LABELS[column]


# ── CLI ──────────────────────────────────────────────────────────────────────

def test_cli_writes_the_plot_and_reports_what_it_used(tmp_path, capsys):
    out = tmp_path / "redshift.png"
    assert main(["-o", str(out)]) == 0
    stdout = capsys.readouterr().out
    assert str(out) in stdout
    assert "excluded as NULL" in stdout
    assert out.exists()


def test_cli_counts_match_the_database(tmp_path, capsys, conn):
    assert main(["-o", str(tmp_path / "x.png")]) == 0
    stdout = capsys.readouterr().out
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(redshift), COUNT(*) - COUNT(redshift) FROM candidate")
        non_null, nulls = cur.fetchone()
    assert f"{non_null} value(s), {nulls} excluded as NULL" in stdout


def test_cli_accepts_another_table_and_column(tmp_path, capsys):
    out = tmp_path / "mtot.png"
    assert main(["--table", "binary_model", "--column", "mtot", "--bins", "8",
                 "-o", str(out)]) == 0
    assert out.exists()


def test_cli_refuses_an_all_null_column_without_writing_a_file(tmp_path, capsys):
    out = tmp_path / "rating.png"
    assert main(["--column", "rating", "-o", str(out)]) == 1
    assert "no values to plot" in capsys.readouterr().err
    assert not out.exists()


def test_cli_rejects_a_nonpositive_bin_count(tmp_path, capsys):
    assert main(["--bins", "0", "-o", str(tmp_path / "x.png")]) == 2
    assert "--bins must be at least 1" in capsys.readouterr().err


def test_cli_reports_a_bad_column_without_a_traceback(tmp_path, capsys):
    assert main(["--column", "nope", "-o", str(tmp_path / "x.png")]) == 1
    assert "no column 'nope'" in capsys.readouterr().err
