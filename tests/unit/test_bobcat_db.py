"""Unit tests for scripts/bobcat_db.py.

No database: `.db_info` parsing, role selection and the error messages are
exercised against temp files and a stubbed psycopg2.connect. The real
connection is covered by tests/integration/test_bobcat_db_live.py.
"""
import psycopg2
import pytest

import bobcat_db
from bobcat_db import ROLES, DBInfoError, connect, connection, read_db_info

SAMPLE = """\
# a comment
POSTGRES_DB=bobcat
POSTGRES_USER=bobcat_user
POSTGRES_PASSWORD="super secret"

READONLY_DB_USER = bobcat_readonly
READONLY_DB_PASSWORD='ro-pw'
NOT_A_PAIR
"""


@pytest.fixture
def db_info(tmp_path):
    path = tmp_path / ".db_info"
    path.write_text(SAMPLE)
    return path


class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


@pytest.fixture
def captured(monkeypatch):
    """Replace psycopg2.connect, recording the keyword arguments it is given."""
    calls = []

    def fake_connect(**kwargs):
        calls.append(kwargs)
        return _FakeConn()

    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    return calls


# ── .db_info parsing ─────────────────────────────────────────────────────────

def test_read_db_info_parses_keys_values_and_strips_quotes(db_info):
    info = read_db_info(db_info)
    assert info["POSTGRES_DB"] == "bobcat"
    assert info["POSTGRES_PASSWORD"] == "super secret"
    assert info["READONLY_DB_PASSWORD"] == "ro-pw"


def test_read_db_info_tolerates_whitespace_around_the_separator(db_info):
    assert read_db_info(db_info)["READONLY_DB_USER"] == "bobcat_readonly"


def test_read_db_info_skips_comments_blanks_and_malformed_lines(db_info):
    info = read_db_info(db_info)
    assert "NOT_A_PAIR" not in info
    assert not any(key.startswith("#") for key in info)


def test_read_db_info_keeps_later_values_for_a_repeated_key(tmp_path):
    path = tmp_path / ".db_info"
    path.write_text("POSTGRES_DB=first\nPOSTGRES_DB=second\n")
    assert read_db_info(path)["POSTGRES_DB"] == "second"


def test_a_missing_db_info_says_where_it_looked(tmp_path):
    missing = tmp_path / "nope" / ".db_info"
    with pytest.raises(DBInfoError, match=str(missing)):
        read_db_info(missing)


def test_connect_reports_a_missing_key_by_name(tmp_path):
    path = tmp_path / ".db_info"
    path.write_text("POSTGRES_DB=bobcat\n")  # no user/password
    with pytest.raises(DBInfoError, match="READONLY_DB_USER"):
        connect(db_info_path=path)


# ── role selection ───────────────────────────────────────────────────────────

def test_the_default_role_is_the_read_only_one(db_info, captured):
    connect(db_info_path=db_info)
    assert captured[0]["user"] == "bobcat_readonly"
    assert captured[0]["password"] == "ro-pw"


def test_the_superuser_role_is_opt_in(db_info, captured):
    connect(role="superuser", db_info_path=db_info)
    assert captured[0]["user"] == "bobcat_user"
    assert captured[0]["password"] == "super secret"


def test_an_unknown_role_is_rejected_before_any_connection(db_info, captured):
    with pytest.raises(ValueError, match="unknown role 'admin'"):
        connect(role="admin", db_info_path=db_info)
    assert captured == []


def test_both_documented_roles_are_defined():
    assert set(ROLES) == {"readonly", "superuser"}


# ── host / port / passthrough ────────────────────────────────────────────────

def test_host_and_port_default_to_the_published_container_port(db_info, captured):
    # .db_info's own POSTGRES_HOST/PORT are compose-internal and must not win.
    connect(db_info_path=db_info)
    assert captured[0]["host"] == bobcat_db.DEFAULT_HOST
    assert captured[0]["port"] == bobcat_db.DEFAULT_PORT


def test_host_and_port_can_be_overridden_per_call(db_info, captured):
    connect(host="db.example.org", port=5432, db_info_path=db_info)
    assert captured[0]["host"] == "db.example.org"
    assert captured[0]["port"] == "5432"  # normalized to a string


def test_dbname_defaults_to_db_info_but_can_be_overridden(db_info, captured):
    connect(db_info_path=db_info)
    connect(dbname="other", db_info_path=db_info)
    assert captured[0]["dbname"] == "bobcat"
    assert captured[1]["dbname"] == "other"


def test_extra_kwargs_reach_psycopg2(db_info, captured):
    connect(db_info_path=db_info, connect_timeout=3, application_name="probe")
    assert captured[0]["connect_timeout"] == 3
    assert captured[0]["application_name"] == "probe"


def test_an_unreachable_server_is_reported_with_a_hint(db_info, monkeypatch):
    def refuse(**kwargs):
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", refuse)
    with pytest.raises(DBInfoError) as excinfo:
        connect(db_info_path=db_info)
    message = str(excinfo.value)
    assert "connection refused" in message
    assert "docker compose up" in message  # the usual cause, named


# ── connection() context manager ─────────────────────────────────────────────

def test_connection_closes_the_connection_on_exit(db_info, monkeypatch):
    fake = _FakeConn()
    monkeypatch.setattr(psycopg2, "connect", lambda **kwargs: fake)
    with connection(db_info_path=db_info) as conn:
        assert conn is fake
        assert not conn.closed
    assert fake.closed


def test_connection_closes_even_when_the_body_raises(db_info, monkeypatch):
    fake = _FakeConn()
    monkeypatch.setattr(psycopg2, "connect", lambda **kwargs: fake)
    with pytest.raises(ZeroDivisionError):
        with connection(db_info_path=db_info):
            1 / 0
    assert fake.closed


def test_connection_forwards_its_arguments(db_info, captured):
    with connection(role="superuser", db_info_path=db_info):
        pass
    assert captured[0]["user"] == "bobcat_user"
