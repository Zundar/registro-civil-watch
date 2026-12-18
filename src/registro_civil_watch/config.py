"""Load the public v4 configuration without logging supplied values."""

import os
from pathlib import Path
import stat
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    BeforeValidator,
    Field,
    PositiveInt,
    PrivateAttr,
    StringConstraints,
    ValidationError,
    model_validator,
)
import yaml


class ConfigError(ValueError):
    """A configuration error that can be displayed without revealing inputs."""


class ConfigLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if getattr(self.peek_event(), "tag", None) is not None:
            raise yaml.YAMLError("Explicit YAML tags are unsupported.")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in keys:
                raise yaml.YAMLError("Configuration keys must be unique strings.")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def require_disabled(value: bool) -> bool:
    if value:
        raise ValueError("This option must be disabled.")
    return value


def public_https_url(value: AnyHttpUrl) -> AnyHttpUrl:
    if value.scheme != "https" or value.username is not None or value.password is not None:
        raise ValueError("Use an HTTPS URL without embedded credentials.")
    return value


def parse_file_path(value: object) -> Path:
    if isinstance(value, str) and value.strip():
        value = Path(value)
    if not isinstance(value, Path) or value.name in {"", ".."} or "\0" in str(value):
        raise ValueError("Use a non-empty file path")
    return value


Disabled = Annotated[bool, AfterValidator(require_disabled)]
HttpsUrl = Annotated[AnyHttpUrl, AfterValidator(public_https_url)]
ConfigPath = Annotated[Path, BeforeValidator(parse_file_path)]
NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Section(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Schedule(Section):
    poll_seconds: PositiveInt = 60
    session_check_seconds: PositiveInt = 600


class Calendar(Section):
    url: HttpsUrl
    expected_title: NonEmptyString
    office_id: NonEmptyString
    office_label: NonEmptyString
    booking_url: HttpsUrl


class Booking(Section):
    mode: Literal["notify_only", "auto_reserve"] = "notify_only"
    auto_payment: Disabled = False


class Session(Section):
    enabled: bool = False
    auto_login: bool = False
    openai_model: NonEmptyString | None = "gpt-4.1-mini"
    document_country: Annotated[str, Field(pattern="^[a-z]{2}$")] | None = None
    document_type: NonEmptyString = "Pasaporte"
    profile_path: ConfigPath = Path("data/chrome")

    @model_validator(mode="after")
    def validate_login(self):
        if self.auto_login and self.document_country in (None, "uy"):
            raise ValueError("Set a foreign document_country for automatic login")
        if self.auto_login and not self.enabled:
            raise ValueError("Automatic login requires an enabled session")
        return self


class Http(Section):
    timeout_seconds: PositiveInt = 15
    max_bytes: PositiveInt = 2_097_152
    max_backoff_minutes: PositiveInt = 60
    tls_intermediates: ConfigPath | None = None
    warn_expiry_days: PositiveInt = 30


class State(Section):
    database: ConfigPath = Path("data/state.sqlite3")
    coordination_directory: ConfigPath = Path("data/coordination")
    history_days: PositiveInt = 30


class Notifications(Section):
    notify_on_first_open: bool = True
    notify_on_new_slots: bool = True
    notify_on_reopen: bool = True
    notify_on_close: bool = False
    error_after_consecutive_failures: PositiveInt = 3
    notify_on_recovery: bool = True
    heartbeat_enabled: Disabled = False
    channels: Annotated[list[Literal["console", "telegram"]], Field(min_length=1, max_length=2)] = Field(
        default_factory=lambda: ["console"]
    )


class Recovery(Section):
    agent_enabled: Disabled = False


class Config(Section):
    _env: dict[str, str] = PrivateAttr(default_factory=dict)

    def env(self, key: str) -> str:
        return os.environ.get(key, self._env.get(key, ""))


    version: Annotated[int, Field(ge=4, le=4)]
    timezone: Literal["America/Montevideo"] = "America/Montevideo"
    schedule: Schedule = Field(default_factory=Schedule)
    calendar: Calendar
    booking: Booking = Field(default_factory=Booking)
    session: Session = Field(default_factory=Session)
    http: Http = Field(default_factory=Http)
    state: State = Field(default_factory=State)
    notifications: Notifications = Field(default_factory=Notifications)
    recovery: Recovery = Field(default_factory=Recovery)


def read_env(path: Path) -> dict[str, str]:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                raise ConfigError("Expected a small regular .env file.")
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise ConfigError("Use a private .env owned by the watcher user (0600).")
            lines = stream.read(65537).decode("utf-8").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ConfigError("Cannot read .env.") from None

    return parse_env(lines)


def parse_env(lines: list[str]) -> dict[str, str]:
    values = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or not name.isidentifier() or name in values:
            raise ConfigError("Expected unique KEY=value lines in .env.")
        values[name] = value
    return values


def read_yaml(path: Path) -> object:
    try:
        with path.open("rb") as stream:
            data = stream.read(65_537)
    except OSError:
        raise ConfigError("Cannot read configuration file.") from None
    if len(data) > 65_536:
        raise ConfigError("Invalid YAML configuration: file exceeds 64 KiB.")
    try:
        return yaml.load(data, Loader=ConfigLoader)
    except (yaml.YAMLError, RecursionError, ValueError):
        raise ConfigError("Invalid YAML configuration.") from None


def validation_message(error: ValidationError) -> str:
    first = error.errors()[0]
    if first["type"] == "extra_forbidden":
        return "Invalid configuration: unknown field."
    location = ".".join(str(part) for part in first["loc"]) or "document"
    return f"Invalid configuration at {location}: {first['msg']}."


def load_config(path: Path) -> Config:
    data = read_yaml(path)
    try:
        config = Config.model_validate(data)
    except ValidationError as error:
        raise ConfigError(validation_message(error)) from None

    directory = path.absolute().parent
    config._env = read_env(directory / ".env")
    config.state.database = directory / config.state.database
    config.state.coordination_directory = directory / config.state.coordination_directory
    config.session.profile_path = directory / config.session.profile_path
    if config.http.tls_intermediates is not None:
        config.http.tls_intermediates = directory / config.http.tls_intermediates
    return config
