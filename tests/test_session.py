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


def test_application_id_comes_from_env_and_is_not_echoed(monkeypatch, capsys, tmp_path):
    from registro_civil_watch.config import load_config
    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    assert application_id(config) == "250001"
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("MEC_APPLICATION_ID", "a mock invalid input")
    from registro_civil_watch.config import ConfigError
    with pytest.raises(ConfigError, match="MEC_APPLICATION_ID") as error:
        application_id(config)
    assert "mock invalid" not in str(error.value)


def test_busy_journal_does_not_launch(tmp_path):
    from registro_civil_watch.browser import profile_control
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import inspect_session
    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session.enabled = True
    config.session.profile_path = tmp_path / "state"
    with profile_control(config.session):
        assert inspect_session(config, "123", lambda: pytest.fail("busy")).status == SessionStatus.PAUSED


def test_periodic_session_checks_are_independent(monkeypatch, tmp_path, capsys):
    from registro_civil_watch import __main__ as cli
    from registro_civil_watch.session import SessionReading

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    path.write_text(source.read_text().replace("  enabled: false", "  enabled: true", 1).replace("[console]", "[console, telegram]"))
    outcomes = iter(["LOGIN_REQUIRED", "LOGIN_REQUIRED", "UNAVAILABLE", "LOGIN_REQUIRED", "AGENDA_READY", "LOGIN_REQUIRED"])
    calls = []
    messages = []

    def sleep(seconds):
        calls.append(seconds)
        if len(calls) == 6:
            raise KeyboardInterrupt

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(cli.telegram, "send", lambda config, text: messages.append(text) or True)
    monkeypatch.setattr(cli, "inspect_session", lambda *_a, **_kw: SessionReading(SessionStatus(next(outcomes))))
    monkeypatch.setattr(cli, "calendar_reader", lambda *_: pytest.fail("unexpected calendar check"))
    monkeypatch.setattr(cli, "sleep", sleep)
    assert cli.main(["session-watch", str(path)]) == 130
    assert calls == [3600, 3600, 600, 3600, 600, 3600]
    assert len(messages) == 3 and messages[0] == messages[2] != messages[1]
    assert capsys.readouterr().out.splitlines() == [
        "LOGIN_REQUIRED", "UNAVAILABLE", "LOGIN_REQUIRED", "AGENDA_READY", "LOGIN_REQUIRED",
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
    page.wait_for_function.return_value.json_value.return_value = []
    def goto(url, **kwargs):
        page.url = url
        return SimpleNamespace(status=200)
    page.goto.side_effect = goto
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError))

    assert open_agenda(page, config, "250001").status == SessionStatus.QUESTION_UNRESOLVED
    assert [call.args[0] for call in page.goto.call_args_list] == [
        INBOX, "https://bpmgob.mec.gub.uy/etapas/ejecutar/250001",
    ]

    page.goto.reset_mock()
    page.evaluate.return_value = inbox(row("250002"))
    assert open_agenda(page, config, "250001").status == SessionStatus.APPLICATION_UNVERIFIED
    page.goto.assert_called_once_with(INBOX, wait_until="domcontentloaded", timeout=15_000)


@pytest.mark.parametrize(("question", "allowed", "answer", "status"), [
    ("¿Cuánto es 9 dividido entre 3?", True, "3", SessionStatus.AGENDA_FILLED),
    ("¿Cuánto es 9 menos 9?", False, "0", SessionStatus.AGENDA_FILLED),
    ("Unknown", False, None, SessionStatus.QUESTION_UNRESOLVED),
    ("No key", True, None, SessionStatus.QUESTION_UNRESOLVED),
    ("Blank key", True, None, SessionStatus.QUESTION_UNRESOLVED),
    ("¿Cuál es el número que viene antes del 1?", True, "0", SessionStatus.AGENDA_FILLED),
    ("¿Cuántas patas tiene un perro?", True, "4", SessionStatus.AGENDA_FILLED),
    ("Ambiguous", True, None, SessionStatus.QUESTION_UNRESOLVED),
    ("Changed", True, None, SessionStatus.QUESTION_UNRESOLVED),
    ("Failure", True, None, SessionStatus.AI_UNAVAILABLE),
])
def test_agenda_answers(monkeypatch, tmp_path, question, allowed, answer, status):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from registro_civil_watch import ai
    from registro_civil_watch.config import load_config
    from registro_civil_watch.session import open_agenda

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session.profile_path = tmp_path / "chrome"
    assert config.session.openai_model == "gpt-4.1-mini"
    if not allowed:
        config.session.openai_model = None
    monkeypatch.setenv("OPENAI_API_KEY", {"No key": "", "Blank key": "  "}.get(question, "test"))
    page = Mock()
    def goto(url, **kwargs):
        page.url = url
        return Mock(status=200)
    page.goto.side_effect = goto
    page.evaluate.return_value = inbox(row())
    page.wait_for_function.return_value.json_value.return_value = [["119093", question]]
    if question == "Changed":
        page.wait_for_function.return_value.json_value.side_effect = [[["119093", question]], [["119093", "new"]]]
    field = page.locator.return_value
    field.count.return_value = 1
    field.input_value.return_value = ""
    errors = {"Failure": ai.AIUnavailable, "Ambiguous": ai.InvalidAnswer}
    ask = Mock(return_value="4", side_effect=errors.get(question))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError))
    monkeypatch.setattr(ai, "ask", ask)
    assert open_agenda(page, config, "250001").status == status
    if question in {"¿Cuántas patas tiene un perro?", "Ambiguous", "Changed", "Failure"}:
        ask.assert_called_once_with(question, config)
    else:
        ask.assert_not_called()
    if answer is None:
        field.fill.assert_not_called()
    else:
        field.fill.assert_called_once_with(answer)
        assert (tmp_path / "chrome.agenda.txt").read_text().endswith(f"\t{answer}\n")



def test_session_open_command_dispatches_one_verified_open(monkeypatch, tmp_path):
    from registro_civil_watch import __main__ as cli

    source = Path(__file__).resolve().parents[1] / "config.example.yaml"
    path = tmp_path / "config.yaml"
    path.write_text(source.read_text().replace("  enabled: false", "  enabled: true", 1))
    monkeypatch.setenv("MEC_APPLICATION_ID", "250001")
    calls = []
    monkeypatch.setattr(cli, "run_session",
                        lambda config, stage_id, once, open_agenda=False: calls.append((once, open_agenda)) or 0)

    assert cli.main(["session-open", str(path)]) == 0
    assert calls == [(False, True)]


def test_session_check_requires_enabled_browser(capsys):
    from registro_civil_watch.__main__ import main

    config = Path(__file__).resolve().parents[1] / "config.example.yaml"
    assert main(["session-check", str(config)]) == 2
    assert "session.enabled" in capsys.readouterr().err


def test_relative_application_link_is_resolved_from_inbox():
    html = inbox(row()).replace('/etapas/ejecutar/250001', 'ejecutar/250001')
    assert match_agenda(html, "250001", INBOX).status == SessionStatus.AGENDA_READY


def test_malformed_links_and_rows_with_missing_columns_are_unverified():
    bad_link = inbox(row()).replace('/etapas/ejecutar/250001', 'https://[bad')
    short_row = inbox(row()).replace("<td>Agenda</td>", "")
    assert match_agenda(bad_link, "250001", INBOX).status == SessionStatus.APPLICATION_UNVERIFIED
    assert match_agenda(short_row, "250001", INBOX).status == SessionStatus.APPLICATION_UNVERIFIED
