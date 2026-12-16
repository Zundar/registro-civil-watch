from pathlib import Path

import pytest

from registro_civil_watch.session import (
    SessionStatus, application_id, classify_inbox, match_agenda,
)

INBOX = "https://bpmgob.mec.gub.uy/etapas/inbox"
TITLE = "Inscripción de partidas extranjeras - Trámite exclusivo para titulares de documentos"


def row(stage_id="250001", stage="Agenda", title=TITLE, host=""):
    path = f"{host}/etapas/ejecutar/{stage_id}"
    return f'<tr><td>999</td><td><a href="{path}">{title}</a></td><td>{stage}</td><td><a href="{path}">Realizar</a></td></tr>'


def inbox(*rows):
    return (
        "<table><thead><tr><th>Nro</th><th>Nombre</th><th>Etapa</th><th>Acciones</th></tr>"
        f"</thead><tbody>{''.join(rows)}</tbody></table>"
    )


@pytest.mark.parametrize("location", [
    "https://bpmgob.mec.gub.uy/autenticacion/login_saml",
    "https://mi.iduruguay.gub.uy/login",
    "https://auth.iduruguay.gub.uy/login",
])
def test_login_route_is_recognized_even_with_http_200(location):
    assert classify_inbox(location, 200) == SessionStatus.LOGIN_REQUIRED


def test_network_errors_and_unexpected_pages_are_not_login_required():
    assert classify_inbox(INBOX, None) == SessionStatus.UNAVAILABLE
    assert classify_inbox(INBOX, 503) == SessionStatus.UNAVAILABLE
    assert classify_inbox("https://example.invalid/autenticacion/login_saml", 200) == SessionStatus.UNAVAILABLE
    assert classify_inbox("https://someone@auth.iduruguay.gub.uy/login", 200) == SessionStatus.UNAVAILABLE
    assert classify_inbox("https://auth.iduruguay.gub.uy:8443/login", 200) == SessionStatus.UNAVAILABLE
    assert classify_inbox("https://bpmgob.mec.gub.uy/another", 401) == SessionStatus.UNAVAILABLE
    assert classify_inbox("https://bpmgob.mec.gub.uy/autenticacion/login_saml", 401) == SessionStatus.UNAVAILABLE
    assert classify_inbox(INBOX, 401) == SessionStatus.LOGIN_REQUIRED


def test_agenda_binding_deduplicates_two_links_in_one_row_without_clicking():
    outcome = match_agenda(inbox(row(), row("250002")), "250001", INBOX)
    assert outcome.status == SessionStatus.AGENDA_READY
    assert outcome.agenda_url == "https://bpmgob.mec.gub.uy/etapas/ejecutar/250001"


@pytest.mark.parametrize("rows", [
    (row("250002"),),
    (row(stage="Pago"),),
    (row(title="Inscripción de partidas extranjeras titulares y representantes"),),
    (row(title="Inscripción de títulos extranjeros para titulares"),),
    (row(host="https://example.invalid"),),
    (row(), row()),
])
def test_missing_wrong_or_ambiguous_application_cannot_be_opened(rows):
    outcome = match_agenda(inbox(*rows), "250001", INBOX)
    assert outcome.status == SessionStatus.APPLICATION_UNVERIFIED
    assert outcome.agenda_url is None


def test_application_id_comes_from_env_and_is_not_echoed(monkeypatch, capsys):
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    assert application_id() == "250001"
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("MEC_APPLICATION_ID", "a mock invalid input")
    from registro_civil_watch.config import ConfigError
    with pytest.raises(ConfigError, match="MEC_APPLICATION_ID") as error:
        application_id()
    assert "mock invalid" not in str(error.value)


