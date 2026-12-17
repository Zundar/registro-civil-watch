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
    from registro_civil_watch import login

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache/ms-playwright"))
    monkeypatch.setenv("HOME", str(tmp_path))
    data = yaml.safe_load(EXAMPLE.read_text())
    data["session"] = dict(enabled=True, auto_login=True, connection="external_cdp", cdp_url="http://127.0.0.1:9222")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    document = iter(["ar", "Pasaporte"])
    monkeypatch.setattr("builtins.input", lambda _: next(document))
    answers = iter(["12345678", "private test password"])
    monkeypatch.setattr(login, "getpass", lambda _: next(answers))
    assert cli.main(["login-save", str(path)]) == 0
    return path


def test_private_credentials(saved, capsys, monkeypatch):
    from registro_civil_watch import login

    assert "private test password" not in str(capsys.readouterr())
    path = login.credentials_path()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert login.credentials()[:2] == ("ar", "Pasaporte")
    with monkeypatch.context() as scoped:
        real_stat = login.os.fstat
        def other_owner(fd):
            info = list(real_stat(fd))
            info[4] += 1
            return login.os.stat_result(info)
        scoped.setattr(login.os, "fstat", other_owner)
        with pytest.raises(ConfigError):
            login.credentials()
    path.chmod(0o644)
    with pytest.raises(ConfigError):
        login.credentials()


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


def test_invalid_login_never_replaces_secret(saved, monkeypatch):
    from registro_civil_watch import login

    path = login.credentials_path()
    before = path.read_bytes()
    monkeypatch.setattr("builtins.input", lambda _: "uy")
    assert cli.main(["login-save", str(saved)]) == 2
    assert path.read_bytes() == before
    path.unlink()
    path.symlink_to(saved)
    with pytest.raises(ConfigError):
        login.credentials()


def test_login_requires_opt_in_and_expected_origin(saved, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from types import SimpleNamespace
    from registro_civil_watch import login, session

    monkeypatch.setattr(login, "credentials", lambda: pytest.fail("login file accessed"))
    for url in ("http://mi.iduruguay.gub.uy/login", LOGIN + "/other", "https://mi.iduruguay.gub.uy.invalid/login"):
        assert not login.sign_in(SimpleNamespace(url=url), INBOX)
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
