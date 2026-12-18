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


@pytest.mark.parametrize(("scenario", "expected"), [
    ("empty", "CALENDAR_EMPTY"), ("dates", "CALENDAR_DATES"), ("broken", "UNAVAILABLE"),
    ("wrong_action", "APPLICATION_UNVERIFIED"), ("lost", "UNAVAILABLE"), ("receipt", "PENDING_PAYMENT"),
])
def test_personal_calendar_once(page, profile, monkeypatch, scenario, expected):
    from pathlib import Path
    from registro_civil_watch import session
    from registro_civil_watch.config import load_config

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session = profile
    monkeypatch.setenv("MEC_APPLICATION_ID", APPLICATION)
    monkeypatch.setattr(session, "MEC_INBOX", "https://mec.invalid/etapas/inbox")
    url = session.MEC_INBOX.replace("inbox", f"ejecutar/{APPLICATION}")
    action = url.replace("/ejecutar/", "/ejecutar_form/") + "/0"
    heading = f"<h1>{session.PROCEDURE}</h1>"
    form = heading + f"""
    <form method="post" action="{action if scenario != 'wrong_action' else action[:-1]+'1'}">
      <input name="cantidad_de_partidas_a_registrar" value="1">
      <input type="radio" checked name="terminos_de_la_clausula" value="acepto">
      <label for="42" id="lblpreg_42">4 - 4</label><input name="pregunta" id="42">
      <button id="btn_siguiente_ciudadano">Siguiente</button>
    </form>"""
    office = heading + """
    <input type="radio" name="recurso_1" value="213" onchange="loadDates()">
    <input type="radio" checked id="filto_cualquiera">
    <input type="hidden" id="fechas_disponibles">
    <div id="datepickerinline"></div>
    <form method="post" action="/unexpected"><button id="btn_siguiente_ciudadano">Siguiente</button></form>
    <script>
    async function loadDates() {
      const data = await (await fetch('/etapas/agenda_sae_api_disponibilidades')).json();
      fechas_disponibles.value = JSON.stringify(data.disponibilidades);
      datepickerinline.innerHTML = '<table class="ui-datepicker-calendar"><tr><td>1</td></tr></table>';
    }
    </script>"""
    receipt = heading + """<div><p class="dialogo validacion-success">Reserva exitosa y PENDIENTE DE PAGO 15/01/2030 | 10:15 hs.</p>
    <p>Serie y número: ABC-1</p></div>"""
    posts = []

    def route_request(route):
        request = route.request
        if request.method == "POST":
            posts.append(request.url)
            assert request.url == action and "pregunta=0" in request.post_data
            if scenario == "lost":
                return route.fulfill(content_type="text/html", body="<p class='dialogo validacion-error'>Error</p>")
            target = url + ("/1" if scenario == "receipt" else "")
            return route.fulfill(content_type="text/html", body=f"<script>location.replace('{target}')</script>")
        if request.url.endswith("/agenda_sae_api_disponibilidades"):
            days = ["10/02/2030", "31/01/2030"] if scenario == "dates" else []
            return route.fulfill(json={} if scenario == "broken" else {"disponibilidades": days})
        body = form if not posts or scenario == "lost" else receipt if scenario == "receipt" else office
        return route.fulfill(content_type="text/html; charset=utf-8", body=body)

    page.route("**/*", route_request)
    monkeypatch.setattr(session, "read_inbox", lambda *_: session.SessionReading(session.SessionStatus.AGENDA_READY, url))
    reading = session.inspect_session(config, APPLICATION, lambda: page, open_page=True)
    assert reading.status == expected
    if scenario == "dates":
        assert reading.dates == ("2030-01-31", "2030-02-10")
    if scenario in {"lost", "receipt"}:
        again = session.inspect_session(config, APPLICATION, lambda: page, open_page=True)
        assert again.status == expected
        if scenario == "lost":
            assert reading.reason == "FORM_ERROR"
            assert again.reason == "FORM_ERROR"
    assert posts == ([] if scenario == "wrong_action" else [action] * (2 if scenario == "lost" else 1))


