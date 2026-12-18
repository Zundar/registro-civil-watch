"""Read the visible Agenda questions and keep a local snapshot."""

from datetime import datetime
import json
from pathlib import Path
from urllib.parse import urljoin

QUESTION = 'label[id^="lblpreg_"][for]'


def question_labels(page) -> dict[str, str]:
    pairs = page.wait_for_function(
        r"""selector => {
            const labels = [...document.querySelectorAll(selector)].filter(l => l.checkVisibility({visibilityProperty: true}));
            const pairs = labels.map(l => [l.htmlFor, l.innerText.trim().replace(/\s+/g, ' ')]);
            return pairs.length && pairs.every(([, text]) => text) ? pairs : null;
        }""",
        arg=QUESTION, timeout=15_000,
    ).json_value()
    labels = dict(pairs)
    if len(labels) != len(pairs) or any(not key.isascii() or not key.isdecimal() for key in labels):
        return {}
    return labels


def labels_path(profile: Path) -> Path:
    return profile.with_name(profile.name + ".agenda.txt")


def write_labels(labels: dict[str, str], path: Path, answers: dict[str, str]) -> None:
    path.write_text("".join(
        f"{qid}\t{text}" + (f"\t{answers[qid]}" if qid in answers else "") + "\n"
        for qid, text in labels.items()
    ), encoding="utf-8")


def personal_dates(page, stage_url: str, office_id: str) -> tuple[str, ...] | None:
    """Read the calendar loaded by the office selection. None means unverified."""
    if not office_id.isascii() or not office_id.isdecimal() or page.url != stage_url:
        return None
    office = page.locator(f'input[type=radio][name^="recurso_"][value="{office_id}"]:visible')
    if office.count() != 1 or office.is_checked():
        return None
    endpoint = urljoin(stage_url, "/etapas/agenda_sae_api_disponibilidades")
    with page.expect_response(endpoint, timeout=20_000) as event:
        office.check(timeout=5_000)
    response = event.value
    if response.status != 200:
        return None
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("disponibilidades"), list):
        return None
    page.locator("#datepickerinline .ui-datepicker-calendar").wait_for(timeout=10_000)
    if page.url != stage_url or not office.is_checked() or not page.locator("#filto_cualquiera").is_checked():
        return None
    raw = page.locator("#fechas_disponibles").input_value(timeout=3_000).strip()
    days = json.loads(raw or "[]")
    if not isinstance(days, list) or bool(days) != bool(payload["disponibilidades"]):
        return None
    if not all(isinstance(day, str) for day in days):
        return None
    return tuple(sorted({datetime.strptime(day, "%d/%m/%Y").date().isoformat() for day in days}))
