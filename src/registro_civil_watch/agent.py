"""Bounded exploration of a verified MEC calendar in the existing browser tab."""

from contextlib import ExitStack
from datetime import date, datetime
from functools import cache
import json
import re
import sqlite3
from time import time_ns
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from . import ai, playwright_tool, session, telegram, telemetry
from .booking import AgendaReading, BookingStatus, advance, booking_journal
from .browser import ProfileBusy, open_browser, profile_control
from .config import ConfigError

ZONE = ZoneInfo("America/Montevideo")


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


def reserve(page, config, journal, application, calendar):
    from playwright.sync_api import Error

    url = session.MEC_INBOX.replace("/inbox", "/ejecutar/" + application)
    action = url.replace("/ejecutar/", "/ejecutar_form/") + "/1"
    unsupported = BookingStatus.UNVERIFIED

    def bound():
        return (page.url == url and config.calendar.office_id == "213" and
                session.normalize_label(page.locator("h1:visible").inner_text(timeout=3000)) == session.PROCEDURE
                and page.locator('input[name^=recurso_][value="213"]:checked').count() == 1
                and page.locator('#filto_cualquiera:checked').count() == 1)

    if (config.booking.mode != "auto_reserve" or calendar.agenda_url != url
            or application != session.application_id(config) or not bound()):
        return unsupported
    prior = journal.execute("SELECT status FROM booking_attempt WHERE application = ?", (application,)).fetchone()
    if prior and prior[0] in {"confirmed", "intent"}:
        return BookingStatus.PENDING_PAYMENT if prior[0] == "confirmed" else BookingStatus.BOOKING_UNCONFIRMED

    days = sorted({d for d in calendar.dates if date.fromisoformat(d) >= datetime.now(ZONE).date()})
    if not days:
        return BookingStatus.NO_FUTURE_SLOT
    history = []
    times = set()
    result = {}
    with playwright_tool.workspace(page) as view:
        for _ in range(16):
            if not bound():
                return unsupported
            view.set_content(page.evaluate(playwright_tool.SNAPSHOT), wait_until="domcontentloaded")
            now = datetime.now(ZONE)
            # Check the earliest offered time independently of the model and its selectors.
            offered = view.locator("body").evaluate(r"""body => [...body.querySelectorAll('*')]
              .filter(e => e.checkVisibility() && !e.closest(':disabled,[aria-disabled=true],.ui-state-disabled'))
              .map(e => (e.innerText || e.value || e.getAttribute('aria-label') || '').trim())
              .filter(s => /^(?:[01]?\d|2[0-3]):[0-5]\d(?:\s*hs?\.?)?$/i.test(s))
              .map(s => s.slice(0,s.indexOf(':')+3).padStart(5,'0'))""")
            times.update(datetime.fromisoformat(days[0] + "T" + t).replace(tzinfo=ZONE) for t in offered)
            state = {"dates": days, "now": now.isoformat(timespec="minutes"),
                     "snapshot": view.locator("body").aria_snapshot(timeout=3000)[:9000],
                     "history": history[-6:], **result}
            started = time_ns()
            source = ai.decide(config, state)
            if source == "STOP":
                return unsupported
            if source.startswith("BOOK "):
                selected = min((t for t in times if t > datetime.now(ZONE)), default=None)
                if not selected or source != selected.strftime("BOOK %Y-%m-%d %H:%M") or not bound():
                    return unsupported
                if not verified_summary(page, selected, action):
                    return unsupported
                break
            try:
                name = playwright_tool.expression(source)[-1][0]
                result = playwright_tool.execute(page, view, source)
                page.wait_for_timeout(350)
            except (Error, SyntaxError, ValueError, TypeError, OverflowError, RecursionError) as exc:
                name = "rejected"
                result = {"error": type(exc).__name__}
            history.append({"expression": source, "error": result.get("error")})
            telemetry.emit(config, "agent.tool", name, started)
            trace(config, "playwright", method=name, dates=days, times=sorted(set(offered)))
        else:
            return unsupported
    return submit_once(page, journal, application, url, action, selected, bound, config)


