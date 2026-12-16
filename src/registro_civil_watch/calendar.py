"""Interpret the public SAE calendar without submitting or retaining the page."""

from dataclasses import dataclass
from datetime import datetime
from itertools import chain
import re
from typing import Literal

from bs4 import BeautifulSoup, Tag

from .config import Calendar

OPEN = "OPEN"
CLOSED = "CLOSED"
UNKNOWN = "UNKNOWN"

MONTHS = dict(zip(
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split(),
    range(1, 13),
))
MONTHS["setiembre"] = 9
WEEKDAYS = "lunes martes miércoles jueves viernes sábado domingo".split()
SLOT_LABEL = re.compile(
    r"(?:([^\W\d_]+)\s+)?(\d{1,2})\s+de\s+([^\W\d_]+)"
    r"(?:\s+de\s+(\d{4}))?\s*[-–]\s*(\d{1,2}):(\d{2})",
    re.IGNORECASE,
)
HIDDEN_CLASSES = {"hidden", "d-none", "ui-helper-hidden", "ui-helper-hidden-accessible"}
DISABLED_CLASSES = {"disabled", "ui-state-disabled"}
CLOSED_MESSAGE = "no hay cupos disponibles"


@dataclass(frozen=True)
class Reading:
    status: Literal["OPEN", "CLOSED", "UNKNOWN"]
    slots: tuple[datetime, ...] = ()
    retry_after: int = 0
    reason: str = ""


def normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def hidden(tag: Tag) -> bool:
    style = "".join(str(tag.get("style", "")).casefold().split())
    return (
        tag.has_attr("hidden")
        or tag.get("aria-hidden") == "true"
        or bool(HIDDEN_CLASSES.intersection(tag.get("class", ())))
        or "display:none" in style
        or "visibility:hidden" in style
    )


def disabled(tag: Tag) -> bool:
    return (
        tag.has_attr("disabled")
        or tag.get("aria-disabled") == "true"
        or bool(DISABLED_CLASSES.intersection(tag.get("class", ())))
    )


def visible(tag: Tag) -> bool:
    return not any(hidden(node) for node in chain((tag,), tag.parents))


def active_button(tag: Tag) -> bool:
    return visible(tag) and not any(disabled(node) for node in chain((tag,), tag.parents))


def matches_calendar(form: Tag, calendar: Calendar) -> bool:
    heading = form.find("h1")
    if heading is None or normalized(heading.get_text(" ", strip=True)) != normalized(calendar.expected_title):
        return False
    offices = form.select('#recurso input[type="radio"][checked]')
    if len(offices) != 1 or offices[0].get("value") != calendar.office_id:
        return False
    label = form.find("label", attrs={"for": offices[0].get("id", "")})
    return label is not None and normalized(label.get_text(" ", strip=True)).startswith(normalized(calendar.office_label))


def parse_slot(text: str, now: datetime) -> datetime | None:
    match = SLOT_LABEL.fullmatch(normalized(text))
    if match is None:
        return None
    weekday, day, month_label, year_label, hour, minute = match.groups()
    month = MONTHS.get(month_label)
    if month is None or (weekday is None and year_label is None):
        return None
    year = int(year_label) if year_label else now.year + (month < now.month)
    try:
        slot = datetime(year, month, int(day), int(hour), int(minute), tzinfo=now.tzinfo)
    except ValueError:
        return None
    return slot if weekday is None or weekday == WEEKDAYS[slot.weekday()] else None


def visible_text(tag: Tag) -> str:
    return " ".join(value.strip() for value in tag.strings if visible(value.parent))


def read_slots(buttons: list[Tag], now: datetime) -> Reading:
    dates = set()
    for button in buttons:
        slot = parse_slot(visible_text(button), now)
        if slot is None:
            return Reading(UNKNOWN, reason="unrecognized available time")
        if slot > now:
            dates.add(slot)
    if not dates:
        return Reading(UNKNOWN, reason="no verified future time")
    return Reading(OPEN, tuple(sorted(dates)))


def parse_calendar(html: str, calendar: Calendar, now: datetime) -> Reading:
    form = BeautifulSoup(html, "html.parser").find("form", id="form")
    if form is None or not matches_calendar(form, calendar):
        return Reading(UNKNOWN, reason="unexpected calendar")

    buttons = [button for button in form.select(".btn-turno") if active_button(button)]
    if buttons:
        return read_slots(buttons, now)

    warning = form.find(id="form:warnSinCupos")
    if warning and CLOSED_MESSAGE in normalized(visible_text(warning)):
        return Reading(CLOSED)
    return Reading(UNKNOWN, reason="no verified availability indicator")
