# `scripts/` — host-side utilities

Standalone tools that run on the **host**, against the live stack, rather than
inside a container. They talk to the service's public interfaces the way an
outside user would, so what they report is what an outside user gets.

## `plot_histogram.py` — a quick histogram of any numeric column

Reads a column through `bobcat_db.connect()` and writes a PNG. The shortest
path from "what does this distribution look like" to a picture.

```bash
python3 scripts/plot_histogram.py                              # candidate.redshift
python3 scripts/plot_histogram.py --column lum_dist --bins 15
python3 scripts/plot_histogram.py --table binary_model --column mtot
python3 scripts/plot_histogram.py -o /tmp/z.png
```

```
wrote candidate_redshift_hist.png
  45 value(s), 4 excluded as NULL
  range 0.003326 to 2.063, median 0.3056
```

Requires **matplotlib**, which is not a project dependency — install it in your
host environment (`python3 -m pip install --user matplotlib`), same as pyvo and
astropy for the TAP scripts. The tests skip themselves if it is absent.

- **NULLs are excluded and reported**, in the subtitle of the plot as well as
  on stdout. Several columns here are sparsely populated — `binary_model.mtot`
  has 13 values across 59 rows — and a bare "N = 13" invites the wrong
  conclusion.
- **The column must exist and be numeric.** Both are checked against
  `information_schema` first, so a typo gives `public.candidate has no column
  'nope'` rather than a SQL error. Identifiers are whitelisted to plain names,
  not escaped.
- **Log-valued columns say so on the axis** — `mtot` is labelled
  log₁₀(M_tot/M_☉), because the unit cannot be carried machine-readably (see
  TAP-06 in `../dachs/TAP_todo.xml`).
- One series, so the title names it and there is no legend; single hue,
  recessive grid, gaps between bars.

### Tests

- `../tests/integration/test_plot_histogram_live.py` — column fetching against
  the live database, identifier whitelisting, the PNG actually being written at
  the expected size, and the CLI's counts matching `COUNT(*)` (`-m network`).

## `tap_summary.py` — numerical summary of the catalog over TAP

Queries the [DaCHS TAP endpoint](../dachs/README.md) and prints a per-table,
per-column statistical summary of every numeric column in the catalog.

```bash
docker compose up -d                                   # stack must be up
python3 scripts/tap_summary.py                          # text report
python3 scripts/tap_summary.py --table binary_model     # one table
python3 scripts/tap_summary.py --include-ids            # include key columns
python3 scripts/tap_summary.py --json summary.json      # machine-readable
BOBCAT_BASE_URL=https://bobcat.example.org python3 scripts/tap_summary.py
```

Requires `pyvo`, `astropy` and `numpy` on the host (the runtime image ships
none of them — same as the integration tests).

Sample output:

```
bobcat.binary_model  -  59 row(s)
---------------------------------
  column          unit       valid   null      min      25%   median      75%     max    mean   stddev
  mtot            log(Msun)     13     46     7.45    8.398    8.602     8.85    9.97   8.674   0.5906
  orb_period      yr            14     45   0.3833     1.05    1.791    4.493   299.8   23.58    79.52
  (non-numeric: binary_model_id, candidate_id, bib_id, summary, caveats, ext_proj, created_at)
```

### What it does

1. Lists the tables in the `bobcat` schema from **TAP_SCHEMA** (`--schema` to
   change, `--table` to pick specific ones).
2. Reads each table's declared columns — datatype, arraysize, unit, UCD — also
   from TAP_SCHEMA, so a new column in `../dachs/inputs/bobcat/q.rd` appears
   here with no code change.
3. Keeps the scalar numeric columns, skipping text/timestamp columns and
   (unless `--include-ids`) identifier columns, which it recognizes by their
   `meta.id*` UCD — statistics over surrogate keys are noise.
4. Fetches those columns with one `SELECT TOP n` per table (`--max-rows`,
   default 100000; the report says when a table was truncated) and reports
   valid/null counts plus min, 25%, median, 75%, max, mean and sample stddev.

