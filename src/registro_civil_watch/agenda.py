"""Extract the question labels of the MEC Agenda stage page into a text file."""

from pathlib import Path

from bs4 import BeautifulSoup

QUESTION = 'label[id^="lblpreg_"][for]'


def labels_path(profile: Path) -> Path:
    """Text file next to the dedicated browser profile directory."""
    return profile.with_name(profile.name + ".agenda.txt")


def question_labels(html: str) -> dict[str, str]:
    """Input id -> label text, in document order."""
    return {
        label["for"]: " ".join(label.get_text(" ", strip=True).split())
        for label in BeautifulSoup(html, "html.parser").select(QUESTION)
    }


def write_labels(html: str, path: Path) -> int:
    """Write one `id<TAB>text` line per question; no file when there is nothing to write."""
    labels = question_labels(html)
    if labels:
        path.write_text(
            "".join(f"{qid}\t{text}\n" for qid, text in labels.items()), encoding="utf-8",
        )
    return len(labels)
