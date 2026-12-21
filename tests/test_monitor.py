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
from registro_civil_watch.monitor import CalendarClient, SnapshotStore, monitor, queue_key, retry_seconds, tls_context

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


def test_same_queue_cannot_send_concurrent_requests_with_different_state_files(monkeypatch, tmp_path, capsys):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(EXAMPLE.read_text())
    second.write_text(EXAMPLE.read_text().replace("data/state.sqlite3", "other/state.sqlite3"))
    calls = []

    def check(_client, _now):
        assert not calls
        calls.append("request")
        assert main(["check-once", str(second)]) == 1
        assert main(["run", str(second)]) == 130
        return Reading(CLOSED)

    def stop_after_backoff(seconds):
        assert seconds == 120
        raise KeyboardInterrupt

    monkeypatch.setattr("registro_civil_watch.__main__.sleep", stop_after_backoff)
    monkeypatch.setattr(CalendarClient, "check", check)
    assert main(["check-once", str(first)]) == 0
    assert calls == ["request"]
    assert "queue request already in progress" in capsys.readouterr().out
    assert main(["check-once", str(second)]) == 1
    assert calls == ["request"]


def test_queue_cooldown_survives_restart(monkeypatch, tmp_path):
    from registro_civil_watch.monitor import QueueGate

    clock = iter([100, 100, 101, 170, 170, 171, 172])
    monkeypatch.setattr("registro_civil_watch.monitor.time", lambda: next(clock))
    gate = QueueGate(tmp_path, "test", 60)

    assert gate.check(lambda _now: Reading(CLOSED), NOW).status == CLOSED
    assert gate.check(None, NOW).status == UNKNOWN
    assert gate.check(lambda _now: Reading(CLOSED), NOW).status == CLOSED
    restarted = QueueGate(tmp_path, "test", 60)
    assert restarted.check(None, NOW).status == UNKNOWN


def test_partial_payload_and_ambiguous_times_preserve_the_previous_snapshot(tmp_path):
    first = button("viernes 1 de enero - 09:30")
    second = button("viernes 1 de enero - 09:45")
    previous = parse(page(first + second))
    response = Response(page(first).encode())
    response.headers["Content-Length"] = str(len(page(first + second).encode()))
    config = load_config(EXAMPLE)
    client = CalendarClient(config, get=lambda _req, **_kw: response)

    with SnapshotStore(tmp_path / "state.sqlite3", "office 213") as store:
        store.record(previous)
        partial = client.check(NOW)
        ambiguous = parse(page(first + button("horario no reconocido")))
        assert partial.status == ambiguous.status == UNKNOWN
        store.record(partial)
        store.record(ambiguous)
        assert store.record(previous).added == ()


def test_old_style_retry_after_is_interpreted_as_utc():
    assert retry_seconds("Thu Dec 31 12:03:00 2026", NOW) == 180


def test_warnings_hidden_inside_visible_wrappers_do_not_close_the_snapshot():
    html = page(warning='<div id="form:warnSinCupos"><span hidden>No hay cupos disponibles</span></div>')
    assert parse(html).status == UNKNOWN


