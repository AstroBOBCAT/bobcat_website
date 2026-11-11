"""Unit tests for the astropy-backed TAP layer in scripts/tap_summary_astropy.py.

No network and no stack: `urllib.request.urlopen` is replaced with fakes that
return canned VOTable documents, so the protocol handling -- QUERY_STATUS,
overflow detection, error bodies, retries -- is tested directly. The statistics
and report rendering are shared with tap_summary.py and covered by
tests/unit/test_tap_summary.py.

Several of these pin down the astropy behaviours recorded as errors in the
script's docstring, so a future refactor can't quietly reintroduce them.
"""
import io
import urllib.error

import pytest

from tap_summary_astropy import (
    DEFAULT_TIMEOUT,
    AstropyTAPService,
    TAPError,
    VOTableResult,
    build_parser,
    connect,
)

# ── canned service responses ─────────────────────────────────────────────────

def _votable(infos: str, table: str = "") -> bytes:
    return (
        '<?xml version="1.0"?>'
        '<VOTABLE version="1.3" xmlns="http://www.ivoa.net/xml/VOTable/v1.3">'
        f"<RESOURCE type=\"results\">{infos}{table}</RESOURCE>"
        "</VOTABLE>"
    ).encode()


_TABLE = (
    "<TABLE>"
    '<FIELD ID="jra_id" name="jra" datatype="double" unit="deg"/>'
    '<FIELD ID="mtot_id" name="mtot" datatype="double" unit="log(Msun)"/>'
    "<DATA><TABLEDATA>"
    "<TR><TD>1.5</TD><TD>8.0</TD></TR>"
    "<TR><TD>2.5</TD><TD>9.0</TD></TR>"
    "</TABLEDATA></DATA>"
    "</TABLE>"
)

OK_RESPONSE = _votable('<INFO name="QUERY_STATUS" value="OK"/>', _TABLE)

# A truncated query reports QUERY_STATUS twice: OK up front, OVERFLOW trailing.
OVERFLOW_RESPONSE = _votable(
    '<INFO name="QUERY_STATUS" value="OK"/>'
    '<INFO name="QUERY_STATUS" value="OVERFLOW"/>',
    _TABLE,
)

# DaCHS's ADQL-error document: valid VOTable, no TABLE, message in the INFO.
ERROR_RESPONSE = _votable(
    '<INFO name="QUERY_STATUS" value="ERROR">'
    "Field query: Could not parse your query: Expected select list, found 'v'"
    "</INFO>"
)

NO_STATUS_RESPONSE = _votable('<INFO name="server" value="DaCHS"/>', _TABLE)


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _urlopen_returning(*bodies):
    """Fake urlopen yielding each body/HTTPError in turn, recording call count."""
    queue = list(bodies)
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request.full_url, request.data, timeout))
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return _FakeResponse(item)

    fake_urlopen.calls = calls
    return fake_urlopen


def _http_error(code, body=b"<html>nginx</html>"):
    return urllib.error.HTTPError(
        url="http://x/tap/sync", code=code, msg="boom", hdrs=None, fp=io.BytesIO(body)
    )


@pytest.fixture
def service():
    return AstropyTAPService("http://x/tap", retries=3)


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch):
    """Keep backoff from actually sleeping during the tests."""
    monkeypatch.setattr("tap_summary_astropy.time.sleep", lambda _s: None)


# ── successful queries ───────────────────────────────────────────────────────

def test_run_sync_returns_a_parsed_table(monkeypatch, service):
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(OK_RESPONSE))
    table = service.run_sync("SELECT 1").to_table()
    assert table.colnames == ["jra", "mtot"]
    assert list(table["jra"]) == [1.5, 2.5]


def test_to_table_prefers_field_names_over_ids():
    # DaCHS sets both name and ID on every FIELD; taking the ID would give
    # 'jra_id' instead of the real column name the report keys off.
    from astropy.io.votable import parse

    result = VOTableResult(votable=parse(io.BytesIO(OK_RESPONSE)))
    assert result.to_table().colnames == ["jra", "mtot"]