def test_login_notice_is_persisted_and_only_resume_rechecks_the_inbox(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from registro_civil_watch import session
    from registro_civil_watch.__main__ import main
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import SessionReading

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_text(source.read_text().replace("  enabled: false\n", "  enabled: true\n", 1))
    config = load_config(path)
    calls = []
    readings = iter([
        SessionReading(SessionStatus.LOGIN_REQUIRED),
        SessionReading(SessionStatus.LOGIN_REQUIRED),
        SessionReading(SessionStatus.AGENDA_READY),
        SessionReading(SessionStatus.UNAVAILABLE),
        SessionReading(SessionStatus.AGENDA_READY),
        SessionReading(SessionStatus.LOGIN_REQUIRED),
    ])

    @contextmanager
    def open_fixture(_settings):
        calls.append("inbox")
        if len(calls) == 2:
            raise session.BrowserUnavailable("restarting")
        yield object()

    monkeypatch.setattr(session, "open_browser", open_fixture)
    monkeypatch.setattr(session, "managed_page", lambda *_args: (object(), False))
    monkeypatch.setattr(session, "read_inbox", lambda *_args: next(readings))
    monkeypatch.setattr("registro_civil_watch.browser.time", lambda: 100.0)
    monkeypatch.delenv("MEC_APPLICATION_ID", raising=False)

    expired = session.inspect_session(config)
    assert expired.status == SessionStatus.LOGIN_REQUIRED and expired.announce
    suppressed = session.inspect_session(load_config(path))
    assert suppressed.status == SessionStatus.LOGIN_REQUIRED and not suppressed.announce
    assert calls == ["inbox"]

    from registro_civil_watch.browser import profile_control, set_control
    with profile_control(config.session) as db:
        assert session.inspect_session(config).status == SessionStatus.PAUSED
        set_control(db, "manual", "active")
    assert session.inspect_session(config).status == SessionStatus.PAUSED
    assert calls == ["inbox"]

    assert main(["browser-resume", str(path)]) == 0
    assert session.inspect_session(config).status == SessionStatus.UNAVAILABLE
    retry = session.inspect_session(config)
    assert retry.status == SessionStatus.LOGIN_REQUIRED and not retry.announce
    with profile_control(config.session) as db:
        set_control(db, "manual", "active")
    assert main(["browser-resume", str(path)]) == 0
    recovered = session.inspect_session(config)
    assert recovered.status == SessionStatus.AGENDA_READY and recovered.recovered_at == 100.0
    offline = session.inspect_session(load_config(path))
    assert offline.status == SessionStatus.UNAVAILABLE and offline.recovered_at == 100.0
    session.complete_recovery(config, recovered.recovered_at)
    assert session.inspect_session(config).recovered_at is None
    expired_again = session.inspect_session(config)
    assert expired_again.status == SessionStatus.LOGIN_REQUIRED and expired_again.announce
    assert calls == ["inbox"] * 7


def test_periodic_session_checks_wait_and_recheck_calendar_after_recovery(monkeypatch, tmp_path, capsys):
    from registro_civil_watch import __main__ as cli
    from registro_civil_watch.calendar import CLOSED, UNKNOWN, Reading
    from registro_civil_watch.session import SessionReading

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_text(source.read_text().replace(
        "session:\n", "session:\n  connection: external_cdp\n  cdp_url: http://127.0.0.1:9222\n",
    ))
    outcomes = iter([
        SessionReading(SessionStatus.LOGIN_REQUIRED),
        SessionReading(SessionStatus.LOGIN_REQUIRED, announce=False),
        SessionReading(SessionStatus.LOGIN_REQUIRED),
        SessionReading(SessionStatus.AGENDA_READY, recovered_at=100),
        SessionReading(SessionStatus.AGENDA_READY, recovered_at=100),
    ])
    calls = []
    calendar_results = iter([Reading(UNKNOWN, reason="queue cooldown"), Reading(CLOSED)])

    def sleep(seconds):
        calls.append(seconds)
        if seconds == 600 and calls.count(600) == 5:
            raise KeyboardInterrupt

    def read_calendar(*_args, accept_since=None):
        assert accept_since == 100
        calls.append("calendar")
        return next(calendar_results)

    monkeypatch.setattr(cli, "inspect_session", lambda _config: next(outcomes))
    monkeypatch.setattr(cli.QueueGate, "check", read_calendar)
    monkeypatch.setattr(cli, "complete_recovery", lambda _config, _since: calls.append("complete"))
    monkeypatch.setattr(cli, "sleep", sleep)

    assert cli.main(["session-watch", str(path)]) == 130
    assert calls == [600, 600, 600, "calendar", 600, "calendar", "complete", 600]
    assert capsys.readouterr().out.splitlines() == [
        "LOGIN_REQUIRED", "LOGIN_REQUIRED", "AGENDA_READY", "UNKNOWN (queue cooldown)", "CLOSED",
    ]


@pytest.mark.parametrize(("url", "status", "expected"), [
    (INBOX, 200, SessionStatus.AGENDA_READY),
    ("https://bpmgob.mec.gub.uy/autenticacion/login_saml", 200, SessionStatus.LOGIN_REQUIRED),
    ("http://bpmgob.mec.gub.uy/etapas/inbox", 200, SessionStatus.UNAVAILABLE),
    (INBOX, None, SessionStatus.UNAVAILABLE),
])
def test_read_inbox_only_reads_content_for_the_verified_inbox_route(monkeypatch, url, status, expected):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import read_inbox

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    page = Mock(url=url)
    page.evaluate.return_value = inbox(row())
    page.goto.return_value = SimpleNamespace(status=status) if status is not None else None
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError))

    assert read_inbox(page, config, "250001").status == expected
    page.goto.assert_called_once_with(INBOX, wait_until="domcontentloaded", timeout=15_000)
    assert page.evaluate.call_count == int(expected == SessionStatus.AGENDA_READY)
    if expected == SessionStatus.AGENDA_READY:
        assert page.evaluate.call_args.args[1] == INBOX
        page.evaluate.return_value = None
        assert read_inbox(page, config, "250001").status == SessionStatus.UNAVAILABLE


