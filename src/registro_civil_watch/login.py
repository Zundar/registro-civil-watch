"""Optional, single-attempt Usuario Gub.uy sign-in."""

import re
from urllib.parse import urlsplit

from .config import Config, ConfigError

LOGIN = "https://mi.iduruguay.gub.uy/login"


def credentials(config: Config) -> tuple[str, str]:
    username = config.env("MEC_USERNAME").strip()
    password = config.env("MEC_PASSWORD")
    if not username or not password:
        raise ConfigError("Set MEC_USERNAME and MEC_PASSWORD for automatic login.")
    return username, password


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


def sign_in(page, inbox: str, config: Config) -> bool:
    from playwright.sync_api import Error

    try:
        # MEC can finish DOMContentLoaded before the SAML form redirects.
        if urlsplit(page.url)._replace(query="", fragment="").geturl().rstrip("/") == (
            "https://bpmgob.mec.gub.uy/autenticacion/login_saml"
        ):
            page.wait_for_url(is_login_url, wait_until="domcontentloaded", timeout=15000)
        if not is_login_url(page.url):
            return False
        username, password = credentials(config)
        page.locator("button").filter(has_text="Usuario Gub.uy").click(timeout=15000)
        page.get_by_text("No tengo documento uruguayo", exact=True).click(timeout=5000)
        page.select_option("#pais_emisor", value=config.session.document_country, timeout=10000)
        page.select_option("#tipo_documento", label=config.session.document_type, timeout=10000)
        if not submit_field(page, "input#username:visible", username, "Continuar"):
            return False
        if not submit_field(page, "input[type=password]:visible", password, "Ingresar|Continuar|Iniciar sesión"):
            return False
        page.wait_for_url(inbox, wait_until="domcontentloaded", timeout=15000)
        return True
    except Error:
        return False
