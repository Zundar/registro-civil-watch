from datetime import datetime
from email.message import Message
from io import BytesIO
from pathlib import Path
import ssl
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

import pytest

from registro_civil_watch.__main__ import main
from registro_civil_watch.calendar import CLOSED, OPEN, UNKNOWN, Reading, parse_calendar
from registro_civil_watch.config import ConfigError, load_config
from registro_civil_watch.monitor import CalendarClient, SnapshotStore, exclusive_watcher, monitor, retry_seconds, tls_context

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"
NOW = datetime(2026, 12, 31, 9, tzinfo=ZoneInfo("America/Montevideo"))
TITLE = "Inscripción Extranjeros Exclusiva para Titulares"
OFFICE = "Oficina Tramite Extranjeros - Av. Uruguay 933"


def page(buttons="", *, office="213", title=TITLE, warning=""):
    return f"""
        <form id="form">
          <h1>{title}</h1>
          <div id="recurso">
            <input type="radio" checked id="location" value="{office}">
            <label for="location">{OFFICE}</label>
          </div>
          {warning}{buttons}
        </form>
    """


def button(label, attributes=""):
    return f'<button class="btn-turno" {attributes}><span>{label}</span></button>'


def warning(attributes=""):
    return f'<div id="form:warnSinCupos" {attributes}>En la oficina seleccionada no hay cupos disponibles</div>'


def parse(html):
    return parse_calendar(html, load_config(EXAMPLE).calendar, NOW)


def test_calendar_checks_visibility_and_rolls_over_the_year():
    html = page(
        button("viernes 1 de enero - 09:30")
        + button("jueves 31 de diciembre - 09:15")
        + button("viernes 1 de enero - 08:30", "disabled")
        + button("viernes 1 de enero - 08:45", 'aria-disabled="true"')
        + '<div hidden>' + button("viernes 1 de enero - 09:00") + '</div>',
        warning=warning('style="display: none"'),
    )

    assert parse(html) == Reading(OPEN, (
        NOW.replace(minute=15),
        NOW.replace(year=2027, month=1, day=1, minute=30),
    ))


@pytest.mark.parametrize(
    ("html", "status"),
    [
        (page(warning=warning()), CLOSED),
        (page(warning=warning('aria-hidden="true"')), UNKNOWN),
        (page(warning=warning(), office="22"), UNKNOWN),
        (page(warning=warning(), title="Otra agenda"), UNKNOWN),
        (page(button("Nuevos cupos")), UNKNOWN),
        (page(button("jueves 31 de diciembre - 08:00")), UNKNOWN),
        (page(button("30 de febrero - 10:00")), UNKNOWN),
        (page(button("jueves 31 de diciembre - 25:00")), UNKNOWN),
        ("<h1>No hay cupos disponibles</h1>", UNKNOWN),
    ],
)
def test_unknown_calendar_is_not_classified_as_closed(html, status):
    assert parse(html).status == status


def test_snapshot_tracks_changed_and_reappearing_slots(tmp_path):
    database = tmp_path / "state.sqlite3"
    one = NOW.replace(minute=15)
    two = NOW.replace(minute=30)
    with SnapshotStore(database, "office 213") as store:
        assert store.record(Reading(OPEN, (one,))).added == (one,)
        assert store.record(Reading(OPEN, (one, two))).added == (two,)
        assert store.record(Reading(UNKNOWN)).added == ()
    with SnapshotStore(database, "office 213") as store:
        assert store.record(Reading(OPEN, (one, two))).added == ()
        assert store.record(Reading(OPEN, (two,))).removed == (one,)
        assert store.record(Reading(OPEN, (one, two))).added == (one,)
        assert store.record(Reading(CLOSED)).removed == (one, two)
        assert store.record(Reading(OPEN, (one,))).added == (one,)


class Response(BytesIO):
    def __init__(self, data, kind="text/html; charset=utf-8"):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = kind


def test_one_verified_get_reads_only_the_expected_response():
    config = load_config(EXAMPLE)
    seen = []
    response = Response(page(warning=warning()).encode())

    def get(request, timeout):
        seen.append((request.full_url, request.method, timeout))
        return response

    client = CalendarClient(config, get=get)
    assert client.check(NOW).status == CLOSED
    assert seen == [(str(config.calendar.url), "GET", config.http.timeout_seconds)]
    assert response.closed
    assert client.context.check_hostname
    assert client.context.verify_mode == ssl.CERT_REQUIRED
    assert not client.context.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)


