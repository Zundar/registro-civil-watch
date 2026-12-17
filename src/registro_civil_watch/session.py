"""MEC session checks for the existing, explicitly selected stage."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from .login import sign_in
from .agenda import labels_path, write_labels
from .booking import booking_journal, record
from .browser import ProfileBusy, profile_control
from .config import Config, ConfigError

LOGIN_HOSTS = {"mi.iduruguay.gub.uy", "auth.iduruguay.gub.uy"}
MEC_INBOX = "https://bpmgob.mec.gub.uy/etapas/inbox"
PROCEDURE = "inscripcion de partidas extranjeras - tramite exclusivo para titulares de documentos"


class SessionStatus(StrEnum):
    PAUSED = "PAUSED"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    UNAVAILABLE = "UNAVAILABLE"
    INBOX_UNVERIFIED = "INBOX_UNVERIFIED"
    APPLICATION_UNVERIFIED = "APPLICATION_UNVERIFIED"
    PENDING_PAYMENT = "PENDING_PAYMENT"
    AGENDA_READY = "AGENDA_READY"


@dataclass(frozen=True)
class SessionReading:
    status: SessionStatus
    agenda_url: str | None = field(default=None, repr=False)


def application_id(env_file: Path) -> str:
    value = os.environ.get("MEC_APPLICATION_ID")
    if value is None:
        try:
            lines = env_file.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            raise ConfigError("Set MEC_APPLICATION_ID in the environment or .env beside the YAML.") from None
        values = [line.strip().split("=", 1)[1] for line in lines if line.strip().startswith("MEC_APPLICATION_ID=")]
        if len(values) == 1:
            value = values[0]
    if not value or not re.fullmatch(r"[0-9]{1,24}", value):
        raise ConfigError("MEC_APPLICATION_ID must contain one numeric stage identifier.")
    return value


def classify_inbox(location: str, status: int | None) -> SessionStatus:
    if status not in {200, 401}:
        return SessionStatus.UNAVAILABLE
    expected = urlsplit(MEC_INBOX)
    actual = urlsplit(location)
    if actual.scheme != "https":
        return SessionStatus.UNAVAILABLE
    if actual.netloc in LOGIN_HOSTS:
        return SessionStatus.LOGIN_REQUIRED
    if actual.netloc != expected.netloc:
        return SessionStatus.UNAVAILABLE
    if (actual.path.rstrip("/"), status) == ("/autenticacion/login_saml", 200):
        return SessionStatus.LOGIN_REQUIRED
    if actual == expected:
        return SessionStatus.LOGIN_REQUIRED if status == 401 else SessionStatus.INBOX_UNVERIFIED
    return SessionStatus.UNAVAILABLE


def normalize_label(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(char for char in decomposed if not unicodedata.combining(char)).split())


def stage_link(href: str, inbox: str, expected_url: str) -> bool:
    try:
        return urljoin(inbox, href) == expected_url
    except ValueError:
        return False


def existing_stage_rows(html: str, inbox: str, expected_url: str):
    for table in BeautifulSoup(html, "html.parser").select("table"):
        fields = [normalize_label(cell.get_text(" ", strip=True)) for cell in table.select("thead th")]
        if not {"nombre", "etapa"} <= set(fields):
            continue
        for row in table.select("tbody tr"):
            if not any(stage_link(link["href"], inbox, expected_url) for link in row.select("a[href]")):
                continue
            cells = row.find_all("td", recursive=False)
            if len(cells) == len(fields):
                yield cells[fields.index("nombre")].get_text(" ", strip=True), cells[fields.index("etapa")].get_text(" ", strip=True)
            else:
                yield "", ""


def match_agenda(html: str, stage_id: str | None, inbox: str) -> SessionReading:
    if stage_id is None:
        return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
    expected_url = urljoin(inbox, f"/etapas/ejecutar/{stage_id}")
    rows = list(existing_stage_rows(html, inbox, expected_url))
    if len(rows) == 1:
        title, stage = rows[0]
        if normalize_label(title) == PROCEDURE and normalize_label(stage) == "agenda":
            return SessionReading(SessionStatus.AGENDA_READY, agenda_url=expected_url)
    return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)


def read_inbox(page, config: Config, stage_id: str | None) -> SessionReading:
    if str(config.calendar.booking_url) != MEC_INBOX:
        raise ConfigError("Configure the exact MEC inbox URL for session checks.")

    from playwright.sync_api import Error

    try:
        response = page.goto(MEC_INBOX, wait_until="domcontentloaded", timeout=15_000)
        status = classify_inbox(page.url, response.status if response else None)
        if status == SessionStatus.LOGIN_REQUIRED and config.session.auto_login:
            if not sign_in(page, MEC_INBOX):
                return SessionReading(SessionStatus.LOGIN_REQUIRED)
            status = SessionStatus.INBOX_UNVERIFIED
        if status == SessionStatus.INBOX_UNVERIFIED:
            html = page.evaluate(
                "(inbox) => location.href === inbox ? document.documentElement.outerHTML : null", MEC_INBOX,
            )
            if html is None:
                return SessionReading(SessionStatus.UNAVAILABLE)
            return match_agenda(html, stage_id, MEC_INBOX)
        return SessionReading(status)
    except Error:
        return SessionReading(SessionStatus.UNAVAILABLE)


def open_agenda(page, config: Config, stage_id: str | None) -> SessionReading:
    """Verify the configured application in the inbox, then open its stage page."""
    reading = read_inbox(page, config, stage_id)
    if reading.status != SessionStatus.AGENDA_READY or reading.agenda_url is None:
        return reading
    from playwright.sync_api import Error

    try:
        page.goto(reading.agenda_url, wait_until="domcontentloaded", timeout=15_000)
        html = page.wait_for_function(
            """() => {
                const labels = [...document.querySelectorAll('label[id^="lblpreg_"][for]')];
                return !labels.length || labels.some(label => label.innerText.trim())
                    ? document.documentElement.outerHTML : null;
            }""",
            timeout=15_000,
        ).json_value()
        write_labels(html, labels_path(config.session.profile_path))
    except Error:
        return SessionReading(SessionStatus.UNAVAILABLE)
    return reading


def read_receipt(page, url: str) -> tuple[datetime, str] | None:
    # Read the URL and visible receipt together before any navigation can replace it.
    fields = page.evaluate("""url => {
        if (location.href !== url) return null;
        const visible = selector => [...document.querySelectorAll(selector)].filter(e => e.checkVisibility());
        const headings = visible("h1");
        const messages = visible("p.dialogo.validacion-success");
        if (headings.length !== 1 || messages.length !== 1) return null;
        const message = messages[0];
        return [headings[0].innerText, message.innerText, message.parentElement.innerText];
    }""", url)
    if not fields or normalize_label(fields[0]) != PROCEDURE:
        return None
    match = re.fullmatch(
        r"Reserva exitosa y PENDIENTE DE PAGO (\d{2}/\d{2}/\d{4} \| \d{2}:\d{2}) hs\.",
        " ".join(fields[1].split()),
    )
    references = re.findall(r"^Serie y número: ([A-Z]+-[0-9]+)$", fields[2], re.MULTILINE)
    if not match or len(references) != 1:
        return None
    try:
        slot = datetime.strptime(match[1], "%d/%m/%Y | %H:%M")
    except ValueError:
        return None
    return slot.replace(tzinfo=ZoneInfo("America/Montevideo")), references[0]


def inspect_page(config: Config, journal, stage_id: str, get_page, open_page: bool) -> SessionReading:
    if journal.execute(
        "SELECT 1 FROM booking_attempt WHERE application = ? AND status = 'confirmed'", (stage_id,),
    ).fetchone():
        return SessionReading(SessionStatus.PENDING_PAYMENT)
    page = get_page()
    if re.fullmatch(r"/etapas/ejecutar/[0-9]+/1/?", urlsplit(page.url).path):
        expected = urljoin(MEC_INBOX, f"/etapas/ejecutar/{stage_id}/1")
        receipt = read_receipt(page, expected)
        if receipt is None:
            return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
        record(journal, stage_id, "confirmed", *receipt)
        return SessionReading(SessionStatus.PENDING_PAYMENT)
    if open_page:
        return open_agenda(page, config, stage_id)
    return read_inbox(page, config, stage_id)


def inspect_session(config: Config, stage_id: str, get_page, *, open_page: bool = False) -> SessionReading:
    try:
        with profile_control(config.session, timeout=0), booking_journal(config.session) as journal:
            return inspect_page(config, journal, stage_id, get_page, open_page)
    except ProfileBusy:
        return SessionReading(SessionStatus.PAUSED)
