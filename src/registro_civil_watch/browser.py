"""Optional browser access and durable manual control for one dedicated profile."""

from contextlib import ExitStack, closing, contextmanager, suppress
from http.client import HTTPException
import os
from pathlib import Path
import sqlite3
from time import time

from .cdp import cdp_transport
from .config import ConfigError, Session

PROBE = """
<button onclick="document.querySelector('output').textContent = 'JavaScript ready'">Check</button>
<output></output>
"""


def private_profile(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ConfigError("Use a direct path to the dedicated browser profile directory.")
    if os.name == "posix":
        status = path.stat()
        if status.st_uid != os.getuid() or status.st_mode & 0o077:
            raise ConfigError("The browser profile directory must be private to the current user.")


class ProfileBusy(ConfigError):
    """Another browser command holds the dedicated profile."""


class BrowserUnavailable(ConfigError):
    """The dedicated Chrome instance could not be reached."""


@contextmanager
def profile_control(settings: Session, timeout: int = 10):
    if not settings.enabled:
        raise ConfigError("Enable session.enabled to use browser commands.")
    private_profile(settings.profile_path)
    control_file = settings.profile_path / "watcher-control.sqlite3"
    try:
        with closing(sqlite3.connect(control_file, timeout=timeout)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS control (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            yield db
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise ProfileBusy("The dedicated browser is busy.") from None
        raise ConfigError("Cannot access the browser control state.") from None


def get_control(db: sqlite3.Connection, name: str) -> str | None:
    row = db.execute("SELECT value FROM control WHERE name = ?", (name,)).fetchone()
    return row[0] if row else None


def set_control(db: sqlite3.Connection, name: str, value: str) -> None:
    db.execute(
        "INSERT INTO control VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
        (name, value),
    )


@contextmanager
def open_browser(settings: Session):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ConfigError("Install the browser extra to use browser commands.") from None
    try:
        with ExitStack() as resources:
            endpoint = None
            if settings.connection == "external_cdp":
                endpoint = resources.enter_context(cdp_transport(settings.cdp_url))
            playwright = resources.enter_context(sync_playwright())
            if endpoint:
                browser = playwright.chromium.connect_over_cdp(
                    endpoint, timeout=10_000, no_defaults=True, is_local=False,
                )
                if len(browser.contexts) != 1:
                    raise ConfigError("Connect to the dedicated Chrome instance with one profile context.")
                yield browser.contexts[0]
            else:
                context = playwright.chromium.launch_persistent_context(
                    settings.profile_path, headless=True, chromium_sandbox=True, accept_downloads=False,
                )
                try:
                    yield context
                finally:
                    context.close()
    except (Error, OSError, HTTPException):
        if settings.connection == "external_cdp":
            raise BrowserUnavailable("The dedicated browser is unavailable or its check failed.") from None
        raise ConfigError("The dedicated browser is unavailable or its check failed.") from None


def target_id(context, page) -> str:
    metadata = context.new_cdp_session(page)
    try:
        return metadata.send("Target.getTargetInfo")["targetInfo"]["targetId"]
    finally:
        metadata.detach()


def managed_page(context, db: sqlite3.Connection):
    owned_target = get_control(db, "target")
    if owned_target is not None:
        for page in context.pages:
            if target_id(context, page) == owned_target:
                return page, False
    page = context.new_page()
    try:
        page.set_content("<title>Registro Civil Watch</title><p>Registro Civil Watch</p>")
        set_control(db, "target", target_id(context, page))
    except BaseException:
        page.close()
        raise
    return page, True


def probe_javascript(context) -> None:
    page = context.new_page()
    try:
        page.set_content(PROBE)
        page.get_by_role("button", name="Check").click(timeout=5_000)
        page.get_by_text("JavaScript ready", exact=True).wait_for(timeout=5_000)
    finally:
        page.close()


def handoff(settings: Session) -> None:
    if settings.connection != "external_cdp":
        raise ConfigError("Manual handoff requires the dedicated external Chrome instance.")
    with ExitStack() as browser:
        page, created = None, False
        try:
            with profile_control(settings) as db:
                context = browser.enter_context(open_browser(settings))
                page, created = managed_page(context, db)
                set_control(db, "manual", "active")
        except BaseException:
            if created:
                with suppress(Exception):
                    page.close()
            raise


def browser_command(command: str, settings: Session) -> int:
    if command == "browser-handoff":
        handoff(settings)
        print("Manual control active. Open the dedicated Registro Civil Watch tab.")
    elif command == "browser-resume":
        with profile_control(settings) as db:
            if get_control(db, "manual") == "active":
                if get_control(db, "mec_login") == "required":
                    set_control(db, "mec_login_notified", "yes")
                set_control(db, "mec_recovery_at", str(time()))
                set_control(db, "mec_login", "returned")
            set_control(db, "manual", "released")
        print("Manual control released.")
    else:
        with profile_control(settings) as db:
            if get_control(db, "manual") == "active":
                raise ConfigError("The dedicated browser is under manual control.")
            with open_browser(settings) as context:
                probe_javascript(context)
        print("Browser check OK (JavaScript).")
    return 0
