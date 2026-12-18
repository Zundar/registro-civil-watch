from unittest.mock import Mock

import pytest

from registro_civil_watch.agenda import labels_path, question_labels, write_labels


@pytest.mark.parametrize("pairs", [[["1", "a"], ["1", "b"]], [["bad", "a"]]])
def test_reject_ambiguous_or_invalid_fields(pairs):
    page = Mock()
    page.wait_for_function.return_value.json_value.return_value = pairs
    assert question_labels(page) == {}


def test_snapshot_next_to_profile(tmp_path):
    path = labels_path(tmp_path / "chrome")
    assert path == tmp_path / "chrome.agenda.txt"
    write_labels({"1": "a", "2": "b"}, path, {"1": "0"})
    assert path.read_text(encoding="utf-8") == "1\ta\t0\n2\tb\n"