def test_browser_navigation_failure_is_unavailable_without_an_auth_notice(monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import read_inbox

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    page = Mock()
    page.goto.side_effect = RuntimeError("network failure")
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError))

    assert read_inbox(page, config, "250001").status == SessionStatus.UNAVAILABLE
    page.evaluate.assert_not_called()


def test_session_refuses_a_different_configured_inbox():
    from unittest.mock import Mock
    from registro_civil_watch.config import ConfigError, load_config
    from registro_civil_watch.session import read_inbox

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.calendar.booking_url = "https://other.invalid/etapas/inbox"
    page = Mock()
    with pytest.raises(ConfigError, match="MEC inbox"):
        read_inbox(page, config, "250001")
    page.goto.assert_not_called()


def test_open_agenda_navigates_only_after_the_configured_application_is_verified(monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import open_agenda

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    page = Mock(url=INBOX)
    page.evaluate.return_value = inbox(row())
    page.goto.return_value = SimpleNamespace(status=200)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError))

    assert open_agenda(page, config, "250001").status == SessionStatus.AGENDA_READY
    assert [call.args[0] for call in page.goto.call_args_list] == [
        INBOX, "https://bpmgob.mec.gub.uy/etapas/ejecutar/250001",
    ]

    page.goto.reset_mock()
    page.evaluate.return_value = inbox(row("250002"))
    assert open_agenda(page, config, "250001").status == SessionStatus.APPLICATION_UNVERIFIED
    page.goto.assert_called_once_with(INBOX, wait_until="domcontentloaded", timeout=15_000)


def test_session_open_command_dispatches_one_verified_open(monkeypatch, tmp_path):
    from registro_civil_watch import __main__ as cli

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_text(source.read_text())
    calls = []
    monkeypatch.setattr(cli, "run_session",
                        lambda config, once, open_agenda=False: calls.append((once, open_agenda)) or 0)

    assert cli.main(["session-open", str(path)]) == 0
    assert calls == [(False, True)]


def test_recovery_read_does_not_advance_public_snapshot(monkeypatch, tmp_path, capsys):
    from registro_civil_watch import __main__ as cli
    from registro_civil_watch.calendar import OPEN, Reading
    from registro_civil_watch.config import load_config

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_text(source.read_text())
    config = load_config(path)
    slot = cli.datetime.fromisoformat("2026-12-21T10:00:00-03:00")
    monkeypatch.setattr(cli.QueueGate, "check", lambda *_args, **_kwargs: Reading(OPEN, slots=(slot,)))
    monkeypatch.setattr(cli, "monitor", lambda check, *_args: check())
    monkeypatch.setattr(cli, "complete_recovery", lambda _config, _since: None)

    cli.recheck_calendar(config, 100)
    assert slot.isoformat(timespec="minutes") in capsys.readouterr().out
    assert cli.run_calendar(config, once=False) == 0
    assert slot.isoformat(timespec="minutes") in capsys.readouterr().out


def test_session_check_requires_a_browser_with_manual_handoff(capsys):
    from registro_civil_watch.__main__ import main

    config = Path(__file__).resolve().parents[1] / "config.example.yaml"
    assert main(["session-check", str(config)]) == 2
    assert "external Chrome" in capsys.readouterr().err


def test_relative_application_link_is_resolved_from_inbox():
    html = inbox(row()).replace('/etapas/ejecutar/250001', 'ejecutar/250001')
    assert match_agenda(html, "250001", INBOX).status == SessionStatus.AGENDA_READY


def test_malformed_links_and_rows_with_missing_columns_are_unverified():
    bad_link = inbox(row()).replace('/etapas/ejecutar/250001', 'https://[bad')
    short_row = inbox(row()).replace("<td>Agenda</td>", "")
    assert match_agenda(bad_link, "250001", INBOX).status == SessionStatus.APPLICATION_UNVERIFIED
    assert match_agenda(short_row, "250001", INBOX).status == SessionStatus.APPLICATION_UNVERIFIED
