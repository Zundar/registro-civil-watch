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

from . import ai, session, telegram, telemetry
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


# Scope discovery to calendar controls. Never expose arbitrary selectors, URLs or scripts to the model.
CONTROLS = r"""() => {
 const seen = new Set(), result = [];
 for (const el of document.querySelectorAll(
   'button, a, [role=button], [role=option], [role=radio], input[type=radio], input[type=button], [onclick], [data-time]')) {
   if (!el.checkVisibility({visibilityProperty:true}) || el.matches(':disabled, [aria-disabled=true]') ||
       el.closest('.ui-state-disabled,[aria-disabled=true], [inert]') ||
       (el.form && el.type === 'submit') || el.hasAttribute('formaction') ||
       (el.tagName === 'A' && el.getAttribute('href') && !el.getAttribute('href').startsWith('#'))) continue;
   const label = (el.labels?.[0]?.innerText || el.innerText || el.getAttribute('aria-label') || el.value || '').trim();
   const cell = el.closest('[data-year][data-month]');
   const picker = el.closest('#datepickerinline, .ui-datepicker, [role=grid], [data-calendar]');
   const panel = el.closest('[id*=horas_cupos], [id*=horario], [class*=horario], [data-slots], [role=listbox], [role=radiogroup], fieldset');
   let kind, value;
   if (picker && cell && /^\d{4}$/.test(cell.dataset.year) && /^\d{1,2}$/.test(cell.dataset.month) && /^\d{1,2}$/.test(label)) {
     kind='day'; value=cell.dataset.year+'-'+String(Number(cell.dataset.month)+1).padStart(2,'0')+'-'+label.padStart(2,'0');
   } else if (picker && /^\d{4}-\d{2}-\d{2}$/.test(el.dataset.date || '')) {
     kind='day'; value=el.dataset.date;
   } else if (picker && (el.matches('.ui-datepicker-next') || /^(siguiente|mes siguiente|next month)$/i.test(label))) {
     kind='next'; value='';
   } else if (panel && /^(?:[01]?\d|2[0-3]):[0-5]\d(?:\s*hs?\.?)?$/i.test(label)) {
     kind='time'; value=label.slice(0,label.indexOf(':')+3).padStart(5,'0');
   } else continue;
   if (seen.has(el)) continue;
   seen.add(el);
   result.push({kind, value, tag:el.tagName, el});
 }
 return result;
}"""


def observe(page):
    """Pin each allowed action to the element that generated this observation."""
    snapshot = page.evaluate_handle(CONTROLS)
    data = snapshot.evaluate("items => items.map(({kind,value,tag}) => ({kind,value,tag}))")
    return snapshot, data


def reserve(page, config, journal, application, calendar):
    from playwright.sync_api import Error

    url = session.MEC_INBOX.replace("/inbox", "/ejecutar/" + application)
    action = url.replace("/ejecutar/", "/ejecutar_form/") + "/1"
    office = config.calendar.office_id
    unsupported = BookingStatus.UNVERIFIED

    def bound():
        return (page.url == url and office == "213" and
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
    day = selected = None
    for _ in range(16):
        if not bound():
            return unsupported
        snapshot, items = observe(page)
        actions = {"inspect_calendar": [], "stop": []}
        now = datetime.now(ZONE)
        summary = None
        if selected:
            summary = verified_summary(page, selected, action)
            if summary:
                actions["confirm_booking"] = []
        elif day:
            times = {i: datetime.fromisoformat(day + "T" + item["value"]).replace(tzinfo=ZONE)
                     for i, item in enumerate(items) if item["kind"] == "time"}
            future = {i: t for i, t in times.items() if t > now}
            if future:
                actions["select_time"] = list(future)
        else:
            visible = [i for i, item in enumerate(items) if item["kind"] == "day" and item["value"] in days]
            if visible:
                actions["select_day"] = visible
            if not any(items[i]["value"] == days[0] for i in visible) and any(i["kind"] == "next" for i in items):
                actions["next_month"] = []
        state = {"available_dates": days, "selected_day": day, "previous_actions": history,
                 "controls": [dict(item, option=i) for i, item in enumerate(items)],
                 "summary": selected.isoformat() if summary else None}
        trace(config, "observe", controls=items, dates=days, summary=state["summary"])
        started = time_ns()
        name, option = ai.decide(config, state, actions)
        telemetry.emit(config, "agent.tool", name, started)
        trace(config, "tool", name=name, option=option)
        history.append(name)
        if name == "stop" or name not in actions or not bound():
            return unsupported
        if name == "inspect_calendar":
            if history.count(name) >= 3:
                return unsupported
            page.wait_for_timeout(800)
            continue
        if name == "confirm_booking":
            if not selected or not summary or selected <= datetime.now(ZONE):
                return unsupported
            return submit_once(page, journal, application, url, action, selected, bound, config)
        if name == "next_month":
            candidates = [i for i, item in enumerate(items) if item["kind"] == "next"]
            if len(candidates) != 1:
                return unsupported
            option = candidates[0]
        elif option not in actions[name]:
            return unsupported
        control = snapshot.evaluate_handle("(items, i) => items[i].el", option).as_element()
        if not control or not control.is_visible() or not control.is_enabled():
            return unsupported
        if not snapshot.evaluate("(items, i) => {const live = (" + CONTROLS + ")(); "
                                 "return live[i]?.el === items[i].el && live.length === items.length && "
                                 "live.every((e,j) => e.kind === items[j].kind && e.value === items[j].value)}", option):
            continue
        if name == "select_day":
            day = items[option]["value"]
            if day != days[0]:
                return unsupported
        if name == "select_time":
            selected = future[option]
            if selected <= datetime.now(ZONE) or selected != min(future.values()) or list(future.values()).count(selected) != 1:
                return unsupported
        control.click(timeout=4000)
        page.wait_for_timeout(450)
    return unsupported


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