@pytest.mark.parametrize(("scenario", "expected"), [
    ("ok", "PENDING_PAYMENT"), ("later", "UNVERIFIED"), ("payment", "UNVERIFIED"),
    ("different_time", "UNVERIFIED"), ("notify", "UNVERIFIED"), ("unknown", "UNVERIFIED"),
])
def test_calendar_agent_on_existing_tab(page, profile, monkeypatch, scenario, expected):
    from pathlib import Path
    from registro_civil_watch import agent, session
    from registro_civil_watch.booking import booking_journal
    from registro_civil_watch.config import load_config

    profile.profile_path.mkdir(mode=0o700)
    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session = profile
    config.booking.mode = "notify_only" if scenario == "notify" else "auto_reserve"
    monkeypatch.setenv("MEC_APPLICATION_ID", APPLICATION)
    monkeypatch.setattr(session, "MEC_INBOX", "https://mec.invalid/etapas/inbox")
    url = f"https://mec.invalid/etapas/ejecutar/{APPLICATION}"
    action = url.replace("ejecutar/", "ejecutar_form/") + "/1"
    heading = f"<h1>{session.PROCEDURE}</h1>"
    body = heading + f"""
    <input type=radio name=recurso_1 value=213 checked><input id=filto_cualquiera type=radio checked>
    <div id=datepickerinline><table><tr>
    <td data-year=2030 data-month=0 data-handler=selectDay><a href="#" onclick="hours.hidden=false;return false">15</a></td>
    </tr></table></div>
    <div id=hours hidden><div id=horas_cupos_disponibles_maniana>
    <button type=button>11:30</button>
    <button type=button onclick="summary.innerText='15/01/2030 {'10:30' if scenario=='different_time' else '10:15'}'">
    {'unknown' if scenario=='unknown' else '10:15'}</button></div></div>
    <p id=confirmar_fecha_hora_seleccionada>Seleccionar hora</p>
    <script>const summary=document.querySelector('p')</script>
    <form method=post action="{'/pagar' if scenario=='payment' else action}">
    <button id=btn_siguiente_ciudadano>Siguiente</button></form>
    <span>private-fixture</span>"""
    receipt = heading + """<div><p class="dialogo validacion-success">Reserva exitosa y PENDIENTE DE PAGO 15/01/2030 | 10:15 hs.</p>
    <p>Serie y número: ABC-1</p></div>"""
    posts = []

    def route_request(route):
        if route.request.method == "POST":
            posts.append(route.request.url)
            return route.fulfill(content_type="text/html", body=f"<script>location.replace('{url}/1')</script>")
        return route.fulfill(content_type="text/html; charset=utf-8", body=receipt if posts else body)

    def choose(_, state):
        assert "private-fixture" not in str(state)
        turn = len(state["history"])
        if turn == 0:
            return "page.get_by_text('15', exact=True).click()"
        if turn == 1:
            if scenario == "unknown":
                return "STOP"
            label = "11:30" if scenario == "later" else "10:15"
            return f"page.get_by_role('button', name='{label}', exact=True).click()"
        return "BOOK 2030-01-15 " + ("11:30" if scenario == "later" else "10:15")

    monkeypatch.setattr(agent.ai, "decide", choose)
    page.route("**/*", route_request)
    page.goto(url)
    calendar = session.SessionReading(session.SessionStatus.CALENDAR_DATES, url, ("2030-02-15", "2030-01-15"))
    with booking_journal(profile) as db:
        assert agent.reserve(page, config, db, APPLICATION, calendar) == expected
        if scenario == "ok":
            assert db.execute("SELECT status, slot FROM booking_attempt").fetchone() == ("confirmed", FIRST.isoformat())
            assert session.inspect_page(config, db, APPLICATION, lambda: pytest.fail("repeat"), True).status == expected
        else:
            assert db.execute("SELECT status FROM booking_attempt").fetchone() is None
    assert posts == ([action] if scenario == "ok" else [])
    if scenario != "notify":
        assert "private-fixture" not in (profile.profile_path / "agent.jsonl").read_text()


def test_final_booking_can_recover_receipt_without_post(page, profile, monkeypatch):
    from pathlib import Path
    from registro_civil_watch import session
    from registro_civil_watch.booking import booking_journal
    from registro_civil_watch.config import load_config

    config = load_config(Path(__file__).resolve().parents[1] / "config.example.yaml")
    config.session = profile
    profile.profile_path.mkdir(mode=0o700)
    monkeypatch.setenv("MEC_APPLICATION_ID", APPLICATION)
    url = "https://mec.invalid/etapas/ejecutar/" + APPLICATION
    monkeypatch.setattr(session, "read_inbox", lambda *_: session.SessionReading(session.SessionStatus.AGENDA_READY, url))
    receipt = f"""<h1>{session.PROCEDURE}</h1><div>
    <p class="dialogo validacion-success">Reserva exitosa y PENDIENTE DE PAGO 15/01/2030 | 10:15 hs.</p>
    <p>Serie y número: ABC-1</p></div>"""
    page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=receipt))
    page.goto(url + "/1")
    monkeypatch.setattr(page, "goto", lambda *args, **kwargs: type("Response", (), {"status": 200})())
    with booking_journal(profile) as db:
        session.record(db, APPLICATION, "intent", FIRST)
        reading = session.check_booking(page, config, db, APPLICATION)
        assert reading.status == "PENDING_PAYMENT"
        assert db.execute("SELECT status FROM booking_attempt").fetchall() == [("confirmed",)]


def test_playwright_expressions_on_unfamiliar_markup(page):
    from registro_civil_watch import playwright_tool as tool
    page.set_content("""<main><nav>private-fixture</nav><input type=hidden value=private-fixture>
        <article><button onclick="this.innerText='11:40'">Morning</button></article></main>""")
    with tool.workspace(page) as mirror:
        mirror.set_content(page.evaluate(tool.SNAPSHOT))
        assert "private-fixture" not in mirror.content()
        assert tool.execute(page, mirror, "page.locator('article').first.inner_text()")["result"] == '"Morning"'
        assert tool.execute(page, mirror, "page.evaluate('() => document.querySelectorAll(\\'button\\').length')")["result"] == '1'
        assert tool.execute(page, mirror, "page.screenshot()")["image"].startswith("data:image/jpeg;base64,")
        tool.execute(page, mirror, "page.locator('article').get_by_text('Morning').click()")
        assert page.locator('button').inner_text() == "11:40"
        for bad in ("page.context.cookies()", "page.__class__", "page.screenshot(path='x')",
                    "page.set_input_files('input', '.env')", "page.route('**/*', None)",
                    "page.locator('body').click(timeout=__import__('os'))", "page.goto('https://example.org')"):
            with pytest.raises(tool.InvalidExpression):
                tool.execute(page, mirror, bad)
