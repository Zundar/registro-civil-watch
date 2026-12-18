"""Read the visible Agenda questions and keep a local snapshot."""

from pathlib import Path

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
