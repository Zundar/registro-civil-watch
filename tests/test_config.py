from pathlib import Path

import pytest
import yaml

from registro_civil_watch.__main__ import main
from registro_civil_watch.config import Config, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.yaml"


def test_public_example_starts_without_integrations(monkeypatch, capsys):
    for name in ("MEC_APPLICATION_ID", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    assert main(["check-config", str(EXAMPLE)]) == 0
    assert capsys.readouterr().out == "Configuration OK (notify_only, console).\n"


def test_cli_requires_a_command(capsys):
    with pytest.raises(SystemExit) as error:
        main([])

    assert error.value.code == 2
    assert "usage:" in capsys.readouterr().err


def test_relative_tls_path_uses_the_configuration_directory(tmp_path):
    config_file = tmp_path / "config.yaml"
    data = yaml.safe_load(EXAMPLE.read_text())
    data["http"]["tls_intermediates"] = "mec-chain.pem"
    config_file.write_text(yaml.safe_dump(data))

    assert load_config(config_file).http.tls_intermediates == tmp_path / "mec-chain.pem"


def test_yaml_at_size_limit_is_accepted(tmp_path):
    config_file = tmp_path / "config.yaml"
    example = EXAMPLE.read_bytes()
    config_file.write_bytes(example + b"#" + b" " * (65_535 - len(example)))

    assert load_config(config_file).booking.mode == "notify_only"


def test_paths_are_relative_to_config(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = load_config(EXAMPLE)
    assert config.state.database == EXAMPLE.parent / "data/state.sqlite3"
    assert config.http.tls_intermediates is None


@pytest.mark.parametrize(
    ("section", "key", "value", "message"),
    [
        ("schedule", "poll_seconds", 0, "schedule.poll_seconds"),
        ("schedule", "poll_seconds", "60", "schedule.poll_seconds"),
        ("http", "max_bytes", True, "http.max_bytes"),
        ("http", "tls_intermediates", "", "http.tls_intermediates"),
        ("state", "database", ".", "state.database"),
        ("state", "database", 123, "state.database"),
        ("state", "database", "\0", "state.database"),
        ("calendar", "office_id", "   ", "calendar.office_id"),
        ("calendar", "url", "http://example.invalid", "calendar.url"),
        ("calendar", "url", "https://user:sample-secret@example.invalid", "calendar.url"),
        ("calendar", "url", "https://:sample-secret@example.invalid", "calendar.url"),
        ("calendar", "url", "https://sample-secret@example.invalid", "calendar.url"),
        ("booking", "mode", "auto_book", "booking.mode"),
        ("booking", "auto_payment", True, "booking.auto_payment"),
        ("booking", "auto_payment", 0, "booking.auto_payment"),
        ("booking", "application_id", "sample-secret", "unknown field"),
        ("notifications", "channels", ["unsupported"], "notifications.channels"),
    ],
)
def test_invalid_config_reports_field_without_value(tmp_path, capsys, section, key, value, message):
    data = yaml.safe_load(EXAMPLE.read_text())
    data[section][key] = value
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(data))

    assert main(["check-config", str(config)]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert message in output.err
    assert "sample-secret" not in output.err


@pytest.mark.parametrize(
    "content",
    [
        b"version: [sample-secret",
        b"version: 4\nversion: 4\n",
        b"version: !!int ''",
        b"version: !!bool sample-secret",
        b"version: !!timestamp sample-secret",
        b"!!python/object/apply:os.system ['sample-secret']",
        b"\x00",
        b"x" * 65_537,
    ],
)
def test_invalid_yaml_is_redacted(tmp_path, capsys, content):
    config = tmp_path / "config.yaml"
    config.write_bytes(content)

    assert main(["check-config", str(config)]) == 2
    output = capsys.readouterr()
    assert "Invalid YAML configuration" in output.err
    assert "sample-secret" not in output.err


def test_missing_config_reports_read_error(tmp_path, capsys):
    missing = tmp_path / "sample-secret.yaml"
    assert main(["check-config", str(missing)]) == 2
    assert capsys.readouterr().err == "Cannot read configuration file.\n"

def test_version_must_be_an_integer(tmp_path, capsys):
    config_file = tmp_path / "config.yaml"
    config_file.write_text(EXAMPLE.read_text().replace("version: 4", "version: 4.0"))

    assert main(["check-config", str(config_file)]) == 2
    assert "version" in capsys.readouterr().err

def test_loaded_config_round_trips_without_losing_resolved_paths(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(EXAMPLE.read_bytes())
    env = tmp_path / ".env"
    env.write_text("MEC_PASSWORD=private-fixture\n")
    env.chmod(0o600)
    config = load_config(path)

    public = config.model_dump()
    assert "private-fixture" not in str(public)
    assert Config.model_validate(public).model_dump() == public
    assert public["state"]["database"] == tmp_path / "data/state.sqlite3"
