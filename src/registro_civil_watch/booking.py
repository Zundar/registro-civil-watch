"""Persist booking intent independently of the browser control transaction."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Callable
import re
import sqlite3

from .browser import ProfileBusy, profile_control
from .config import Session


class BookingStatus(StrEnum):
    UNVERIFIED = "UNVERIFIED"
    AVAILABLE = "AVAILABLE"
    NO_FUTURE_SLOT = "NO_FUTURE_SLOT"
    SLOT_TAKEN = "SLOT_TAKEN"
    BOOKING_UNCONFIRMED = "BOOKING_UNCONFIRMED"
    PENDING_PAYMENT = "PENDING_PAYMENT"
    PAUSED = "PAUSED"


@dataclass(frozen=True)
class AgendaReading:
    status: BookingStatus
    application: str = field(repr=False)
    procedure: str
    office: str
    stage: str
    certificate_count: int
    slots: tuple[datetime, ...] = ()
    slot: datetime | None = None
    reference: str | None = field(default=None, repr=False)


ARITHMETIC = re.compile(r"(\d{1,6})\s*([+\-*x×/÷])\s*(\d{1,6})\s*=?", re.IGNORECASE)
NEIGHBOR = re.compile(
    r"¿?cu[aá]l es el n[uú]mero que viene (antes|despu[eé]s) del ([0-9]{1,6})[?]?", re.I,
)
SPANISH = re.compile(r"¿?cu[aá]nto es ([0-9]{1,6}) (más|mas|menos|por|dividido entre) ([0-9]{1,6})[?]?", re.I)
OPERATORS = {"más": "+", "mas": "+", "menos": "-", "por": "*", "dividido entre": "/"}


def answer_arithmetic(question: str) -> int | None:
    """Answer a supported integer question, or return None."""
    question = " ".join(question.split())
    if neighbor := NEIGHBOR.fullmatch(question):
        return int(neighbor[2]) + (-1 if neighbor[1].lower() == "antes" else 1)
    if words := SPANISH.fullmatch(question):
        question = words[1] + OPERATORS[words[2].lower()] + words[3]
    match = ARITHMETIC.fullmatch(question)
    if match is None:
        return None
    left, operator, right = int(match[1]), match[2].casefold(), int(match[3])
    if operator == "+":
        return left + right
    if operator == "-":
        return left - right
    if operator in "*x×":
        return left * right
    if operator in "/÷" and right and left % right == 0:
        return left // right
    return None


def record(db, application: str, status: str, slot: datetime, reference: str | None = None) -> None:
    with db:
        db.execute(
            "INSERT INTO booking_attempt VALUES (?, ?, ?, ?) "
            "ON CONFLICT (application) DO UPDATE SET status = excluded.status, "
            "slot = excluded.slot, reference = excluded.reference",
            (application, status, slot.isoformat(), reference),
        )


def verified(reading: AgendaReading, application: str) -> bool:
    return (reading.application, reading.procedure, reading.office, reading.certificate_count) == (
        application, "8942", "213", 1,
    )


def verify_submission(db, application: str, slot: datetime, reading: AgendaReading) -> BookingStatus:
    if verified(reading, application):
        if confirmed(reading):
            record(db, application, "confirmed", reading.slot, reading.reference)
            return BookingStatus.PENDING_PAYMENT
        # SLOT_TAKEN means MEC rejected this specific attempt and ruled out a booking.
        if reading.status == BookingStatus.SLOT_TAKEN and reading.slot == slot and reading.stage == "Agenda":
            record(db, application, "taken", slot)
            return BookingStatus.SLOT_TAKEN
    return BookingStatus.BOOKING_UNCONFIRMED


def confirmed(reading: AgendaReading) -> bool:
    return (
        reading.status == BookingStatus.PENDING_PAYMENT
        and reading.slot is not None
        and reading.slot.utcoffset() is not None
        and bool(reading.reference and reading.reference.strip())
    )


def advance(
    db: sqlite3.Connection,
    application: str,
    now: datetime,
    read: Callable[[datetime | None], AgendaReading],
    submit: Callable[[datetime], None],
    *,
    auto_reserve: bool,
) -> BookingStatus:
    row = db.execute("SELECT status, slot FROM booking_attempt WHERE application = ?", (application,)).fetchone()
    if row and row[0] == "confirmed":
        return BookingStatus.PENDING_PAYMENT
    previous = datetime.fromisoformat(row[1]) if row else None
    if row and row[0] == "intent":
        return verify_submission(db, application, previous, read(previous))

    reading = read(None)
    if not verified(reading, application):
        return BookingStatus.UNVERIFIED
    if confirmed(reading):
        record(db, application, "confirmed", reading.slot, reading.reference)
        return BookingStatus.PENDING_PAYMENT
    if reading.status != BookingStatus.AVAILABLE or reading.stage != "Agenda":
        return BookingStatus.UNVERIFIED
    if any(slot.utcoffset() is None for slot in reading.slots):
        return BookingStatus.UNVERIFIED
    slot = min((slot for slot in reading.slots if slot > now and slot != previous), default=None)
    if slot is None:
        return BookingStatus.NO_FUTURE_SLOT
    if not auto_reserve:
        return BookingStatus.AVAILABLE

    record(db, application, "intent", slot)
    try:
        submit(slot)
    except OSError:
        pass
    return verify_submission(db, application, slot, read(slot))


def book_next(
    session: Session,
    application: str,
    now: datetime,
    read: Callable[[datetime | None], AgendaReading],
    submit: Callable[[datetime], None],
    *,
    auto_reserve: bool,
) -> BookingStatus:
    """Run one booking pass; the portal must bind every read to the selected application."""
    try:
        with profile_control(session, timeout=0):
            with booking_journal(session) as db:
                return advance(db, application, now, read, submit, auto_reserve=auto_reserve)
    except ProfileBusy:
        return BookingStatus.PAUSED


@contextmanager
def booking_journal(session: Session):
    with closing(sqlite3.connect(session.profile_path / "watcher-booking.sqlite3")) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS booking_attempt (application TEXT PRIMARY KEY, "
            "status TEXT NOT NULL CHECK (status IN ('intent','taken','confirmed')), "
            "slot TEXT NOT NULL, reference TEXT)"
        )
        yield db
