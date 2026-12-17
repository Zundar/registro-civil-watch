"""Optional, single-attempt Usuario Gub.uy sign-in."""

from getpass import GetPassWarning, getpass
import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import warnings

from .config import ConfigError

LOGIN = "https://mi.iduruguay.gub.uy/login"


def credentials_path() -> Path:
    return Path.home() / ".config" / "registro-civil-watch" / "login.json"


def private_directory(path: Path) -> None:
    if os.name != "posix":
        raise ConfigError("Local login storage requires POSIX file permissions.")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ConfigError("Use a private login directory owned by the watcher user (0700).")


def save_credentials() -> None:
    path = credentials_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        private_directory(path.parent)
        country = input("Issuing country (two-letter code): ").strip().lower()
        document = input("Document type as shown on ID Uruguay [Pasaporte]: ").strip() or "Pasaporte"
        if not re.fullmatch("[a-z]{2}", country) or country == "uy":
            raise ConfigError("Specify a foreign issuing country.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            username = getpass("Document number: ").strip()
            password = getpass("Usuario Gub.uy password: ")
        if not username or not password:
            raise ConfigError("Both document number and password are required.")
        with TemporaryDirectory(dir=path.parent) as directory:
            temp = Path(directory) / "login.json"
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                json.dump([country, document, username, password], stream)
            temp.replace(path)
    except (OSError, EOFError, GetPassWarning):
        raise ConfigError("Cannot save login. Use a private directory and interactive terminal.") from None


def credentials() -> tuple[str, str, str, str]:
    path = credentials_path()
    try:
        private_directory(path.parent)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ConfigError("Use a private login file owned by the watcher user (0600).")
            values = json.loads(stream.read(16384))
        if isinstance(values, list) and len(values) == 4 and all(isinstance(v, str) and v for v in values):
            return tuple(values)
    except (OSError, ValueError, RecursionError):
        pass
    raise ConfigError("Cannot read private login. Run login-save.")


def submit_field(page, selector: str, value: str, button: str) -> bool:
    field = page.wait_for_selector(selector, strict=True, timeout=10000)
    # Pin the element to this document so a navigation cannot retarget a fill.
    if not field.evaluate("""(e, login) => location.origin + location.pathname === login
        && e.form && new URL(e.form.action).origin === location.origin
        && (e.form.method === 'post' || !e.name)
        && !e.form.querySelector('[formaction], [formmethod], iframe, [autocomplete=one-time-code]')""", LOGIN):
        return False
    form = field.evaluate_handle("e => e.form").as_element()
    buttons = form.query_selector_all("button[type=submit]")
    if len(buttons) != 1 or not re.fullmatch(button, buttons[0].inner_text().strip(), re.IGNORECASE):
        return False
    field.fill(value, timeout=3000)
    buttons[0].click(timeout=5000)
    return True


def is_login_url(url: str) -> bool:
    return urlsplit(url)._replace(query="", fragment="").geturl() == LOGIN


def sign_in(page, inbox: str) -> bool:
    from playwright.sync_api import Error

    try:
        # MEC can finish DOMContentLoaded before the SAML form redirects.
        if urlsplit(page.url)._replace(query="", fragment="").geturl().rstrip("/") == (
            "https://bpmgob.mec.gub.uy/autenticacion/login_saml"
        ):
            page.wait_for_url(is_login_url, wait_until="domcontentloaded", timeout=15000)
        if not is_login_url(page.url):
            return False
        country, document, username, password = credentials()
        page.locator("button").filter(has_text="Usuario Gub.uy").click(timeout=15000)
        page.get_by_text("No tengo documento uruguayo", exact=True).click(timeout=5000)
        page.select_option("#pais_emisor", value=country, timeout=10000)
        page.select_option("#tipo_documento", label=document, timeout=10000)
        if not submit_field(page, "input#username:visible", username, "Continuar"):
            return False
        if not submit_field(page, "input[type=password]:visible", password, "Ingresar|Continuar|Iniciar sesión"):
            return False
        page.wait_for_url(inbox, wait_until="domcontentloaded", timeout=15000)
        return True
    except Error:
        return False
