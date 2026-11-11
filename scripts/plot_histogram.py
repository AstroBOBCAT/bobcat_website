#!/usr/bin/env python3
"""Plot a histogram of one numeric catalog column, straight from the database.

Uses bobcat_db.connect() for the connection, so credentials, host/port and the
read-only role are already handled.

    python3 scripts/plot_histogram.py                       # candidate.redshift
    python3 scripts/plot_histogram.py --column lum_dist --bins 15
    python3 scripts/plot_histogram.py --table binary_model --column mtot
    python3 scripts/plot_histogram.py -o /tmp/z.png

NULLs are excluded from the histogram and reported in the subtitle rather than
silently dropped -- several columns in this catalog are sparsely populated, and
a bare "N=13" over a 59-row table invites the wrong conclusion.
"""
from __future__ import annotations

import argparse
import re
import sys
from typing import Sequence

import matplotlib

# Non-interactive backend: this writes a file and is expected to run headless.
matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from bobcat_db import DBInfoError, connection  # noqa: E402

# Reference palette, light mode: one hue for a single series, recessive ink for
# everything that is text or structure.
SERIES = "#2a78d6"
SURFACE = "#fcfcfb"
TEXT_PRIMARY = "#0b0b0b"
TEXT_SECONDARY = "#52514e"
GRID = "#d9d8d4"

# Axis labels for the columns worth plotting; units as declared in
# dachs/inputs/bobcat/q.rd. Masses are log10 solar masses -- see TAP-06 in
# dachs/TAP_todo.xml for why that unit is spelled out here rather than trusted
# to a unit string.
AXIS_LABELS = {
    "redshift": "Redshift $z$",
    "lum_dist": "Luminosity distance [Mpc]",
    "jra": "Right ascension [deg]",
    "jdec": "Declination [deg]",
    "m1": r"$\log_{10}(m_1\,/\,M_\odot)$",
    "m2": r"$\log_{10}(m_2\,/\,M_\odot)$",
    "mtot": r"$\log_{10}(M_\mathrm{tot}\,/\,M_\odot)$",
    "mc": r"$\log_{10}(M_\mathrm{chirp}\,/\,M_\odot)$",
    "q": "Mass ratio $q$",
    "orb_period": "Orbital period [yr]",
    "eccentricity": "Eccentricity",
    "separation": "Separation [pc]",
    "semimajor_axis": "Semi-major axis [pc]",
}

# Identifiers are interpolated into SQL, so they are whitelisted against the
# live schema rather than escaped (same approach as scripts/tap_summary.py).
SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def fetch_column(conn, table: str, column: str) -> tuple[np.ndarray, int]:
    """Return (finite values, number of rows that had no value)."""
    for name in (table, column):
        if not SAFE_NAME.match(name):
            raise ValueError(f"not a plain identifier: {name!r}")

    with conn.cursor() as cur:
        # Confirm the column exists and is numeric before building the query,
        # so a typo gives a clear message instead of a SQL error.
        cur.execute(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s AND column_name = %s",
            (table, column),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"public.{table} has no column {column!r}")
        if row[0] not in {
            "smallint", "integer", "bigint", "real", "double precision", "numeric",
        }:
            raise ValueError(f"{table}.{column} is {row[0]}, not a numeric column")

        cur.execute(f'SELECT COUNT(*), COUNT("{column}") FROM "{table}"')
        total, non_null = cur.fetchone()
        cur.execute(f'SELECT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL')
        values = np.array([float(v) for (v,) in cur.fetchall()], dtype=float)

    values = values[np.isfinite(values)]
    return values, total - len(values)


def plot(values: np.ndarray, *, table: str, column: str, bins: int, out_path: str,
         n_missing: int) -> None:
    """Draw the histogram and write it to out_path."""
    fig, ax = plt.subplots(figsize=(7.2, 4.4), dpi=150)
    fig.patch.set_facecolor(SURFACE)
    ax.set_facecolor(SURFACE)

    # rwidth leaves a gap between adjacent bars so they read as separate marks.
    ax.hist(values, bins=bins, color=SERIES, rwidth=0.92, zorder=3)

    # Recessive grid, behind the data, on the counted axis only.
    ax.grid(axis="y", color=GRID, linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=TEXT_SECONDARY, labelsize=9, length=0)

    ax.set_xlabel(AXIS_LABELS.get(column, column), color=TEXT_SECONDARY, fontsize=10)
    ax.set_ylabel("Candidates" if table == "candidate" else "Models",
                  color=TEXT_SECONDARY, fontsize=10)

    # One series, so the title names it and no legend is needed.
    # pad clears the subtitle below: a title with a descender (binary_model's
    # underscore) collides with it at a tighter spacing.
    ax.set_title(f"BOBcat {table}.{column}", color=TEXT_PRIMARY, fontsize=13,
                 fontweight="bold", loc="left", pad=24)
    subtitle = (
        f"N = {len(values)}"
        + (f"   ·   {n_missing} row(s) with no value excluded" if n_missing else "")
        + f"   ·   median {np.median(values):.4g}"
    )
    ax.text(0, 1.03, subtitle, transform=ax.transAxes, color=TEXT_SECONDARY,
            fontsize=9, va="bottom")

    fig.tight_layout()
    fig.savefig(out_path, facecolor=SURFACE)
    plt.close(fig)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--table", default="candidate", help="table to read")
    parser.add_argument("--column", default="redshift", help="numeric column to bin")
    parser.add_argument("--bins", type=int, default=12, help="number of bins")
    parser.add_argument("-o", "--output", default=None,
                        help="PNG path (default: <table>_<column>_hist.png)")
    parser.add_argument("--role", default="readonly", help="database role")
    args = parser.parse_args(argv)

    if args.bins < 1:
        print("--bins must be at least 1", file=sys.stderr)
        return 2

    out_path = args.output or f"{args.table}_{args.column}_hist.png"

    try:
        with connection(role=args.role) as conn:
            values, n_missing = fetch_column(conn, args.table, args.column)
    except (DBInfoError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    if values.size == 0:
        print(f"{args.table}.{args.column} has no values to plot "
              f"({n_missing} row(s) are NULL)", file=sys.stderr)
        return 1

    plot(values, table=args.table, column=args.column, bins=args.bins,
         out_path=out_path, n_missing=n_missing)

    print(f"wrote {out_path}")
    print(f"  {len(values)} value(s), {n_missing} excluded as NULL")
    print(f"  range {values.min():.4g} to {values.max():.4g}, "
          f"median {np.median(values):.4g}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
