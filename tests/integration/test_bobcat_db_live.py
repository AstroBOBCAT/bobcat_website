"""Integration tests for scripts/bobcat_db.py against the live database.

Needs the stack up (`docker compose up`) -- opt in with `-m network`, same
convention as the other tests here. The database port is published by
docker-compose.override.yml on 127.0.0.1:5433; override with BOBCAT_DB_HOST /
BOBCAT_DB_PORT.

These check what the unit tests cannot: that the credentials in .db_info
actually work, that the read-only role really is read-only, and that the two
usages the module's docstring promises both behave.
"""
import psycopg2
import pytest

from bobcat_db import DBInfoError, connect, connection, main

pytestmark = pytest.mark.network


def test_connect_returns_a_usable_connection():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone() == (1,)
    finally:
        conn.close()
    assert conn.closed


def test_the_documented_query_works():
    # The example from the module docstring, verbatim.
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM candidate LIMIT 5")
            assert len(cur.fetchall()) == 5
    finally:
        conn.close()


def test_connection_context_manager_closes_afterwards():
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM candidate")
        assert cur.fetchone()[0] > 0
    assert conn.closed


def test_the_default_role_connects_as_the_read_only_user():
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT current_user")
        assert cur.fetchone()[0] == "bobcat_readonly"


def test_the_read_only_role_cannot_write():
    with connection() as conn:
        with pytest.raises(psycopg2.Error):
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE _bobcat_db_write_probe (x integer)")
        conn.rollback()


def test_the_superuser_role_connects_as_the_owner():
    with connection(role="superuser") as conn, conn.cursor() as cur:
        cur.execute("SELECT current_user")
        assert cur.fetchone()[0] == "bobcat_user"


def test_the_catalog_tables_are_reachable():
    # The same tables the TAP endpoint publishes as bobcat.* views.
    expected = {
        "candidate", "bib", "binary_model", "obs_period",
        "binary_model_error", "evidence_subcategory", "model_evidence",
    }
    with connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        assert expected <= {row[0] for row in cur.fetchall()}


def test_a_wrong_port_is_reported_as_a_db_info_error():
    with pytest.raises(DBInfoError, match="could not connect"):
        connect(port=59999, connect_timeout=3)


def test_the_cli_check_reports_the_connection(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "connected to bobcat as bobcat_readonly" in out
    assert "candidate rows:" in out
