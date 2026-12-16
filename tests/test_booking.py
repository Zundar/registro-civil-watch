from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import sqlite3
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from registro_civil_watch.booking import AgendaReading, BookingStatus, answer_arithmetic, book_next
from registro_civil_watch.browser import profile_control, set_control
from registro_civil_watch.config import Session


NOW = datetime(2030, 1, 15, 10, tzinfo=ZoneInfo("America/Montevideo"))
FIRST = NOW + timedelta(minutes=15)
SECOND = NOW + timedelta(minutes=30)
LATER = NOW + timedelta(minutes=45)
APPLICATION = "250001"
OPEN = AgendaReading(BookingStatus.AVAILABLE, APPLICATION, "8942", "213", "Agenda", 1, (LATER, FIRST))


@pytest.fixture
def profile(tmp_path):
    return Session(enabled=True, profile_path=tmp_path / "private")


def booked(slot):
    return replace(OPEN, status=BookingStatus.PENDING_PAYMENT, slot=slot, reference="test booking")


def test_taken_slot_refreshes_availability_and_only_records_one_booking(profile):
    read = Mock(side_effect=[
        replace(OPEN, slots=(LATER, NOW, FIRST)),
        replace(OPEN, status=BookingStatus.SLOT_TAKEN, slot=FIRST),
        replace(OPEN, slots=(LATER, SECOND, FIRST)),
        booked(SECOND),
    ])
    submit = Mock()

    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.SLOT_TAKEN
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    assert [call.args for call in submit.call_args_list] == [(FIRST,), (SECOND,)]
    assert [call.args for call in read.call_args_list] == [(None,), (FIRST,), (None,), (SECOND,)]


def test_lost_response_and_restart_preserve_intent_until_definitive_confirmation(profile):
    journal = profile.profile_path / "watcher-booking.sqlite3"

    def lose_response(slot):
        with closing(sqlite3.connect(journal)) as connection:
            assert connection.execute("SELECT status, slot FROM booking_attempt").fetchone() == (
                "intent", slot.isoformat(),
            )
        raise TimeoutError

    submit = Mock(side_effect=lose_response)
    read = Mock(side_effect=[OPEN, replace(OPEN, status=BookingStatus.UNVERIFIED)])
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.RECONCILE

    # A freshly available calendar cannot tell whether the preceding request committed.
    read = Mock(return_value=OPEN)
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.RECONCILE
    read.assert_called_once_with(FIRST)
    read = Mock(return_value=booked(FIRST))
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    read.assert_called_once_with(FIRST)
    submit.assert_called_once_with(FIRST)


def test_interruption_during_submit_can_only_resume_with_a_read(profile):
    submit = Mock(side_effect=KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        book_next(profile, APPLICATION, NOW, Mock(return_value=OPEN), submit, auto_reserve=True)

    read = Mock(return_value=replace(OPEN, status=BookingStatus.SLOT_TAKEN, slot=SECOND))
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.RECONCILE
    read.assert_called_once_with(FIRST)
    submit.assert_called_once_with(FIRST)


@pytest.mark.parametrize("mismatch", [
    {"application": "250002"}, {"procedure": "8941"}, {"office": "214"}, {"stage": "Pago"},
    {"certificate_count": 2}, {"slots": (FIRST.replace(tzinfo=None),)},
])
def test_unverified_application_or_calendar_does_not_submit(profile, mismatch):
    submit = Mock()
    read = Mock(return_value=replace(OPEN, **mismatch))
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.UNVERIFIED
    submit.assert_not_called()


def test_existing_booking_does_not_submit_and_requires_receipt(profile):
    submit = Mock()
    assert book_next(profile, APPLICATION, NOW, Mock(return_value=replace(booked(FIRST), reference=None)), submit, auto_reserve=True) == (
        BookingStatus.UNVERIFIED
    )
    assert book_next(profile, APPLICATION, NOW, Mock(return_value=booked(FIRST)), submit, auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    submit.assert_not_called()


def test_busy_profile_and_manual_control_leave_the_portal_untouched(profile):
    read, submit = Mock(), Mock()
    with profile_control(profile) as db:
        assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PAUSED
        set_control(db, "manual", "active")
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PAUSED
    read.assert_not_called()
    submit.assert_not_called()


def test_notify_only_reports_availability_without_submitting(profile):
    journal = profile.profile_path / "watcher-booking.sqlite3"
    submit = Mock()
    assert book_next(profile, APPLICATION, NOW, Mock(return_value=OPEN), submit, auto_reserve=False) == (
        BookingStatus.AVAILABLE
    )
    submit.assert_not_called()
    with closing(sqlite3.connect(journal)) as connection:
        assert connection.execute("SELECT status FROM booking_attempt").fetchall() == []


@pytest.mark.parametrize(("question", "answer"), [
    ("7 + 5", 12), ("9-4", 5), ("6 × 7", 42), ("8 x 3", 24), ("20 / 4", 5),
])
def test_familiar_arithmetic_question_is_answered_locally(question, answer):
    assert answer_arithmetic(question) == answer


@pytest.mark.parametrize("question", ["7 / 5", "1 + 2 + 3", "raiz de 4", "1 / 0"])
def test_ambiguous_or_unsupported_question_is_not_answered(question):
    assert answer_arithmetic(question) is None
