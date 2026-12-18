"""MEC session checks for the existing, explicitly selected stage."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
import re
import unicodedata
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from . import ai
from .login import sign_in
from .agenda import labels_path, personal_dates, question_labels, write_labels
from .booking import answer_arithmetic, booking_journal, record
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
    AGENDA_FILLED = "AGENDA_FILLED"
    CALENDAR_EMPTY = "CALENDAR_EMPTY"
    CALENDAR_DATES = "CALENDAR_DATES"
    RECONCILE = "RECONCILE"
    QUESTION_UNRESOLVED = "QUESTION_UNRESOLVED"
    AI_UNAVAILABLE = "AI_UNAVAILABLE"


@dataclass(frozen=True)
class SessionReading:
    status: SessionStatus
    agenda_url: str | None = field(default=None, repr=False)
    dates: tuple[str, ...] = ()
    reason: str = ""


def application_id(config: Config) -> str:
    value = config.env("MEC_APPLICATION_ID")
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
            if not sign_in(page, MEC_INBOX, config):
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
        response = page.goto(reading.agenda_url, wait_until="domcontentloaded", timeout=15_000)
        if not response or response.status != 200:
            return SessionReading(SessionStatus.UNAVAILABLE)
        if page.url.rstrip("/") != reading.agenda_url:
            return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
        labels = question_labels(page)
        if not labels:
            return SessionReading(SessionStatus.QUESTION_UNRESOLVED)
        answers = {}
        status = SessionStatus.AGENDA_FILLED
        for qid, question in labels.items():
            field = page.locator(f'input[id="{qid}"]')
            if field.count() != 1 or not field.is_editable() or field.input_value():
                status = SessionStatus.QUESTION_UNRESOLVED
                break
            value = answer_arithmetic(question)
            if value is not None:
                answer = str(value)
            elif config.session.openai_model and config.env("OPENAI_API_KEY").strip():
                if page.url.rstrip("/") != reading.agenda_url:
                    return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
                try:
                    answer = ai.ask(question, config)
                except ai.InvalidAnswer:
                    status = SessionStatus.QUESTION_UNRESOLVED
                    break
                except ai.AIUnavailable:
                    status = SessionStatus.AI_UNAVAILABLE
                    break
                if question_labels(page) != labels or field.input_value():
                    return SessionReading(SessionStatus.QUESTION_UNRESOLVED)
            else:
                status = SessionStatus.QUESTION_UNRESOLVED
                break
            if page.url.rstrip("/") != reading.agenda_url:
                return SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
            field.fill(answer)
            answers[qid] = answer
        write_labels(labels, labels_path(config.session.profile_path), answers)
        return SessionReading(status)
    except (Error, OSError):
        return SessionReading(SessionStatus.UNAVAILABLE)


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


def continue_agenda(page, config: Config, journal, stage_id: str) -> SessionReading:
    """Submit only the question step. Never click the calendar's Siguiente."""
    from playwright.sync_api import Error

    url = urljoin(MEC_INBOX, f"/etapas/ejecutar/{stage_id}")
    action = urljoin(MEC_INBOX, f"/etapas/ejecutar_form/{stage_id}/0")
    unknown = SessionReading(SessionStatus.APPLICATION_UNVERIFIED)
    if stage_id != application_id(config):
        return unknown
    try:
        button = page.locator("#btn_siguiente_ciudadano:visible").element_handle(timeout=3_000)
        if not button or not button.evaluate("""(button, [url, action]) => {
            const form = button.form;
            return location.href === url && form && form.method === 'post' && form.action === action
                && !button.hasAttribute('formaction') && !button.hasAttribute('formmethod')
                && button.innerText.trim() === 'Siguiente'
                && form.querySelector('input[name=pregunta]')?.value.trim()
                && form.querySelector('[name=cantidad_de_partidas_a_registrar]')?.value === '1'
                && form.querySelector('[name=terminos_de_la_clausula]:checked')?.value === 'acepto'
                && !document.querySelector('input[name^=recurso_], #datepickerinline');
        }""", [url, action]):
            return unknown
        if normalize_label(page.locator("h1:visible").inner_text(timeout=3_000)) != PROCEDURE:
            return unknown
    except Error:
        return unknown

    # A lost response may be a receipt. Never replay the POST after a restart.
    with journal:
        journal.execute("INSERT INTO pending_agenda VALUES (?)", (stage_id,))
    phase = "CLICK"
    try:
        # The portal redirects asynchronously. Wait for the destination, not load on an intermediate page.
        button.click(timeout=15_000, no_wait_after=True)
        phase = "DESTINATION"
        page.locator(
            'input[name^="recurso_"]:visible, p.dialogo.validacion-success:visible, '
            'p.dialogo.validacion-error:visible'
        ).first.wait_for(timeout=45_000)
        phase = "VERIFY"
        if page.url == url + "/1":
            receipt = read_receipt(page, url + "/1")
            if not receipt:
                return SessionReading(SessionStatus.RECONCILE, reason="RECEIPT_UNVERIFIED")
            record(journal, stage_id, "confirmed", *receipt)
        elif page.url == url and page.locator('input[name^="recurso_"]:visible').count():
            if normalize_label(page.locator("h1:visible").inner_text(timeout=3_000)) != PROCEDURE:
                return SessionReading(SessionStatus.RECONCILE, reason="PROCEDURE_UNVERIFIED")
            receipt = None
        else:
            reason = "FORM_ERROR" if page.locator("p.dialogo.validacion-error:visible").count() else "UNEXPECTED_PAGE"
            return SessionReading(SessionStatus.RECONCILE, reason=reason)
    except Error as error:
        return SessionReading(SessionStatus.RECONCILE, reason=f"{phase}_{type(error).__name__}")
    with journal:
        journal.execute("DELETE FROM pending_agenda WHERE application = ?", (stage_id,))
    if receipt:
        return SessionReading(SessionStatus.PENDING_PAYMENT)
    return read_dates(page, url, config, verified_form=True)


