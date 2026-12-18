"""Bounded exploration of a verified MEC calendar in the existing browser tab."""

from contextlib import ExitStack
from datetime import date, datetime
from functools import cache
import json
import re
import sqlite3
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import ai, session
from .booking import AgendaReading, BookingStatus, advance, booking_journal
from .browser import ProfileBusy, open_browser, profile_control
from .config import ConfigError

ZONE = ZoneInfo("America/Montevideo")
CALENDAR = "#datepickerinline"
HOURS = ":is(#horas_cupos_disponibles_maniana, #horas_cupos_disponibles_tarde)"
CHOICES = HOURS + " :is(button[type=button],input[type=radio],a[href='#'],a:not([href])):visible:not(:disabled):not([aria-disabled=true])"
TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)(?:\s*hs?\.?)?", re.I)


def trace(config, event, **fields):
    # Only locally defined actions and sanitized calendar data, never raw HTML or request bodies.
    with (config.session.profile_path / "agent.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(dict(at=datetime.now(ZONE).isoformat(), event=event, **fields)), file=stream)


def observe_response(config, response):
    """Record a bounded, value-free shape for the calendar's XHRs."""
    url = urlsplit(response.url)
    if (url.netloc != urlsplit(session.MEC_INBOX).netloc or not url.path.startswith("/etapas/agenda_sae_api_")
            or response.request.resource_type not in {"xhr", "fetch"}):
        return
    endpoint = "availability" if url.path.endswith("_disponibilidades") else "other"
    trace(config, "calendar_response", endpoint=endpoint, status=response.status,
          json="json" in response.headers.get("content-type", ""))


def select_day(page, url, day, config):
    target = f'{CALENDAR} td[data-year="{day.year}"][data-month="{day.month - 1}"][data-handler=selectDay]'
    link = page.locator(target + " a:visible").filter(has_text=re.compile(rf"^\s*{day.day}\s*$"))
    for _ in range(13):
        if page.url != url:
            return False
        if link.count() == 1:
            trace(config, "day", day=day.isoformat(), selector=target)
            link.click(timeout=3000)
            return True
        table = page.locator(CALENDAR + " .ui-datepicker-title")
        label = table.inner_text(timeout=3000)
        next_month = page.locator(CALENDAR + " .ui-datepicker-next:not(.ui-state-disabled):visible")
        if next_month.count() != 1:
            return False
        next_month.click(timeout=3000)
        page.wait_for_function("s => document.querySelector('#datepickerinline .ui-datepicker-title')?.innerText !== s",
                               arg=label, timeout=3000)
    return False


def time_options(page, day, config):
    controls = page.locator(CHOICES)
    try:
        controls.first.wait_for(timeout=6000)
    finally:
        # Store the structure of both time panels even if the portal changes its controls.
        shape = page.locator(HOURS + " *:visible").evaluate_all("""nodes => nodes.slice(0, 150).map(e => [
            e.tagName, e.children.length, e.matches(':disabled'), e.hasAttribute('onclick'),
            /[0-9]{1,2}:[0-9]{2}/.test(e.innerText || '')
        ])""")
        trace(config, "panels", selector=HOURS, structure=shape)
    slots = []
    for control in controls.element_handles():
        label = control.evaluate("""e => e.labels?.[0]?.innerText || e.innerText || e.value || ''""")
        match = TIME.fullmatch(label.strip())
        if not match:
            return []
        slot = datetime(day.year, day.month, day.day, int(match[1]), int(match[2]), tzinfo=ZONE)
        slots.append((slot, control))
    trace(config, "times", selector=CHOICES, options=[s.isoformat() for s, _ in slots])
    return slots


def reserve(page, config, journal, application, calendar):
    """The model can only propose a numbered option. Python verifies order and owns submission."""
    from playwright.sync_api import Error

    url = session.MEC_INBOX.replace("/inbox", "/ejecutar/" + application)
    office = config.calendar.office_id
    action = url.replace("/ejecutar/", "/ejecutar_form/") + "/1"
    unsupported = BookingStatus.UNVERIFIED

    def bound():
        return (page.url == url and office == "213" and
                session.normalize_label(page.locator("h1:visible").inner_text(timeout=3000)) == session.PROCEDURE
                and page.locator('input[name^=recurso_][value="213"]:checked').count() == 1
                and page.locator('#filto_cualquiera:checked').count() == 1)

    if (config.booking.mode != "auto_reserve" or calendar.agenda_url != url
            or application != session.application_id(config) or not bound()):
        return unsupported
    trace(config, "calendar", dates=calendar.dates, response="disponibilidades")
    now = datetime.now(ZONE)
    for day in sorted(date.fromisoformat(v) for v in calendar.dates):
        if day < now.date():
            continue
        if not select_day(page, url, day, config) or not bound():
            return unsupported
        choices = time_options(page, day, config)
        if not choices:
            return unsupported
        future = [(s, control) for s, control in choices if s > datetime.now(ZONE)]
        if future:
            break
    else:
        return BookingStatus.NO_FUTURE_SLOT

    options = [f"{i}. {s:%H:%M}" for i, (s, _) in enumerate(future, 1)]
    proposal = ai.ask("Elige el horario más temprano. Devuelve solo el índice de la opción.\n" + "\n".join(options), config)
    if not proposal.isdecimal() or not 1 <= int(proposal) <= len(future):
        return unsupported
    selected, control = future[int(proposal) - 1]
    trace(config, "proposed", index=int(proposal), slot=selected.isoformat())
    slots = tuple(s for s, _ in future)
    if (not bound() or selected != min(slots) or slots.count(selected) != 1
            or selected <= datetime.now(ZONE) or not control.is_visible() or not control.is_enabled()):
        return unsupported

    # This binding is established by the exact inbox procedure and single-certificate question form.
    sent = False

    def read(attempt):
        if attempt is None:
            return AgendaReading(BookingStatus.AVAILABLE, application, "8942", office, "Agenda", 1, slots)
        if not sent:
            return AgendaReading(BookingStatus.RECONCILE, application, "8942", office, "Agenda", 1)
        try:
            page.locator("p.dialogo.validacion-success:visible").wait_for(timeout=25_000)
            receipt = session.read_receipt(page, url + "/1")
        except Error:
            receipt = None
        if receipt:
            return AgendaReading(BookingStatus.PENDING_PAYMENT, application, "8942", office, "Agenda", 1,
                                 slot=receipt[0], reference=receipt[1])
        return AgendaReading(BookingStatus.RECONCILE, application, "8942", office, "Agenda", 1)

    def submit(slot):
        nonlocal sent
        if slot != selected or not bound():
            return
        if [s for s, _ in time_options(page, day, config)] != [s for s, _ in choices]:
            return
        control.click(timeout=3000)
        summary = page.locator("#confirmar_fecha_hora_seleccionada:visible")
        text = summary.inner_text(timeout=5000)
        if (not bound() or re.findall(r"\b\d{2}/\d{2}/\d{4}\b", text) != [slot.strftime("%d/%m/%Y")]
                or re.findall(r"\b\d{1,2}:\d{2}\b", text) != [slot.strftime("%H:%M")]):
            return
        button = page.locator("#btn_siguiente_ciudadano:visible").element_handle(timeout=3000)
        if button and button.evaluate("""(b, action) => b.form?.method === 'post' && b.form.action === action
            && !b.hasAttribute('formaction') && !b.hasAttribute('formmethod')
            && b.innerText.trim() === 'Siguiente' && !b.form.querySelector('input[type=password]')""", action):
            trace(config, "confirm", slot=slot.isoformat(), selector="#btn_siguiente_ciudadano")
            sent = True
            button.click(timeout=15000, no_wait_after=True)

    try:
        return advance(journal, application, datetime.now(ZONE), read, submit, auto_reserve=True)
    except Error:
        return BookingStatus.RECONCILE


def run_once(config, application):
    """One public opening event, one browser and one application lock."""
    from playwright.sync_api import Error

    if config.booking.mode != "auto_reserve" or application != session.application_id(config) or config.calendar.office_id != "213":
        return BookingStatus.UNVERIFIED
    with profile_control(config.session, timeout=0), booking_journal(config.session) as journal, ExitStack() as stack:
        @cache
        def get_page():
            page = stack.enter_context(open_browser())
            page.on("response", lambda response: observe_response(config, response))
            return page

        reading = session.inspect_page(config, journal, application, get_page, True)
        if reading.status != session.SessionStatus.CALENDAR_DATES or not reading.agenda_url:
            trace(config, "stage", status=reading.status, reason=reading.reason)
            return reading.status
        try:
            result = reserve(get_page(), config, journal, application, reading)
        except (Error, ValueError, ai.AIUnavailable):
            result = BookingStatus.UNVERIFIED
        trace(config, "result", status=result)
        return result


def on_opening(config, application):
    try:
        result = run_once(config, application)
    except (ProfileBusy, ConfigError, sqlite3.Error, OSError, ImportError) as exc:
        result = type(exc).__name__
    print("MEC", result, flush=True)