def test_unrecognized_log_msun_unit_does_not_break_the_read(monkeypatch, service):
    # astropy parses log(Msun) into a UnrecognizedUnit rather than a real unit;
    # it must still round-trip as a string rather than raising.
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(OK_RESPONSE))
    table = service.run_sync("SELECT 1").to_table()
    assert str(table["mtot"].unit) == "log(Msun)"


def test_query_is_posted_as_form_data(monkeypatch, service):
    # POST, not GET: astropy's URL reader cannot POST, and a long ADQL query
    # would overflow a URL.
    fake = _urlopen_returning(OK_RESPONSE)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    service.run_sync("SELECT TOP 1 x FROM y")
    url, data, timeout = fake.calls[0]
    assert url == "http://x/tap/sync"
    assert b"QUERY=SELECT+TOP+1+x+FROM+y" in data
    assert b"LANG=ADQL" in data and b"REQUEST=doQuery" in data
    assert timeout == DEFAULT_TIMEOUT


def test_maxrec_is_passed_through_when_given(monkeypatch, service):
    fake = _urlopen_returning(OK_RESPONSE)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    service.run_sync("SELECT 1", maxrec=5)
    assert b"MAXREC=5" in fake.calls[0][1]


def test_maxrec_is_omitted_by_default(monkeypatch, service):
    fake = _urlopen_returning(OK_RESPONSE)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    service.run_sync("SELECT 1")
    assert b"MAXREC" not in fake.calls[0][1]


# ── QUERY_STATUS handling ────────────────────────────────────────────────────

def test_overflow_is_detected_from_the_trailing_status(monkeypatch, service):
    # The leading QUERY_STATUS says OK; only the trailing one says OVERFLOW.
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(OVERFLOW_RESPONSE))
    result = service.run_sync("SELECT 1")
    assert result.overflowed is True
    assert len(result.to_table()) == 2


def test_a_plain_ok_response_is_not_flagged_as_overflowed(monkeypatch, service):
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(OK_RESPONSE))
    assert service.run_sync("SELECT 1").overflowed is False


def test_find_query_status_collects_every_status(service):
    from astropy.io.votable import parse

    votable = parse(io.BytesIO(OVERFLOW_RESPONSE))
    assert [v for v, _ in service._find_query_status(votable)] == ["OK", "OVERFLOW"]


def test_adql_error_message_is_surfaced_not_swallowed(monkeypatch, service):
    # The whole reason the response bytes are fetched by hand: this message
    # lives in the body of an HTTP 500 that astropy's Table.read discards.
    monkeypatch.setattr(
        "urllib.request.urlopen", _urlopen_returning(_http_error(500, ERROR_RESPONSE))
    )
    with pytest.raises(TAPError, match="Could not parse your query"):
        service.run_sync("SELECT TOP 2 value FROM bobcat.obs_period")


def test_error_is_raised_before_the_missing_table_is_touched(monkeypatch, service):
    # An error document has no TABLE; reaching for it first would give a bare
    # IndexError('No table found in VOTABLE file.') instead of the diagnostic.
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(ERROR_RESPONSE))
    with pytest.raises(TAPError) as excinfo:
        service.run_sync("SELECT 1")
    assert "No table found" not in str(excinfo.value)


def test_a_response_without_query_status_is_rejected(monkeypatch, service):
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(NO_STATUS_RESPONSE))
    with pytest.raises(TAPError, match="no QUERY_STATUS"):
        service.run_sync("SELECT 1")


def test_a_non_votable_body_is_reported_as_such(monkeypatch, service):
    monkeypatch.setattr(
        "urllib.request.urlopen", _urlopen_returning(b"<html>not a votable</html>")
    )
    with pytest.raises(TAPError, match="could not parse the service response as VOTable"):
        service.run_sync("SELECT 1")


# ── retries ──────────────────────────────────────────────────────────────────