Exit codes: `0` all tables summarized, `1` service unreachable or schema empty,
`2` bad arguments or at least one table failed (the failure is printed inline
and the other tables are still summarized).

### Design notes

- **Statistics are on stored values, in the stored units.** Masses in this
  catalog are log10(M☉), so a "mean" mass is a mean of logarithms. The unit
  from `q.rd` is printed next to every column to keep that visible.
- **NULL, NaN and ±inf are excluded** from the statistics and counted in
  `null`. Entirely-NULL columns are still listed, with `-` for every statistic
  — that is a real and useful finding about the data, not an error.
- **Column identifiers are double-quoted in the generated ADQL.** Some real
  column names here (`value` in `obs_period`) are ADQL reserved words and DaCHS
  rejects them bare. Table and schema names, which can come from the command
  line, are whitelisted to plain dotted identifiers instead of escaped.
- **Metadata comes from TAP_SCHEMA, not pyvo's VOSI `/tables` helper.** The
  VOSI path issues a separate HTTP request per table through a session pyvo
  constructs itself (pyvo 1.9 does not pass the caller's session down to
  `VOSITables`), so those requests bypass the retry policy below and the
  rate limiter rejects them. TAP_SCHEMA needs one ADQL query instead.
- **HTTP 429 is retried with backoff.** `../nginx/nginx.conf` rate-limits
  `/tap` to 10 r/s; summarizing every table is a burst of small queries, so the
  session retries throttled and 5xx responses (`--retries`, default 5) and
  honours `Retry-After`. A refused connection fails fast instead.

### Tests

- `../tests/unit/test_tap_summary.py` — the statistics, column classification,
  identifier whitelisting and report rendering (no network).
- `../tests/integration/test_tap_summary_live.py` — against the live service:
  discovery, generated ADQL, and a cross-check of the computed statistics
  against ADQL's own `MIN`/`MAX`/`AVG`/`COUNT` (`-m network`).

## `bobcat_db.py` — a Postgres connection, and nothing else

Returns a live `psycopg2` connection to the catalog database, with credentials
and host/port already resolved. For direct SQL from the host, where the TAP
scripts above would be indirection you don't need.

```python
from bobcat_db import connect

conn = connect()                      # read-only role
with conn.cursor() as cur:
    cur.execute("SELECT * FROM candidate LIMIT 5")
    print(cur.fetchall())
conn.close()
```

Or let it close itself:

```python
from bobcat_db import connection

with connection() as conn, conn.cursor() as cur:
    cur.execute("SELECT COUNT(*) FROM candidate")
    print(cur.fetchone()[0])
```

Run it directly to check the connection: `python3 scripts/bobcat_db.py`
(add `--role superuser` for the owner role).

- **Read-only by default.** `connect()` uses `READONLY_DB_USER` — the role the
  website already hands user-submitted SQL to, which Postgres refuses writes
  (`permission denied for schema public`), so an exploratory session can't
  damage the catalog. `connect(role="superuser")` opts into the owner role.
- **Credentials** come from `.db_info` at the repository root. That file's
  `POSTGRES_HOST`/`POSTGRES_PORT` are compose-internal (`db`, 5432) and do not
  resolve from the host, so the location defaults to `localhost:5433` instead —
  where `../docker-compose.override.yml` publishes the container's 5432, bound
  to 127.0.0.1. Override with `BOBCAT_DB_HOST` / `BOBCAT_DB_PORT`, or the
  `host=`/`port=` arguments.
- **Failures name the likely cause.** A refused connection raises `DBInfoError`
  pointing at the stack being down or the override file not being in effect,
  rather than a bare psycopg2 error; a missing `.db_info` says where it looked.
- Anything else (`connect_timeout`, `application_name`, …) is passed straight
  through to `psycopg2.connect`.

This is the host-side counterpart to
`../BOBcat_website/BOBcat_utils/db_comms.py`, which does the same for the
ingestion code; the differences are that this returns the connection alone
(`db_comms.db_connect()` returns a `(cursor, connection)` pair), is quiet, and
defaults to the read-only role.

