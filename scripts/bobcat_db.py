#!/usr/bin/env python3
"""Open a psycopg2 connection to the BOBcat Postgres database.

One job: hand back a live connection, with the credentials and host/port
already worked out.

    from bobcat_db import connect

    conn = connect()
    with conn.cursor() as cur:
        cur.execute('SELECT * FROM candidate LIMIT 5')
        print(cur.fetchall())
    conn.close()

Or let it close itself:

    from bobcat_db import connection

    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM candidate")
        print(cur.fetchone()[0])

Run it directly to check the connection works:  python3 scripts/bobcat_db.py

This is the host-side counterpart to BOBcat_website/BOBcat_utils/db_comms.py,
which does the same thing for the ingestion code. The difference is that this
returns the connection alone (db_comms returns a `(cursor, connection)` pair),
is quiet, and defaults to the read-only role.

Credentials come from `.db_info` at the repository root. The POSTGRES_HOST and
POSTGRES_PORT in that file are compose-internal values ("db", 5432) that do not
resolve from the host, so the location defaults to localhost:5433 instead --
where docker-compose.override.yml publishes the container's 5432, bound to
127.0.0.1 and kept off 5432 so it cannot collide with a PostgreSQL installed
directly on the machine. Override with BOBCAT_DB_HOST / BOBCAT_DB_PORT.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

import psycopg2

# .db_info sits at the repository root, one level up from scripts/.
DB_INFO_PATH = Path(__file__).resolve().parents[1] / ".db_info"

DEFAULT_HOST = os.environ.get("BOBCAT_DB_HOST", "localhost")
DEFAULT_PORT = os.environ.get("BOBCAT_DB_PORT", "5433")

# Role pairs in .db_info. 'readonly' is the default: it is the role the website
# already hands user-submitted SQL to, and it is refused writes by Postgres
# (verified: "permission denied for schema public"), so an exploratory session
# cannot damage the catalog by accident.
ROLES = {
    "readonly": ("READONLY_DB_USER", "READONLY_DB_PASSWORD"),
    "superuser": ("POSTGRES_USER", "POSTGRES_PASSWORD"),
}


class DBInfoError(RuntimeError):
    """`.db_info` is missing, unreadable, or lacks a required key."""


def read_db_info(path: str | Path = DB_INFO_PATH) -> dict[str, str]:
    """Parse `.db_info` into a dict. KEY=value lines; # comments ignored."""
    path = Path(path)
    if not path.is_file():
        raise DBInfoError(
            f"no credentials file at {path} -- copy it into place, or pass "
            "db_info_path= to connect()"
        )

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def connect(
    *,
    role: str = "readonly",
    host: str | None = None,
    port: str | int | None = None,
    dbname: str | None = None,
    db_info_path: str | Path = DB_INFO_PATH,
    **kwargs: Any,
):
    """Return a live psycopg2 connection to the BOBcat database.

    role        "readonly" (default, cannot write) or "superuser".
    host/port   default to localhost:5433, or BOBCAT_DB_HOST/BOBCAT_DB_PORT.
    dbname      defaults to POSTGRES_DB from .db_info.
    kwargs      passed straight through to psycopg2.connect (connect_timeout,
                application_name, sslmode, ...).

    The caller owns the connection and should close it -- or use connection().
    """
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; expected one of {sorted(ROLES)}")

    info = read_db_info(db_info_path)
    user_key, password_key = ROLES[role]
    try:
        user, password, database = (
            info[user_key],
            info[password_key],
            dbname or info["POSTGRES_DB"],
        )
    except KeyError as exc:
        raise DBInfoError(f"{Path(db_info_path)} has no {exc.args[0]} entry") from exc

    host = host or DEFAULT_HOST
    port = str(port or DEFAULT_PORT)

    try:
        return psycopg2.connect(
            dbname=database, user=user, password=password, host=host, port=port, **kwargs
        )
    except psycopg2.OperationalError as exc:
        # The usual cause is the stack being down, or the override file that
        # publishes 5433 not being in effect -- say so rather than leaving the
        # caller with a bare "connection refused".
        raise DBInfoError(
            f"could not connect to {database} as {user} at {host}:{port}: "
            f"{str(exc).strip()}\n"
            "Is the stack up (docker compose up -d)? The database port is "
            "published by docker-compose.override.yml, which compose only "
            "picks up automatically from the bobcat_website/ directory."
        ) from exc


@contextmanager
def connection(**kwargs: Any) -> Iterator[Any]:
    """`connect()` as a context manager that closes on the way out.

    Note this closes the connection, unlike psycopg2's own `with conn:`, which
    only ends the transaction.
    """
    conn = connect(**kwargs)
    try:
        yield conn
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Check that a connection can be opened, and say what it is."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--role", choices=sorted(ROLES), default="readonly", help="role to connect as"
    )
    # argv is explicit so callers (and tests) are not at the mercy of sys.argv.
    args = parser.parse_args(argv)

    try:
        with connection(role=args.role) as conn, conn.cursor() as cur:
            cur.execute("SELECT current_user, current_database(), version()")
            user, database, version = cur.fetchone()
            cur.execute("SELECT COUNT(*) FROM candidate")
            (candidates,) = cur.fetchone()
    except DBInfoError as exc:
        print(exc)
        return 1

    print(f"connected to {database} as {user} ({DEFAULT_HOST}:{DEFAULT_PORT})")
    print(f"  {version.split(' on ')[0]}")
    print(f"  candidate rows: {candidates}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