def test_cli_continuously_reports_new_times_and_applies_backoff(monkeypatch, tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(EXAMPLE.read_text())
    first = NOW.replace(minute=15)
    second = NOW.replace(minute=30)
    outcomes = iter([Reading(OPEN, (first,)), Reading(OPEN, (first, second)), Reading(UNKNOWN)])
    delays = []
    clock = [1_700_000_000.0]

    def stop_after_three(seconds):
        delays.append(seconds)
        clock[0] += seconds
        if len(delays) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr("registro_civil_watch.__main__.sleep", stop_after_three)
    monkeypatch.setattr("registro_civil_watch.monitor.time", lambda: clock[0])
    monkeypatch.setattr(CalendarClient, "check", lambda _client, _now: next(outcomes))

    assert main(["run", str(config_file)]) == 130
    assert delays == [60, 60, 120]
    assert capsys.readouterr().out.splitlines() == [
        "OPEN", "  2026-12-31T09:15-03:00",
        "OPEN", "  2026-12-31T09:30-03:00",
        "UNKNOWN",
    ]


@pytest.mark.parametrize(
    "label", ["jueves 31 de diciembre - 09:30", "31 de diciembre - 09:30"],
)
def test_after_new_year_an_unverified_label_is_not_moved_a_year_forward(label):
    calendar = load_config(EXAMPLE).calendar
    january = NOW.replace(year=2027, month=1, day=1)
    old_label = page(button(label))

    assert parse_calendar(old_label, calendar, january).status == UNKNOWN


def test_retry_after_survives_cli_restart(monkeypatch, tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(EXAMPLE.read_text())
    calls = []

    def blocked(_client, _now):
        calls.append("request")
        return Reading(UNKNOWN, retry_after=120, reason="HTTP 429")

    monkeypatch.setattr(CalendarClient, "check", blocked)
    assert main(["check-once", str(config_file)]) == 1
    assert main(["check-once", str(config_file)]) == 1
    assert calls == ["request"]
    assert "queue cooldown" in capsys.readouterr().out


def test_queue_identity_uses_sae_parameters_regardless_of_query_order(tmp_path):
    first = load_config(EXAMPLE)
    changed = tmp_path / "config.yaml"
    changed.write_text(EXAMPLE.read_text().replace("?e=9&a=82", "?unused=1&a=82&e=9"))
    assert queue_key(first) == queue_key(load_config(changed))


def test_explicit_year_can_be_verified_without_a_weekday():
    assert parse(page(button("1 de enero de 2027 - 09:30"))).slots == (
        NOW.replace(year=2027, month=1, day=1, minute=30),
    )


def test_history_and_pending_alerts_survive_restart(tmp_path):
    path = tmp_path / "state.sqlite3"
    alerts = load_config(EXAMPLE).notifications
    opened = Reading(OPEN, slots=(NOW,))
    with SnapshotStore(path, "office") as store:
        store.record(opened, alerts)
        store.record(Reading(UNKNOWN), alerts)
    with SnapshotStore(path, "office", history_days=1) as store:
        store.record(opened, alerts)
        assert len(store.pending_slots()) == 1
        store.record(Reading(CLOSED), alerts)
        assert not store.pending_slots()
        store.record(opened, alerts)
        assert len(store.pending_slots()) == 1
        assert store.db.execute("SELECT event FROM slot_history ORDER BY id").fetchall() == [
            ("added",), ("removed",), ("added",),
        ]
        with store.db:
            store.db.execute("UPDATE slot_history SET observed_at = observed_at - 90000 WHERE id < 3")
        store.record(opened, alerts)
        assert store.db.execute("SELECT id FROM slot_history").fetchall() == [(3,)]


def test_telegram_retries_only_current_slots(monkeypatch, tmp_path, capsys):
    import json
    from registro_civil_watch import __main__ as cli

    path = tmp_path / "config.yaml"
    path.write_text(EXAMPLE.read_text().replace("[console]", "[telegram]"))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert main(["check-config", str(path)]) == 2
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-42")
    monkeypatch.setenv("TELEGRAM_MESSAGE_THREAD_ID", "7")
    opened = Reading(OPEN, slots=(NOW,))
    readings = iter([opened, Reading(UNKNOWN), opened, opened, opened, Reading(CLOSED)])
    monkeypatch.setattr(cli, "calendar_reader", lambda config: lambda: next(readings))
    monkeypatch.setattr(cli, "monitor", lambda check, *_: [check() for _ in range(5)])
    sent = []

    def post(request, timeout):
        sent.append(json.loads(request.data))
        if len(sent) == 1:
            raise URLError(request.full_url)
        return BytesIO(b'{"ok":true}')

    monkeypatch.setattr(cli.telegram, "build_opener", lambda *_: SimpleNamespace(open=post))
    assert main(["check-once", str(path)]) == 0
    assert not sent
    assert main(["run", str(path)]) == 0
    assert len(sent) == 2 and sent[0] == sent[1]
    assert sent[0]["chat_id"] == "-42" and sent[0]["message_thread_id"] == 7
    assert "31.12.2026 09:00" in sent[0]["text"]
    assert "123:fake" not in capsys.readouterr().err


@pytest.mark.parametrize("mode,command,expected", [
    ("auto_reserve", "run", ["250001"]),
    ("notify_only", "run", []),
    ("auto_reserve", "check-once", []),
])
def test_agent_only_for_new_public_opening(tmp_path, monkeypatch, mode, command, expected):
    from registro_civil_watch import __main__ as cli

    path = tmp_path / "config.yaml"
    path.write_text(EXAMPLE.read_text().replace("notify_only", mode).replace("  enabled: false", "  enabled: true"))
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    calls = []
    monkeypatch.setattr(cli.agent, "on_opening", lambda _, target: calls.append(target))
    opened = Reading(OPEN, slots=(NOW,))
    states = iter([opened] if command == "check-once" else [Reading(CLOSED), opened, opened, Reading(UNKNOWN), opened])
    monkeypatch.setattr(cli, "calendar_reader", lambda config: lambda: next(states))
    monkeypatch.setattr(cli, "monitor", lambda check, *_: [check() for _ in range(5)])
    assert cli.main([command, str(path)]) == 0
    assert calls == expected


def test_agent_runs_in_background_and_coalesces_new_slots(tmp_path, monkeypatch):
    from threading import Event
    from registro_civil_watch import __main__ as cli

    config = load_config(EXAMPLE)
    config.state.database = tmp_path / "calendar.db"
    config.booking.mode = "auto_reserve"
    config.session.enabled = True
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    started, finish = Event(), Event()
    calls = []

    def work(*_):
        calls.append(1)
        started.set()
        finish.wait(5)

    def watch(check, *_):
        check()
        assert started.wait(3)
        try:
            assert check().status == OPEN
            assert calls == [1]
        finally:
            finish.set()

    readings = iter([Reading(OPEN, slots=(NOW,)), Reading(OPEN, slots=(NOW, NOW.replace(hour=11)))])
    monkeypatch.setattr(cli, "calendar_reader", lambda *_: lambda: next(readings))
    monkeypatch.setattr(cli.agent, "on_opening", work)
    monkeypatch.setattr(cli, "monitor", watch)
    assert cli.run_calendar(config, False) == 0
    assert calls == [1]


def test_missing_issuer_recovers_once_and_reuses_context(monkeypatch):
    from registro_civil_watch import monitor as m

    error = ssl.SSLCertVerificationError()
    error.verify_code = 20
    calls = []
    def get(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise URLError(error)
        return Response(page(warning=warning()).encode())

    client = CalendarClient(load_config(EXAMPLE), get=get)
    refreshed = []
    monkeypatch.setattr(m, "refresh_issuer", lambda context, timeout: refreshed.append((context, timeout)), raising=False)
    assert client.check(NOW).status == CLOSED
    assert client.check(NOW).status == CLOSED
    assert refreshed == [(client.context, client.config.http.timeout_seconds)]
    assert calls == [str(client.config.calendar.url)] * 3


@pytest.mark.parametrize("code,host,attempts", [
    (20, "sae.mec.gub.uy", 2), (21, "sae.mec.gub.uy", 2),
    (10, "sae.mec.gub.uy", 1), (62, "sae.mec.gub.uy", 1), (20, "other.invalid", 1),
])
def test_issuer_retry_is_scoped_and_bounded(monkeypatch, code, host, attempts):
    config = load_config(EXAMPLE)
    config.calendar.url = config.calendar.url.__class__(f"https://{host}/")
    error = ssl.SSLCertVerificationError()
    error.verify_code = code
    calls = []

    def get(request, timeout):
        calls.append(request)
        raise URLError(error)

    monkeypatch.setattr("registro_civil_watch.monitor.refresh_issuer", lambda *_: None)
    result = CalendarClient(config, get=get).check(NOW)
    assert result == Reading(UNKNOWN, reason="TLS verification failed")
    assert len(calls) == attempts


@pytest.mark.parametrize("case", ["valid", "root", "non-ca", "wrong-key", "oversize", "foreign-url", "broken"])
def test_auto_issuer(monkeypatch, case):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from registro_civil_watch import monitor as m

    key = ec.generate_private_key(ec.SECP256R1())
    ca = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Intermediate")])
    other = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Other")])
    base = (x509.CertificateBuilder().serial_number(1).public_key(key.public_key())
            .not_valid_before(datetime(2026, 1, 1)).not_valid_after(datetime(2028, 1, 1)))
    issuer = (base.subject_name(ca).issuer_name(ca if case == "root" else other)
              .add_extension(x509.BasicConstraints(ca=case != "non-ca", path_length=None), True)
              .sign(key, hashes.SHA256()))
    url = "test.repository.certum.pl/issuer.cer"
    aia = x509.AuthorityInformationAccess([x509.AccessDescription(
        x509.AuthorityInformationAccessOID.CA_ISSUERS,
        x509.UniformResourceIdentifier("http://" + url + (".invalid" if case == "foreign-url" else "")))])
    leaf = (base.subject_name(other).issuer_name(ca).add_extension(aia, False)
            .sign(ec.generate_private_key(ec.SECP256R1()) if case == "wrong-key" else key, hashes.SHA256()))
    der = issuer.public_bytes(serialization.Encoding.DER)
    data = {"oversize": b"x" * 65537, "broken": b"invalid"}.get(case, der)
    requests = []

    def download(address, timeout):
        requests.append((address, timeout))
        return Response(data)

    def certificate(address, timeout):
        assert address == ("sae.mec.gub.uy", 443) and timeout == 15
        return leaf.public_bytes(serialization.Encoding.PEM).decode()

    monkeypatch.setattr(ssl, "get_server_certificate", certificate)
    monkeypatch.setattr(m, "build_opener", lambda handler: SimpleNamespace(open=download))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if case == "valid":
        m.refresh_issuer(context, 15)
        assert context.get_ca_certs(binary_form=True) == [der]
    else:
        with pytest.raises(URLError):
            m.refresh_issuer(context, 15)
        assert not context.get_ca_certs()
    assert requests == ([] if case == "foreign-url" else [("https://" + url, 15)])