@pytest.mark.parametrize("error", [URLError("offline"), ssl.SSLError("TLS problem"), TimeoutError()])
def test_network_errors_produce_unknown(error):
    config = load_config(EXAMPLE)

    def get(request, timeout):
        raise error

    assert CalendarClient(config, get=get).check(NOW).status == UNKNOWN


def test_rate_limit_respects_http_date():
    config = load_config(EXAMPLE)
    headers = Message()
    headers["Retry-After"] = "Thu, 31 Dec 2026 12:03:00 GMT"

    def get(request, timeout):
        raise HTTPError(request.full_url, 429, "Too Many Requests", headers, BytesIO())

    result = CalendarClient(config, get=get).check(NOW)
    assert result.status == UNKNOWN
    assert result.retry_after == 180


def test_poll_waits_after_completion_and_backs_off():
    outcomes = iter([Reading(CLOSED), Reading(UNKNOWN), Reading(UNKNOWN, retry_after=240), Reading(CLOSED)])
    delays = []

    def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 4:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        monitor(lambda: next(outcomes), sleep, 60, 180)
    assert delays == [60, 120, 240, 60]


def test_check_once_writes_public_observation_to_the_configured_database(monkeypatch, tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(EXAMPLE.read_text())
    monkeypatch.setattr(CalendarClient, "check", lambda _client, _now: Reading(CLOSED))

    assert main(["check-once", str(config_file)]) == 0
    assert capsys.readouterr().out == "CLOSED\n"
    assert (tmp_path / "data/state.sqlite3").is_file()


@pytest.mark.parametrize(
    ("header", "seconds"),
    [("60", 60), ("000000000060", 60), ("9" * 5_000, 2_147_483_647), ("10000000000", 2_147_483_647), ("", 0), ("invalid", 0)],
)
def test_retry_after_accepts_delta_seconds_without_unbounded_integer_conversion(header, seconds):
    assert retry_seconds(header, NOW) == seconds


@pytest.mark.parametrize("content", ["invalid PEM", None])
def test_invalid_intermediate_file_fails_closed(tmp_path, content):
    path = tmp_path / "intermediate.pem"
    if content is not None:
        path.write_text(content)
    with pytest.raises(ConfigError, match="Cannot load TLS intermediate"):
        tls_context(path)


@pytest.mark.parametrize("root", [False, True])
def test_only_intermediate_cas_are_added_to_system_tls_context(monkeypatch, tmp_path, root):
    path = tmp_path / "intermediate.pem"
    path.write_text("test certificate")
    system_context = SimpleNamespace(verify_flags=0)
    test_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    names = ("one CA", "one CA" if root else "another CA")
    test_context.get_ca_certs = lambda: [{"subject": names[0], "issuer": names[1]}]
    test_context.load_verify_locations = lambda **_kwargs: None
    loaded = []
    system_context.load_verify_locations = lambda *, cadata: loaded.append(cadata)
    monkeypatch.setattr(ssl, "create_default_context", lambda: system_context)
    monkeypatch.setattr(ssl, "SSLContext", lambda _protocol: test_context)

    if root:
        with pytest.raises(ConfigError, match="Cannot load TLS intermediate"):
            tls_context(path)
        assert not loaded
    else:
        assert tls_context(path) is system_context
        assert loaded == ["test certificate"]


@pytest.mark.parametrize("case", ["unexpected type", "oversize", "invalid text", "unknown encoding"])
def test_invalid_http_bodies_are_unknown(case):
    responses = {
        "unexpected type": Response(b"{}", "application/json"),
        "oversize": Response(b" " * 2_097_153),
        "invalid text": Response(b"\xff"),
        "unknown encoding": Response(b"hello", "text/html; charset=unknown"),
    }
    config = load_config(EXAMPLE)
    client = CalendarClient(config, get=lambda _request, **_kwargs: responses[case])

    assert client.check(NOW) == Reading(UNKNOWN, reason="invalid calendar response")


def test_second_watcher_cannot_send_a_request_with_the_same_state_file(monkeypatch, tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(EXAMPLE.read_text())
    calls = []

    def check(_client, _now):
        calls.append("request")
        return Reading(CLOSED)

    monkeypatch.setattr(CalendarClient, "check", check)
    with exclusive_watcher(tmp_path / "data/state.sqlite3"):
        assert main(["check-once", str(config_file)]) == 2

    assert not calls
    assert "already using this state database" in capsys.readouterr().err
    assert main(["check-once", str(config_file)]) == 0
    assert calls == ["request"]
