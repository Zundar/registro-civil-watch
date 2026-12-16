"""Read-only MEC session checks for the existing, explicitly selected stage."""

from dataclasses import dataclass, field, replace
from enum import StrEnum
import os
import re
import sqlite3
from time import time
import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .agenda import labels_path, write_labels
from .browser import BrowserUnavailable, ProfileBusy, get_control, managed_page, open_browser, profile_control, set_control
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
    AGENDA_READY = "AGENDA_READY"


@dataclass(frozen=True)
class SessionReading:
    status: SessionStatus
    agenda_url: str | None = field(default=None, repr=False)
    announce: bool = True
    recovered_at: float | None = None


def application_id() -> str | None:
    value = os.environ.get("MEC_APPLICATION_ID")
    if value is not None and not re.fullmatch(r"[0-9]{1,24}", value):
        raise ConfigError("MEC_APPLICATION_ID must contain a numeric stage identifier.")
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
        write_labels(
            page.evaluate("() => document.documentElement.outerHTML"),
            labels_path(config.session.profile_path),
        )
    except Error:
        return SessionReading(SessionStatus.UNAVAILABLE)
    return reading


def read_browser_inbox(config: Config, db: sqlite3.Connection, *, open_page: bool = False) -> SessionReading:
    stage_id = application_id()
    try:
        with open_browser(config.session) as context:
            page, _created = managed_page(context, db)
            if open_page:
                return open_agenda(page, config, stage_id)
            return read_inbox(page, config, stage_id)
    except BrowserUnavailable:
        return SessionReading(SessionStatus.UNAVAILABLE)


def read_and_record_session(config: Config, db: sqlite3.Connection, *, open_page: bool = False) -> SessionReading:
    if get_control(db, "manual") == "active":
        return SessionReading(SessionStatus.PAUSED)
    previous = get_control(db, "mec_login")
    if previous == "required":
        return SessionReading(SessionStatus.LOGIN_REQUIRED, announce=False)

    reading = read_browser_inbox(config, db, open_page=open_page)
    if reading.status == SessionStatus.LOGIN_REQUIRED:
        set_control(db, "mec_login", "required")
        announce = get_control(db, "mec_login_notified") != "yes"
        set_control(db, "mec_login_notified", "yes")
        return replace(reading, announce=announce)
    if reading.status == SessionStatus.AGENDA_READY:
        if previous == "returned":
            if get_control(db, "mec_recovery_at") is None:
                set_control(db, "mec_recovery_at", str(time()))
            set_control(db, "mec_login", "calendar_pending")
            previous = "calendar_pending"
        elif previous != "calendar_pending":
            set_control(db, "mec_login", "verified")
        set_control(db, "mec_login_notified", "no")
    if previous == "calendar_pending":
        return replace(reading, recovered_at=float(get_control(db, "mec_recovery_at")))
    return reading


def complete_recovery(config: Config, recovered_at: float) -> None:
    try:
        with profile_control(config.session, timeout=0) as db:
            if (
                get_control(db, "manual") != "active"
                and get_control(db, "mec_login") == "calendar_pending"
                and get_control(db, "mec_recovery_at") == str(recovered_at)
            ):
                set_control(db, "mec_login", "verified")
    except ProfileBusy:
        pass


def inspect_session(config: Config) -> SessionReading:
    try:
        with profile_control(config.session, timeout=0) as db:
            return read_and_record_session(config, db)
    except ProfileBusy:
        return SessionReading(SessionStatus.PAUSED)


def open_session(config: Config) -> SessionReading:
    try:
        with profile_control(config.session, timeout=0) as db:
            return read_and_record_session(config, db, open_page=True)
    except ProfileBusy:
        return SessionReading(SessionStatus.PAUSED)
