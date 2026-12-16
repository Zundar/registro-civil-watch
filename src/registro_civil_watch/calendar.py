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
SLOT_LABEL = re.compile(
    r"(?:[^\W\d_]+\s+)?(\d{1,2})\s+de\s+([^\W\d_]+)"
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
    day, month_label, year_label, hour, minute = match.groups()
    month = MONTHS.get(month_label)
    if month is None:
        return None
    year = int(year_label) if year_label else now.year + (month < now.month)
    try:
        slot = datetime(year, month, int(day), int(hour), int(minute), tzinfo=now.tzinfo)
    except ValueError:
        return None
    return slot if slot > now else None


def parse_calendar(html: str, calendar: Calendar, now: datetime) -> Reading:
    form = BeautifulSoup(html, "html.parser").find("form", id="form")
    if form is None or not matches_calendar(form, calendar):
        return Reading(UNKNOWN, reason="unexpected calendar")

    buttons = [button for button in form.select(".btn-turno") if active_button(button)]
    if buttons:
        slots = {parse_slot(button.get_text(" ", strip=True), now) for button in buttons}
        slots.discard(None)
        if slots:
            return Reading(OPEN, tuple(sorted(slots)))
        return Reading(UNKNOWN, reason="unrecognized available time")

    warning = form.find(id="form:warnSinCupos")
    if warning and visible(warning) and CLOSED_MESSAGE in normalized(warning.get_text(" ", strip=True)):
        return Reading(CLOSED)
    return Reading(UNKNOWN, reason="no verified availability indicator")
