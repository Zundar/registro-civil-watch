from registro_civil_watch.agenda import labels_path, question_labels, write_labels

LABEL = '<label id="lblpreg_119093" for="119093" data-fieldset="">¿Cuántas patas tiene un perro?</label>'


def test_question_labels_reads_only_question_labels():
    html = f'<form><fieldset>{LABEL}<label for="x">Other field</label></fieldset></form>'
    assert question_labels(html) == {"119093": "¿Cuántas patas tiene un perro?"}


def test_labels_are_written_next_to_the_profile(tmp_path):
    path = labels_path(tmp_path / "chrome")
    assert path == tmp_path / "chrome.agenda.txt"
    assert write_labels(f"<form>{LABEL}</form>", path) == 1
    assert path.read_text(encoding="utf-8") == "119093\t¿Cuántas patas tiene un perro?\n"


def test_nothing_is_written_without_question_labels(tmp_path):
    path = labels_path(tmp_path / "chrome")
    assert write_labels("<form></form>", path) == 0
    assert not path.exists()
