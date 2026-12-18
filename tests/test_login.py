from pathlib import Path

import pytest
import yaml

from registro_civil_watch import __main__ as cli
from registro_civil_watch.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"
LOGIN = "https://mi.iduruguay.gub.uy/login"
INBOX = "https://bpmgob.mec.gub.uy/etapas/inbox"


@pytest.fixture
def saved(monkeypatch, tmp_path):
    for key in ("MEC_APPLICATION_ID", "MEC_USERNAME", "MEC_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    data = yaml.safe_load(EXAMPLE.read_text())
    data["session"] = dict(enabled=True, auto_login=True, document_country="ar", document_type="Pasaporte")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    env = tmp_path / ".env"
    env.write_text("MEC_APPLICATION_ID=123\nMEC_USERNAME=12345678\nMEC_PASSWORD=private test password\n")
    env.chmod(0o600)
    return path


def test_private_credentials(saved, monkeypatch):
    from registro_civil_watch.login import credentials
    env = saved.with_name(".env")
    env.write_text("MEC_USERNAME=123\nMEC_PASSWORD=a=b#c$ d  \n")
    config = load_config(saved)
    assert credentials(config) == ("123", "a=b#c$ d  ")
    assert "a=b#" not in repr(config) + config.model_dump_json()
    monkeypatch.setenv("MEC_PASSWORD", "override")
    assert credentials(load_config(saved))[1] == "override"
    env.chmod(0o644)
    with pytest.raises(ConfigError):
        load_config(saved)


def test_duplicate_secret_does_not_leak(saved, capsys):
    with saved.with_name(".env").open("a") as env:
        env.write("MEC_PASSWORD=second-secret\n")
    assert cli.main(["check-config", str(saved)]) == 2
    assert "second-secret" not in str(capsys.readouterr())


def test_auto_login_once_per_expiry(saved, monkeypatch):
    from registro_civil_watch.session import SessionReading, SessionStatus

    attempts = []
    states = iter(["LOGIN_REQUIRED", "UNAVAILABLE", "LOGIN_REQUIRED", "AGENDA_READY", "LOGIN_REQUIRED"])

    def inspect(*args, **kwargs):
        attempts.append(args[0].session.auto_login)
        return SessionReading(SessionStatus(next(states)))

    def sleep(_):
        if len(attempts) == 5:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "inspect_session", inspect)
    monkeypatch.setattr(cli, "sleep", sleep)
    assert cli.main(["session-watch", str(saved)]) == 130
    assert attempts == [True, False, False, False, True]


def test_login_rechecks_application_after_return(saved, monkeypatch):
    from registro_civil_watch.session import read_inbox, SessionStatus

    sync = pytest.importorskip("playwright.sync_api")
    config = load_config(saved)
    with sync.sync_playwright() as driver:
        try:
            browser = driver.chromium.launch()
        except sync.Error:
            pytest.skip("Chromium unavailable")
        page = browser.new_page()
        visits = []
        def route(request):
            url = request.request.url
            visits.append(url)
            if url == LOGIN:
                html = """<button onclick="this.nextElementSibling.hidden=false">Usuario Gub.uy</button>
                <form hidden onsubmit="event.preventDefault(); if(username.value==='12345678' && pais_emisor.value==='ar' && tipo_documento.value==='Pasaporte') this.nextElementSibling.hidden=false">
                <a onclick="this.nextElementSibling.hidden=false">No tengo documento uruguayo</a><fieldset hidden>
                <select id="pais_emisor"><option value="br">Brasil</option><option value="ar">Argentina</option></select>
                <select id="tipo_documento"><option>DNI</option><option>Pasaporte</option></select></fieldset>
                <input id="username"><button type="submit">Continuar</button></form>
                <form onsubmit="event.preventDefault(); if(this.firstChild.value==='private test password') location.href='""" + INBOX + """'" hidden><input type="password"><button type="submit">Ingresar</button></form>"""
            else:
                html = """<table><thead><tr><th>Nombre</th><th>Etapa</th></tr></thead>
                <tr><td><a href="/etapas/ejecutar/123">Inscripción de partidas extranjeras - Trámite exclusivo para titulares de documentos</a></td><td>Agenda</td></tr></table>"""
            request.fulfill(content_type="text/html; charset=utf-8", body=html)
        page.route("**/*", route)
        goto = page.goto
        monkeypatch.setattr(page, "goto", lambda url, **kw: goto(LOGIN if url == INBOX else url, **kw))
        assert read_inbox(page, config, "123").status == SessionStatus.AGENDA_READY
        assert visits == [LOGIN, INBOX]
        from registro_civil_watch.login import submit_field
        for form in ('method="post" action="https://other.invalid/"', 'method="get"', 'method="post"'):
            goto(LOGIN if form != 'method="post"' else INBOX)
            page.set_content(f'<form {form}><input name="password" type="password"><button type="submit">Ingresar</button></form>')
            assert not submit_field(page, "input", "secret", "Ingresar")
            assert page.locator("input").input_value() == ""
        browser.close()


def test_login_requires_opt_in_and_expected_origin(saved, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from types import SimpleNamespace
    from registro_civil_watch import login, session

    monkeypatch.setattr(login, "credentials", lambda *_: pytest.fail("login file accessed"))
    for url in ("http://mi.iduruguay.gub.uy/login", LOGIN + "/other", "https://mi.iduruguay.gub.uy.invalid/login"):
        assert not login.sign_in(SimpleNamespace(url=url), INBOX, load_config(saved))
    config = load_config(saved)
    config.session.auto_login = False
    page = SimpleNamespace(url=LOGIN, goto=lambda *a, **k: SimpleNamespace(status=200))
    assert session.read_inbox(page, config, "123").status == session.SessionStatus.LOGIN_REQUIRED


def test_mec_saml_redirect_finishes_before_auto_login(saved, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from types import SimpleNamespace
    from unittest.mock import Mock
    from registro_civil_watch import login, session

    saml = "https://bpmgob.mec.gub.uy/autenticacion/login_saml"
    page = Mock(url=saml)
    page.goto.return_value = SimpleNamespace(status=200)

    def redirect(predicate, **kwargs):
        assert not predicate("https://other.invalid/login")
        assert predicate(LOGIN + "?client=test")
        page.url = LOGIN + "?client=test"

    page.wait_for_url.side_effect = redirect
    field = Mock(side_effect=[True, False])
    monkeypatch.setattr(login, "submit_field", field)
    assert session.read_inbox(page, load_config(saved), "123").status == session.SessionStatus.LOGIN_REQUIRED
    assert field.call_count == 2


def test_missing_password_does_not_log_username(saved, capsys):
    saved.with_name(".env").write_text("# private\n\nMEC_USERNAME=private-value\n")
    assert cli.main(["check-config", str(saved)]) == 2
    assert "private-value" not in str(capsys.readouterr())


def test_telegram_uses_same_env_without_exporting(tmp_path, monkeypatch):
    from registro_civil_watch import telegram
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "watch.yaml"
    path.write_text(EXAMPLE.read_text())
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=123:fake\nTELEGRAM_CHAT_ID=-123\n")
    env.chmod(0o600)
    telegram.validate_settings(load_config(path))


def test_env_ignores_comments_and_blanks_and_rejects_malformed_lines():
    from registro_civil_watch.config import parse_env
    assert parse_env(["  # comment", "", "X=value"]) == {"X": "value"}
    for invalid in ("NO_VALUE", "bad-key=value"):
        with pytest.raises(ConfigError):
            parse_env([invalid])