def read_dates(page, url, config, *, verified_form=False):
    from playwright.sync_api import Error

    try:
        dates = personal_dates(page, url, config.calendar.office_id)
    except (Error, ValueError):
        dates = None
    if dates is None:
        return SessionReading(SessionStatus.UNAVAILABLE)
    return SessionReading(SessionStatus.CALENDAR_DATES if dates else SessionStatus.CALENDAR_EMPTY,
                          agenda_url=url if verified_form else None, dates=dates)


def check_pending(page, config, journal, stage_id: str, slot_pending: bool) -> SessionReading:
    """Read the inbox link only. A fresh question never proves a previous POST failed."""
    from playwright.sync_api import Error

    unresolved = SessionReading(SessionStatus.RECONCILE, reason="PREVIOUS_SUBMISSION")
    if stage_id != application_id(config):
        return unresolved
    current = read_inbox(page, config, stage_id)
    url = current.agenda_url
    if not url or current.status != SessionStatus.AGENDA_READY:
        return unresolved
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if not response or response.status != 200:
            return unresolved
        if page.url == url + "/1":
            receipt = read_receipt(page, page.url)
            if not receipt:
                return unresolved
            record(journal, stage_id, "confirmed", *receipt)
            result = SessionReading(SessionStatus.PENDING_PAYMENT)
        elif (not slot_pending and page.url == url and page.locator('input[name^="recurso_"]:visible').count()
              and normalize_label(page.locator("h1:visible").inner_text(timeout=3_000)) == PROCEDURE
              and not page.locator("p.dialogo.validacion-success:visible").count()):
            result = read_dates(page, url, config)
            if result.status not in {SessionStatus.CALENDAR_DATES, SessionStatus.CALENDAR_EMPTY}:
                return unresolved
        else:
            return unresolved
    except Error:
        return unresolved
    with journal:
        journal.execute("DELETE FROM pending_agenda WHERE application = ?", (stage_id,))
    return result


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
        journal.execute("CREATE TABLE IF NOT EXISTS pending_agenda (application TEXT PRIMARY KEY)")
        slot_pending = journal.execute(
            "SELECT 1 FROM booking_attempt WHERE application = ? AND status = 'intent'", (stage_id,),
        ).fetchone()
        if slot_pending or journal.execute("SELECT 1 FROM pending_agenda WHERE application = ?", (stage_id,)).fetchone():
            return check_pending(page, config, journal, stage_id, bool(slot_pending))
        reading = open_agenda(page, config, stage_id)
        if reading.status == SessionStatus.AGENDA_FILLED:
            return continue_agenda(page, config, journal, stage_id)
        return reading
    return read_inbox(page, config, stage_id)


def inspect_session(config: Config, stage_id: str, get_page, *, open_page: bool = False) -> SessionReading:
    try:
        with profile_control(config.session, timeout=0), booking_journal(config.session) as journal:
            return inspect_page(config, journal, stage_id, get_page, open_page)
    except ProfileBusy:
        return SessionReading(SessionStatus.PAUSED)