def test_rate_limited_requests_are_retried_until_they_succeed(monkeypatch, service):
    # nginx answers 429 once the 10 r/s budget for /tap is spent, and sends no
    # Retry-After, so the backoff is ours.
    fake = _urlopen_returning(_http_error(429), _http_error(429), OK_RESPONSE)
    monkeypatch.setattr("urllib.request.urlopen", fake)
    assert len(service.run_sync("SELECT 1").to_table()) == 2
    assert len(fake.calls) == 3


def test_retries_are_bounded_and_then_reported(monkeypatch):
    service = AstropyTAPService("http://x/tap", retries=2)
    fake = _urlopen_returning(_http_error(429))
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(TAPError, match="kept failing after 2 retries"):
        service.run_sync("SELECT 1")
    assert len(fake.calls) == 3  # the first attempt plus two retries


def test_backoff_grows_between_attempts(monkeypatch):
    service = AstropyTAPService("http://x/tap", retries=3)
    slept = []
    monkeypatch.setattr("tap_summary_astropy.time.sleep", slept.append)
    monkeypatch.setattr("urllib.request.urlopen", _urlopen_returning(_http_error(503)))
    with pytest.raises(TAPError):
        service.run_sync("SELECT 1")
    assert slept == [0.5, 1.0, 2.0]


def test_an_adql_error_is_not_retried(monkeypatch, service):
    # 500 here means "bad query", not "try again" — retrying wastes the budget.
    fake = _urlopen_returning(_http_error(500, ERROR_RESPONSE))
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(TAPError, match="Could not parse your query"):
        service.run_sync("SELECT 1")
    assert len(fake.calls) == 1


def test_an_unretryable_status_returns_its_body_for_parsing(monkeypatch, service):
    fake = _urlopen_returning(_http_error(404, ERROR_RESPONSE))
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(TAPError, match="Could not parse your query"):
        service.run_sync("SELECT 1")
    assert len(fake.calls) == 1


def test_a_refused_connection_fails_immediately(monkeypatch, service):
    fake = _urlopen_returning(urllib.error.URLError("Connection refused"))
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(TAPError, match="could not reach"):
        service.run_sync("SELECT 1")
    assert len(fake.calls) == 1  # no backoff: the stack is down


def test_retries_can_be_disabled(monkeypatch):
    service = AstropyTAPService("http://x/tap", retries=0)
    fake = _urlopen_returning(_http_error(429))
    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(TAPError):
        service.run_sync("SELECT 1")
    assert len(fake.calls) == 1


# ── construction and CLI ─────────────────────────────────────────────────────

def test_connect_builds_a_service_with_the_requested_settings():
    service = connect("http://x/tap/", retries=7, timeout=12)
    assert service.baseurl == "http://x/tap"  # trailing slash trimmed
    assert (service.retries, service.timeout) == (7, 12)


def test_negative_retries_are_clamped():
    assert AstropyTAPService("http://x/tap", retries=-5).retries == 0


def test_parser_matches_the_pyvo_script_and_adds_timeout(monkeypatch):
    monkeypatch.delenv("BOBCAT_BASE_URL", raising=False)
    args = build_parser().parse_args([])
    assert args.url == "http://localhost"
    assert args.schema == "bobcat"
    assert args.tables is None
    assert args.include_ids is False
    assert args.json is None
    assert args.timeout == DEFAULT_TIMEOUT


def test_parser_reads_the_base_url_from_the_environment(monkeypatch):
    monkeypatch.setenv("BOBCAT_BASE_URL", "https://bobcat.example.org")
    assert build_parser().parse_args([]).url == "https://bobcat.example.org"


def test_main_rejects_a_nonpositive_row_cap(capsys):
    from tap_summary_astropy import main

    assert main(["--max-rows", "0"]) == 2
    assert "--max-rows must be at least 1" in capsys.readouterr().err


def test_main_reports_an_unreachable_service_without_traceback(capsys):
    from tap_summary_astropy import main

    assert main(["--url", "http://localhost:9"]) == 1
    assert "could not reach TAP service" in capsys.readouterr().err
