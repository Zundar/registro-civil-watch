"""Read-only MEC session checks for the existing, explicitly selected stage."""

from dataclasses import dataclass, field
from enum import StrEnum
import os
import re
import sqlite3
import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .browser import ProfileBusy, get_control, managed_page, open_browser, profile_control, set_control
from .config import Config, ConfigError

LOGIN_HOSTS = {"mi.iduruguay.gub.uy", "auth.iduruguay.gub.uy"}


class SessionStatus(StrEnum):
    PAUSED = "PAUSED"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    UNAVAILABLE = "UNAVAILABLE"
    INBOX_UNVERIFIED = "INBOX_UNVERIFIED"
    APPLICATION_UNVERIFIED = "APPLICATION_UNVERIFIED"
    AGENDA_READY = "AGENDA_READY"


@dataclass(frozen=True)
class SessionReading:
    status: SessionStatus
    agenda_url: str | None = field(default=None, repr=False)
    announce: bool = True
    recovered: bool = False


def application_id() -> str | None:
    value = os.environ.get("MEC_APPLICATION_ID")
    if value is not None and not re.fullmatch(r"[0-9]{1,24}", value):
        raise ConfigError("MEC_APPLICATION_ID must contain a numeric stage identifier.")
    return value


def classify_inbox(location: str, status: int | None, inbox: str) -> SessionStatus:
    if status not in {200, 401}:
        return SessionStatus.UNAVAILABLE
    expected = urlsplit(inbox)
    actual = urlsplit(location)
    if actual.scheme != "https" or "@" in actual.netloc:
        return SessionStatus.UNAVAILABLE
    if actual.hostname in LOGIN_HOSTS:
        return SessionStatus.LOGIN_REQUIRED
    if actual.netloc != expected.netloc:
        return SessionStatus.UNAVAILABLE
    if actual.path.rstrip("/") == "/autenticacion/login_saml" or status == 401:
        return SessionStatus.LOGIN_REQUIRED
    if actual.path.rstrip("/") == expected.path.rstrip("/"):
        return SessionStatus.INBOX_UNVERIFIED
    return SessionStatus.UNAVAILABLE


def normalize_label(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(char for char in decomposed if not unicodedata.combining(char)).split())


def matches_procedure(title: str) -> bool:
    terms = set(normalize_label(title).split())
    return (
        {"inscripcion", "titulares"} <= terms
        and bool({"extranjera", "extranjeras", "extranjeros"} & terms)
        and not ({"representante", "representantes"} & terms)
    )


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
        if matches_procedure(title) and normalize_label(stage) == "agenda":
            return SessionReading(SessionStatus.AGENDA_READY, agenda_url=expected_url)
    return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)


def read_inbox(page, config: Config, stage_id: str | None) -> SessionReading:
    from playwright.sync_api import Error

    inbox = str(config.calendar.booking_url)
    try:
        response = page.goto(inbox, wait_until="domcontentloaded", timeout=15_000)
        status = classify_inbox(page.url, response.status if response else None, inbox)
        if status == SessionStatus.INBOX_UNVERIFIED:
            return match_agenda(page.content(), stage_id, inbox)
        return SessionReading(status)
    except Error:
        return SessionReading(SessionStatus.UNAVAILABLE)


def read_and_record_session(config: Config, db: sqlite3.Connection) -> SessionReading:
    if get_control(db, "manual") == "active":
        return SessionReading(SessionStatus.PAUSED)
    previous = get_control(db, "mec_login")
    if previous == "required":
        return SessionReading(SessionStatus.LOGIN_REQUIRED, announce=False)

    stage_id = application_id()
    with open_browser(config.session) as context:
        page, _created = managed_page(context, db)
        reading = read_inbox(page, config, stage_id)
    if reading.status == SessionStatus.LOGIN_REQUIRED:
        set_control(db, "mec_login", "required")
    elif reading.status == SessionStatus.AGENDA_READY:
        set_control(db, "mec_login", "verified")
        return SessionReading(
            reading.status, agenda_url=reading.agenda_url, recovered=previous == "returned",
        )
    return reading


def inspect_session(config: Config) -> SessionReading:
    try:
        with profile_control(config.session, timeout=0) as db:
            return read_and_record_session(config, db)
    except ProfileBusy:
        return SessionReading(SessionStatus.PAUSED)
