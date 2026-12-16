from contextlib import contextmanager
import os
from pathlib import Path

import pytest
import yaml

from registro_civil_watch.__main__ import main
from registro_civil_watch.config import ConfigError, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"


def external_config(tmp_path, endpoint="http://127.0.0.1:9222"):
    data = yaml.safe_load(EXAMPLE.read_text())
    data["session"] = {"enabled": True, "connection": "external_cdp", "cdp_url": endpoint}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(data))
    return config


@pytest.mark.parametrize("endpoint", [
    "http://example.invalid:9222",
    "https://127.0.0.1:9222",
    "http://127.0.0.1:0",
    "http://127.0.0.1:9222/json/version",
    "http://user:secret@127.0.0.1:9222",
    "http://127.0.0.1",
    "http://127.0.0.1:9222?token=secret",
])
def test_cdp_configuration_rejects_non_local_or_authenticated_endpoints(tmp_path, endpoint):
    with pytest.raises(ConfigError, match="session"):
        load_config(external_config(tmp_path, endpoint))


def test_browser_command_is_opt_in(capsys):
    assert main(["browser-check", str(EXAMPLE)]) == 2
    assert "Enable session.enabled" in capsys.readouterr().err


def test_owner_handoff_keeps_automation_paused_until_explicit_resume(monkeypatch, tmp_path, capsys):
    from registro_civil_watch import browser

    config = external_config(tmp_path)
    browser_visits = []
    context = object()

    @contextmanager
    def open_fixture(_settings):
        browser_visits.append("open")
        yield context

    monkeypatch.setattr(browser, "open_browser", open_fixture)
    monkeypatch.setattr(browser, "managed_page", lambda supplied, _db: supplied is context)
    monkeypatch.setattr(browser, "probe_javascript", lambda supplied: supplied is context)

    assert main(["browser-handoff", str(config)]) == 0
    assert browser_visits == ["open"]
    assert main(["browser-check", str(config)]) == 2
    assert "under manual control" in capsys.readouterr().err
    assert browser_visits == ["open"]
    assert main(["browser-resume", str(config)]) == 0
    assert main(["browser-check", str(config)]) == 0
    assert browser_visits == ["open", "open"]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX directory permissions")
@pytest.mark.parametrize("symlink", [False, True])
def test_browser_rejects_an_unprotected_profile(tmp_path, capsys, symlink):
    config = external_config(tmp_path)
    profile = tmp_path / "data/chrome"
    profile.parent.mkdir()
    if symlink:
        target = tmp_path / "other-profile"
        target.mkdir(mode=0o700)
        profile.symlink_to(target, target_is_directory=True)
    else:
        profile.mkdir(mode=0o755)

    assert main(["browser-check", str(config)]) == 2
    assert "browser profile" in capsys.readouterr().err
    assert not (profile / "watcher-control.sqlite3").exists()


def test_switching_to_cdp_requires_an_explicit_endpoint(tmp_path):
    path = external_config(tmp_path)
    data = yaml.safe_load(path.read_text())
    del data["session"]["cdp_url"]
    path.write_text(yaml.safe_dump(data))

    with pytest.raises(ConfigError, match="cdp_url"):
        load_config(path)


@pytest.mark.parametrize("connection", ["external_cdp", "local_chromium"])
def test_only_locally_launched_chromium_is_closed(monkeypatch, tmp_path, connection):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    from registro_civil_watch import browser

    config = external_config(tmp_path)
    settings = load_config(config).session
    settings.connection = connection
    context = Mock()
    chromium = Mock()
    chromium.connect_over_cdp.return_value = SimpleNamespace(contexts=[context])
    chromium.launch_persistent_context.return_value = context

    @contextmanager
    def playwright():
        yield SimpleNamespace(chromium=chromium)

    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError, sync_playwright=playwright))

    with browser.open_browser(settings) as opened:
        assert opened is context

    if connection == "external_cdp":
        chromium.connect_over_cdp.assert_called_once_with(
            "http://127.0.0.1:9222", timeout=10_000, no_defaults=True, is_local=False,
        )
        context.close.assert_not_called()
    else:
        chromium.launch_persistent_context.assert_called_once_with(
            settings.profile_path, headless=True, chromium_sandbox=True, accept_downloads=False,
        )
        context.close.assert_called_once()


def test_handoff_reuses_only_the_tab_it_created(tmp_path):
    from unittest.mock import Mock

    from registro_civil_watch import browser

    settings = load_config(external_config(tmp_path)).session
    foreign = Mock(id="other")
    owned = Mock(id="owned")
    context = Mock()
    context.pages = [foreign]
    context.new_page.return_value = owned

    def metadata(page):
        result = Mock()
        result.send.return_value = {"targetInfo": {"targetId": page.id}}
        return result

    context.new_cdp_session.side_effect = metadata
    with browser.profile_control(settings) as db:
        assert browser.managed_page(context, db) is owned
    context.pages.append(owned)
    with browser.profile_control(settings) as db:
        assert browser.managed_page(context, db) is owned
    context.new_page.assert_called_once()
    owned.set_content.assert_called_once()
    foreign.set_content.assert_not_called()
    foreign.close.assert_not_called()


def test_javascript_probe_closes_only_its_own_page():
    from unittest.mock import Mock

    from registro_civil_watch import browser

    context = Mock()
    page = context.new_page.return_value
    browser.probe_javascript(context)

    page.get_by_role.assert_called_once_with("button", name="Check")
    page.get_by_text.assert_called_once_with("JavaScript ready", exact=True)
    page.close.assert_called_once()
