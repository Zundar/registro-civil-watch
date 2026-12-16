from contextlib import contextmanager
import os
import socket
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
    monkeypatch.setattr(browser, "managed_page", lambda supplied, _db: (supplied, False))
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

    shutdown = []

    @contextmanager
    def playwright():
        yield SimpleNamespace(chromium=chromium)
        shutdown.append("driver")

    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError, sync_playwright=playwright))

    @contextmanager
    def local_transport(_endpoint):
        yield "ws://127.0.0.1:12345/devtools/browser/neutral"
        shutdown.append("relay")

    monkeypatch.setattr(browser, "cdp_transport", local_transport)
    with browser.open_browser(settings) as opened:
        assert opened is context

    if connection == "external_cdp":
        chromium.connect_over_cdp.assert_called_once_with(
            "ws://127.0.0.1:12345/devtools/browser/neutral", timeout=10_000, no_defaults=True, is_local=False,
        )
        context.close.assert_not_called()
        assert shutdown == ["driver", "relay"]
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
        assert browser.managed_page(context, db) == (owned, True)
    context.pages.append(owned)
    with browser.profile_control(settings) as db:
        assert browser.managed_page(context, db) == (owned, False)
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


@pytest.mark.parametrize("destination", [
    "ws://example.invalid:9222",
    "ws://127.0.0.2:9222",
    "ws://127.0.0.1:9223",
    "wss://127.0.0.1:9222",
    "ws://owner:secret@127.0.0.1:9222",
])
def test_cdp_discovery_rejects_other_destinations(monkeypatch, destination):
    from registro_civil_watch import cdp

    path = "/devtools/browser/61f9e154-82a9-4e40-8ded-294718bfbe7f"
    monkeypatch.setattr(cdp, "version_document", lambda _address: {"webSocketDebuggerUrl": destination + path})
    with pytest.raises(ConfigError, match="loopback"):
        cdp.discover("http://127.0.0.1:9222")


@pytest.mark.parametrize("created", [False, True])
def test_failed_handoff_commit_reports_nothing_and_cleans_only_a_new_tab(monkeypatch, tmp_path, capsys, created):
    import sqlite3
    from unittest.mock import Mock

    from registro_civil_watch import browser

    class DiskFull(sqlite3.Connection):
        def __exit__(self, *_args):
            self.rollback()
            raise sqlite3.OperationalError("disk full")

    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **kwargs, factory=DiskFull))
    page = Mock()

    @contextmanager
    def open_fixture(_settings):
        yield object()

    monkeypatch.setattr(browser, "open_browser", open_fixture)
    monkeypatch.setattr(browser, "managed_page", lambda *_args: (page, created))

    assert main(["browser-handoff", str(external_config(tmp_path))]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "browser control state" in output.err
    assert page.close.call_count == int(created)


@pytest.mark.parametrize("status", [101, 302])
def test_websocket_bridge_forwards_only_an_upgrade_without_redirect(monkeypatch, status):
    from urllib.parse import urlsplit
    from unittest.mock import Mock

    from registro_civil_watch import cdp

    target = urlsplit("ws://127.0.0.1:9222/devtools/browser/test")
    client = Mock()
    client.recv.side_effect = [b"GET /devtools/browser/test HTTP/1.1\r\n", b"Host: 127.0.0.1:1234\r\n\r\n"]
    backend = Mock()
    backend.recv.return_value = f"HTTP/1.1 {status} Test\r\nLocation: https://example.invalid\r\n\r\n".encode()
    forward = Mock()
    monkeypatch.setattr(cdp, "relay_bytes", forward)

    cdp.forward_upgrade(client, backend, target)

    assert b"Host: 127.0.0.1:9222\r\n" in backend.sendall.call_args.args[0]
    if status == 101:
        client.sendall.assert_called_once()
        forward.assert_called_once_with(client, backend)
    else:
        client.sendall.assert_not_called()
        forward.assert_not_called()


def test_incomplete_websocket_upgrade_is_rejected():
    from unittest.mock import Mock

    from registro_civil_watch import cdp

    peer = Mock()
    peer.recv.side_effect = [b"GET /devtools/", b""]
    with pytest.raises(ValueError, match="upgrade"):
        cdp.read_upgrade(peer)


def test_websocket_bridge_passes_frames_both_directions():
    import socket
    from threading import Thread

    from registro_civil_watch import cdp

    sender, left = socket.socketpair()
    right, receiver = socket.socketpair()
    with sender, left, right, receiver:
        sender.settimeout(2)
        receiver.settimeout(2)
        thread = Thread(target=cdp.relay_bytes, args=(left, right), daemon=True)
        thread.start()
        sender.sendall(b"first frame")
        assert receiver.recv(64) == b"first frame"
        receiver.sendall(b"reply frame")
        assert sender.recv(64) == b"reply frame"
        sender.shutdown(socket.SHUT_WR)
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize("status", [200, 302])
def test_cdp_discovery_accepts_only_the_exact_local_browser_endpoint(monkeypatch, status):
    from unittest.mock import Mock

    from registro_civil_watch import cdp

    endpoint = "http://127.0.0.1:00080"
    path = "/devtools/browser/61f9e154-82a9-4e40-8ded-294718bfbe7f"
    body = ('{"webSocketDebuggerUrl":"ws://127.0.0.1' + path + '"}').encode()
    client, server = socket.socketpair()
    with server, client:
        server.sendall(f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        connect = Mock(return_value=client)
        monkeypatch.setattr(socket, "create_connection", connect)
        if status == 200:
            assert cdp.discover(endpoint).geturl() == "ws://127.0.0.1:80" + path
        else:
            with pytest.raises(ConfigError, match="loopback"):
                cdp.discover(endpoint)
        connect.assert_called_once_with(("127.0.0.1", 80), timeout=5)
        assert server.recv(4096).startswith(b"GET /json/version HTTP/1.1\r\n")


def test_each_read_shares_the_same_discovery_deadline(monkeypatch):
    from unittest.mock import Mock

    from registro_civil_watch import cdp

    peer = Mock()
    peer.recv_into.return_value = 1
    now = iter([1, 4, 6])
    monkeypatch.setattr(cdp, "monotonic", lambda: next(now))
    reader = cdp.DeadlineReader(peer, 5)
    assert reader.readinto(bytearray(2)) == 1
    assert reader.readinto(bytearray(2)) == 1
    with pytest.raises(TimeoutError, match="deadline"):
        reader.readinto(bytearray(2))
    assert peer.recv_into.call_count == 2
    assert [call.args[0] for call in peer.settimeout.call_args_list] == [4, 1]
