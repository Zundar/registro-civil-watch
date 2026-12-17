"""A fresh Chromium context per session command."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3

from .config import ConfigError, Session


def private_profile(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ConfigError("Use a direct path to the dedicated session state directory.")
    if os.name == "posix":
        status = path.stat()
        if status.st_uid != os.getuid() or status.st_mode & 0o077:
            raise ConfigError("The session state directory must be private to the current user.")


class ProfileBusy(ConfigError):
    """Another browser command holds the booking journal."""


@contextmanager
def profile_control(settings: Session, timeout: int = 10):
    if not settings.enabled:
        raise ConfigError("Enable session.enabled to use browser commands.")
    private_profile(settings.profile_path)
    control_file = settings.profile_path / "watcher-control.sqlite3"
    try:
        with closing(sqlite3.connect(control_file, timeout=timeout)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise ProfileBusy("The dedicated browser is busy.") from None
        raise ConfigError("Cannot access the browser control state.") from None


@contextmanager
def open_browser():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ConfigError("Install the browser extra to use browser commands.") from None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=True)
            try:
                context = browser.new_context(accept_downloads=False)
                try:
                    yield context.new_page()
                finally:
                    context.close()
            finally:
                browser.close()
    except Error:
        raise ConfigError("Chromium failed. Check the Playwright browser installation.") from None


def browser_check(settings: Session) -> int:
    if not settings.enabled:
        raise ConfigError("Enable session.enabled to use browser commands.")
    with open_browser() as page:
        if page.evaluate("() => 1 + 1") != 2:
            raise ConfigError("Chromium JavaScript check failed.")
    print("Browser OK.")
    return 0