### Tests

- `../tests/unit/test_bobcat_db.py` — `.db_info` parsing, role selection,
  host/port resolution and error messages, against a stubbed `psycopg2.connect`
  (no database).
- `../tests/integration/test_bobcat_db_live.py` — real connections: both roles,
  the read-only role actually refusing writes, and the documented usages
  (`-m network`).

## `tap_summary_astropy.py` — the same report, queried with astropy

A replica of `tap_summary.py` that drives the TAP protocol with
`urllib` + `astropy.io.votable` instead of handing it to pyvo. Same options
(plus `--timeout`), and the output is byte-for-byte identical apart from the
generation timestamp — `tests/integration/test_tap_summary_astropy_live.py`
asserts that, for the text report, the JSON, and every table's statistics.

```bash
python3 scripts/tap_summary.py          > a.txt
python3 scripts/tap_summary_astropy.py  > b.txt
diff <(tail -n +2 a.txt) <(tail -n +2 b.txt)   # no differences
```

It imports the statistics, column classification and report rendering from
`tap_summary` rather than copying them: that half contains no network code, so
there is nothing astropy-specific to redo and a second copy would only drift.
The file is the query layer — `AstropyTAPService`, shaped like the slice of
`pyvo.dal.TAPService` the shared code calls (`run_sync()` returning something
with `.to_table()`), so swapping transports needs no changes above it.

### Errors encountered writing it

Each is recorded as a comment at the code that works around it.

1. **astropy has no TAP client.** `astropy.io.votable` parses the responses and
   `astropy.table.Table` holds them, but request building, `QUERY_STATUS`
   checking and overflow detection are hand-written. (`astroquery.utils.tap`
   does cover this, but astroquery is a separate package.)
2. **`Table.read(<tap url>, format="votable")` discards error bodies.** It
   works for queries that succeed, but DaCHS answers a bad query with HTTP 500
   whose *body* is a VOTable carrying the diagnostic, and astropy's URL reader
   raises `HTTPError: HTTP Error 500: Internal Server Error` and drops it. A
   malformed query reported only "500" instead of `Could not parse your query:
   Expected select list, found 'v' (at char 13)`. Hence the hand-rolled fetch —
   which also allows POST, which astropy's reader cannot do and a long ADQL
   query needs.
3. **`get_first_table()` raises a bare `IndexError`** (`No table found in
   VOTABLE file.`) on an error document, which is a valid VOTable with no
   `TABLE` in it. `QUERY_STATUS` is checked before the data is touched.
4. **`QUERY_STATUS` is reported twice on a truncated query** — `OK` in the
   leading INFOs and `OVERFLOW` in a trailing one (verified with `MAXREC=2`).
   Code that stops at the first match silently misses the truncation, so all of
   them are collected.
5. **HTTP 429 needs hand-rolled backoff.** nginx rate-limits `/tap` and sends
   no `Retry-After`; `urllib` has no retry of its own (measured: 20 rejections
   out of 60 rapid requests). pyvo gets this from a urllib3 `Retry` adapter;
   here it is an explicit loop with exponential backoff.
6. **astropy does not recognize this catalog's `log(Msun)` unit**, parsing it
   into an `UnrecognizedUnit`. It round-trips as a string, which is all the
   report needs, but the values must never be fed to astropy's unit arithmetic.
   Nothing does — the statistics run on the bare numbers.

### Tests

- `../tests/unit/test_tap_summary_astropy.py` — the protocol layer against
  canned VOTable documents and a faked `urlopen`: `QUERY_STATUS`, overflow,
  error bodies, retry and backoff behavior (no network). Several tests pin the
  astropy behaviors above so a refactor can't quietly reintroduce them.
- `../tests/integration/test_tap_summary_astropy_live.py` — against the live
  service, including equivalence with the pyvo implementation and a test that
  `Table.read` really does still lose the diagnostic (`-m network`).