def verified_summary(page, slot, action):
    summary = page.locator("#confirmar_fecha_hora_seleccionada:visible, [data-booking-summary]:visible")
    if summary.count() != 1:
        return None
    text = summary.inner_text(timeout=3000)
    if (re.findall(r"\b\d{2}/\d{2}/\d{4}\b", text) != [slot.strftime("%d/%m/%Y")]
            or re.findall(r"\b\d{1,2}:\d{2}\b", text) != [slot.strftime("%H:%M")]):
        return None
    button = page.locator("#btn_siguiente_ciudadano:visible").element_handle(timeout=3000)
    if button and button.evaluate("""(b, action) => b.form?.method === 'post' && b.form.action === action
        && !b.hasAttribute('formaction') && !b.hasAttribute('formmethod')
        && b.innerText.trim() === 'Siguiente' && !b.form.querySelector('input[type=password]')""", action):
        return button
    return None


def submit_once(page, db, application, url, action, selected, bound, config):
    from playwright.sync_api import Error

    def read(attempt):
        if attempt is None:
            return AgendaReading(BookingStatus.AVAILABLE, application, "8942", "213", "Agenda", 1, (selected,))
        page.locator("p.dialogo.validacion-success:visible").wait_for(timeout=25_000)
        receipt = session.read_receipt(page, url + "/1")
        if receipt:
            return AgendaReading(BookingStatus.PENDING_PAYMENT, application, "8942", "213", "Agenda", 1,
                                 slot=receipt[0], reference=receipt[1])
        return AgendaReading(BookingStatus.BOOKING_UNCONFIRMED, application, "8942", "213", "Agenda", 1)

    button = verified_summary(page, selected, action)
    if not button or not bound():
        return BookingStatus.UNVERIFIED

    def submit(slot):
        trace(config, "confirm", slot=slot.isoformat(), selector="#btn_siguiente_ciudadano")
        button.click(timeout=15000, no_wait_after=True)

    try:
        return advance(db, application, datetime.now(ZONE), read, submit, auto_reserve=True)
    except Error:
        return BookingStatus.BOOKING_UNCONFIRMED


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

        row = journal.execute("SELECT status FROM booking_attempt WHERE application = ?", (application,)).fetchone()
        if row and row[0] == "confirmed":
            return BookingStatus.PENDING_PAYMENT
        telegram.notify(config, "Проверяю персональный календарь." if not row else "Проверяю результат прошлой записи.")
        started = time_ns()
        reading = session.inspect_page(config, journal, application, get_page, True)
        telemetry.emit(config, "mec.agenda", reading.status, started)
        if reading.status != session.SessionStatus.CALENDAR_DATES or not reading.agenda_url:
            trace(config, "stage", status=reading.status, reason=reading.reason)
            result = reading.status
        else:
            try:
                result = reserve(get_page(), config, journal, application, reading)
            except (Error, ValueError, ai.AIUnavailable):
                result = BookingStatus.UNVERIFIED
            trace(config, "result", status=result)
        if result == BookingStatus.PENDING_PAYMENT:
            slot, = journal.execute("SELECT slot FROM booking_attempt WHERE application = ?", (application,)).fetchone()
            when = datetime.fromisoformat(slot).astimezone(ZONE).strftime("%d.%m.%Y %H:%M")
            telegram.notify(config, f"Бронь оформлена на {when} (Монтевидео). Требуется оплата.")
        else:
            messages = {
                "LOGIN_REQUIRED": "Требуется вход в MEC.",
                "CALENDAR_EMPTY": "В персональном календаре нет свободных дат.",
                "BOOKING_UNCONFIRMED": "Результат бронирования неизвестен. Повторная отправка заблокирована.",
                "NO_FUTURE_SLOT": "Нет доступного будущего времени.",
            }
            telegram.notify(config, messages.get(result, f"Автозапись остановлена ({result}). Проверьте состояние заявки."))
        return result


def on_opening(config, application):
    started = time_ns()
    try:
        result = run_once(config, application)
    except (ProfileBusy, ConfigError, sqlite3.Error, OSError, ImportError) as exc:
        result = type(exc).__name__
        telegram.notify(config, f"Ошибка запуска автозаписи ({result}).")
    telemetry.emit(config, "agent.run", result, started)
    print("MEC", result, flush=True)
