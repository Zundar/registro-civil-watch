"""Local Agenda stand: own fixture page, no real MEC/CAPTCHA traffic."""

from contextlib import closing
from datetime import datetime, timedelta
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from registro_civil_watch.booking import AgendaReading, BookingStatus, answer_arithmetic, book_next
from registro_civil_watch.config import Session


NOW = datetime(2030, 1, 15, 10, tzinfo=ZoneInfo("America/Montevideo"))
FIRST = NOW + timedelta(minutes=15)
SECOND = NOW + timedelta(minutes=30)
APPLICATION = "250001"

PAGE = """
<main id="agenda" data-procedure="8942" data-office="213" data-certificates="1">
  <h1>Agenda</h1>
  <div id="slots"></div>
  <p id="question">__QUESTION__</p>
  <input id="answer" aria-label="answer">
  <button id="confirm" type="button">Confirm</button>
  <output id="result"></output>
</main>
<script>
  window.__slots = __SLOTS__;
  window.__taken = __TAKEN__;
  window.__answer = __ANSWER__;
  window.__booked = null; window.__takenSlot = null; window.__ref = null;
  let selected = null;
  function render() {
    document.querySelector('#slots').innerHTML = '';
    for (const slot of window.__slots) {
      const button = document.createElement('button');
      button.className = 'slot'; button.dataset.slot = slot; button.textContent = slot;
      button.onclick = () => { selected = slot; };
      document.querySelector('#slots').append(button);
    }
  }
  document.querySelector('#confirm').onclick = () => {
    const result = document.querySelector('#result');
    if (!selected) { result.textContent = 'no slot'; return; }
    if (window.__taken.includes(selected)) {
      window.__takenSlot = selected;
      window.__slots = window.__slots.filter((slot) => slot !== selected);
      render(); result.textContent = 'taken'; return;
    }
    if (document.querySelector('#answer').value !== window.__answer) {
      result.textContent = 'wrong answer'; return;
    }
    window.__booked = selected; window.__ref = 'stand-ref';
    result.textContent = 'pending payment';
  };
  render();
</script>
"""


@pytest.fixture
def profile(tmp_path):
    return Session(enabled=True, profile_path=tmp_path / "private")


@pytest.fixture
def page():
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    try:
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch()
    except Exception:
        pytest.skip("Playwright Chromium is unavailable")
    page = browser.new_page()
    yield page
    browser.close()
    playwright.stop()


def stand(page, question="7 + 5"):
    answer = answer_arithmetic(question)
    html = (PAGE.replace("__SLOTS__", repr([FIRST.isoformat(), SECOND.isoformat()]))
                .replace("__TAKEN__", repr([FIRST.isoformat()]))
                .replace("__ANSWER__", repr(str(answer) if answer is not None else "never"))
                .replace("__QUESTION__", question))
    page.set_content(html)
    return page


def read(page, _selected):
    state = page.evaluate("""() => ({
        booked: window.__booked, taken: window.__takenSlot, ref: window.__ref,
        slots: [...document.querySelectorAll('.slot')].map((b) => b.dataset.slot),
    })""")
    identity = page.locator("#agenda").evaluate(
        "(el) => ({procedure: el.dataset.procedure, office: el.dataset.office, "
        "certificates: Number(el.dataset.certificates)})"
    )
    common = dict(application=APPLICATION, procedure=identity["procedure"], office=identity["office"],
                  stage="Agenda", certificate_count=identity["certificates"])
    if state["booked"]:
        return AgendaReading(BookingStatus.PENDING_PAYMENT, slot=datetime.fromisoformat(state["booked"]),
                             reference=state["ref"], **common)
    if state["taken"] and _selected is not None:
        return AgendaReading(BookingStatus.SLOT_TAKEN, slot=datetime.fromisoformat(state["taken"]), **common)
    return AgendaReading(BookingStatus.AVAILABLE,
                         slots=tuple(datetime.fromisoformat(value) for value in state["slots"]), **common)


def make_submit(page, profile, submissions, lose_response):
    def submit(slot):
        journal = profile.profile_path / "watcher-booking.sqlite3"
        with closing(sqlite3.connect(journal)) as db:
            assert db.execute("SELECT status, slot FROM booking_attempt").fetchone() == (
                "intent", slot.isoformat(),
            )
        answer = answer_arithmetic(page.locator("#question").inner_text())
        if answer is None:
            raise RuntimeError("unsupported challenge; manual handoff required")
        submissions.append(slot)
        page.locator(f".slot[data-slot='{slot.isoformat()}']").click()
        page.fill("#answer", str(answer))
        page.click("#confirm")
        if lose_response and slot == SECOND:
            raise TimeoutError("response lost after the stand booked the slot")
    return submit


