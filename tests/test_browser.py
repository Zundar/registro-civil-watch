from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from registro_civil_watch import __main__ as cli
from registro_civil_watch import session
from registro_civil_watch.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"


def enabled(tmp_path):
    path = tmp_path / "watch.yaml"
    path.write_text(EXAMPLE.read_text().replace("  enabled: false", "  enabled: true"))
    return path


def test_clean_browser_per_launch_one_page_across_polls(tmp_path, monkeypatch):
    path = enabled(tmp_path)
    monkeypatch.delenv("MEC_APPLICATION_ID", raising=False)
    env = tmp_path / ".env"
    env.write_text("MEC_APPLICATION_ID=250001\n")
    env.chmod(0o600)
    pages, closed, checks = [], [], []

    @contextmanager
    def launch():
        page = Mock(url="about:blank")
        pages.append(page)
        try:
            yield page
        finally:
            closed.append(page)

    def read(page, config, stage):
        checks.append((page, stage))
        return session.SessionReading(session.SessionStatus.AGENDA_READY)

    def wait(seconds):
        env.write_text("MEC_APPLICATION_ID=250002\n")
        if len(checks) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "open_browser", launch)
    monkeypatch.setattr(session, "read_inbox", read)
    monkeypatch.setattr(cli, "sleep", wait)
    assert cli.main(["session-watch", str(path)]) == 130
    assert cli.main(["session-check", str(path)]) == 0
    assert checks == [(pages[0], "250001"), (pages[0], "250001"), (pages[1], "250002")]
    assert closed == pages


def test_chromium_does_not_retain_cookies():
    pytest.importorskip("playwright.sync_api")
    from registro_civil_watch.browser import open_browser
    with open_browser() as page:
        page.context.add_cookies([dict(name="test", value="one", url="https://example.invalid")])
        assert page.context.cookies()
    assert page.is_closed()
    with open_browser() as other:
        assert not other.context.cookies()


def test_browser_command_is_opt_in(capsys):
    assert cli.main(["browser-check", str(EXAMPLE)]) == 2
    assert "session.enabled" in capsys.readouterr().err


@pytest.mark.parametrize("content", ["", "MEC_APPLICATION_ID=bad", "MEC_APPLICATION_ID=1\nMEC_APPLICATION_ID=2"])
def test_invalid_application_stops_before_launch(tmp_path, monkeypatch, content):
    monkeypatch.delenv("MEC_APPLICATION_ID", raising=False)
    (tmp_path / ".env").write_text(content)
    (tmp_path / ".env").chmod(0o600)
    assert cli.main(["session-check", str(enabled(tmp_path))]) == 2


def test_retired_cdp_config_is_rejected(tmp_path):
    path = enabled(tmp_path)
    path.write_text(path.read_text().replace("session:\n", "session:\n  connection: external_cdp\n"))
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("symlink", [False, True])
def test_state_directory_must_be_private(tmp_path, monkeypatch, symlink):
    path = enabled(tmp_path)
    state = tmp_path / "data/chrome"
    state.parent.mkdir()
    if symlink:
        state.symlink_to(tmp_path, target_is_directory=True)
    else:
        state.mkdir(mode=0o755)
        state.chmod(0o755)
    monkeypatch.setenv("MEC_APPLICATION_ID", "123")
    monkeypatch.setattr(cli, "open_browser", lambda: pytest.fail("unsafe state"))
    assert cli.main(["session-check", str(path)]) == 2


def test_no_env_file_stops_before_launch(tmp_path, monkeypatch):
    monkeypatch.delenv("MEC_APPLICATION_ID", raising=False)
    monkeypatch.setattr(cli, "open_browser", lambda: pytest.fail("missing application"))
    assert cli.main(["session-check", str(enabled(tmp_path))]) == 2