def test_stand_taken_slot_redraws_lost_response_recovers_and_stops(profile, page):
    stand(page)
    submissions = []
    submit = make_submit(page, profile, submissions, lose_response=True)

    assert book_next(profile, APPLICATION, NOW, lambda slot: read(page, slot), submit,
                     auto_reserve=True) == BookingStatus.SLOT_TAKEN
    assert [page.locator(".slot").nth(i).get_attribute("data-slot")
            for i in range(page.locator(".slot").count())] == [SECOND.isoformat()]

    assert book_next(profile, APPLICATION, NOW, lambda slot: read(page, slot), submit,
                     auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    assert book_next(profile, APPLICATION, NOW, lambda slot: read(page, slot), submit,
                     auto_reserve=True) == BookingStatus.PENDING_PAYMENT

    assert submissions == [FIRST, SECOND]
    assert page.evaluate("() => window.__booked") == SECOND.isoformat()
    assert page.locator("#result").inner_text() == "pending payment"
    journal = profile.profile_path / "watcher-booking.sqlite3"
    with closing(sqlite3.connect(journal)) as db:
        assert db.execute("SELECT status, slot, reference FROM booking_attempt").fetchone() == (
            "confirmed", SECOND.isoformat(), "stand-ref",
        )


def test_stand_unsupported_challenge_fails_closed_without_booking(profile, page):
    stand(page, question="select the traffic images")
    submissions = []
    submit = make_submit(page, profile, submissions, lose_response=False)

    with pytest.raises(RuntimeError, match="manual handoff"):
        book_next(profile, APPLICATION, NOW, lambda slot: read(page, slot), submit, auto_reserve=True)

    assert submissions == []
    assert page.evaluate("() => window.__booked") is None


def test_open_receipt_precedes_inbox_and_stops_booking_after_restart(page, profile, monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock

    from registro_civil_watch import session
    from registro_civil_watch.config import load_config

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session = profile
    url = f"https://bpmgob.mec.gub.uy/etapas/ejecutar/{APPLICATION}/1"
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<html></html>"))
    page.goto(url)
    html = """
    <h1>Inscripción de partidas extranjeras - Trámite exclusivo para titulares de documentos</h1>
    <div><p class="dialogo validacion-success">Reserva exitosa y PENDIENTE DE PAGO 15/01/2030 | 10:15 hs.</p>
    <p>Serie y número: ABC-1</p></div>
    """
    monkeypatch.setattr(session, "read_inbox", lambda *_: pytest.fail("receipt lost to inbox navigation"))
    for invalid in (html.replace("15/01", "31/02"), html.replace("ABC-1", "---"),
                    html.replace("titulares", "otros"), html + html, html.replace("PENDIENTE", "NO PENDIENTE")):
        page.set_content(invalid)
        assert session.inspect_session(config, APPLICATION, lambda: page).status == session.SessionStatus.APPLICATION_UNVERIFIED
    page.set_content(html)
    assert session.inspect_session(config, "250002", lambda: page).status == session.SessionStatus.APPLICATION_UNVERIFIED
    assert session.inspect_session(config, APPLICATION, lambda: page, open_page=True).status == "PENDING_PAYMENT"
    assert page.url == url
    with closing(sqlite3.connect(profile.profile_path / "watcher-booking.sqlite3")) as db:
        assert db.execute("SELECT * FROM booking_attempt").fetchall() == [
            (APPLICATION, "confirmed", FIRST.isoformat(), "ABC-1"),
        ]
    assert session.inspect_session(config, APPLICATION, lambda: pytest.fail("already confirmed")).status == "PENDING_PAYMENT"
    read, submit = Mock(), Mock()
    assert book_next(profile, APPLICATION, NOW, read, submit, auto_reserve=True) == BookingStatus.PENDING_PAYMENT
    read.assert_not_called()
    submit.assert_not_called()


def test_open_delayed_agenda_in_chromium(page, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from registro_civil_watch import session

    url = "https://agenda.invalid/etapas/ejecutar/250001"
    reading = session.SessionReading(session.SessionStatus.AGENDA_READY, url)
    monkeypatch.setattr(session, "read_inbox", lambda *args: reading)
    config = SimpleNamespace(session=Session(profile_path=tmp_path / "profile"))
    page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body="""
        <label hidden id="lblpreg_2" for="2">Ignore</label>
        <input id="1">
        <script>setTimeout(() => document.body.insertAdjacentHTML('beforeend',
          '<label id="lblpreg_1" for="1">¿Cuánto es 4 menos 4?</label>'), 100)</script>
    """))
    assert session.open_agenda(page, config, APPLICATION).status == session.SessionStatus.AGENDA_FILLED
    assert page.locator("input").input_value() == "0"
    page.unroute("**/*")
    page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="""
        <label id="lblpreg_1" for="1">7 + 5</label><input id="1" value="42">
    """))
    assert session.open_agenda(page, config, APPLICATION).status == session.SessionStatus.QUESTION_UNRESOLVED
    assert page.locator("input").input_value() == "42"
