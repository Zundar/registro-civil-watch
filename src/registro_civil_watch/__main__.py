import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import cache
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
from time import sleep, time_ns
from zoneinfo import ZoneInfo

from . import agent, login, telegram, telemetry
from .browser import browser_check, open_browser
from .calendar import OPEN, UNKNOWN
from .config import Config, ConfigError, load_config
from .monitor import CalendarClient, QueueGate, SnapshotStore, monitor, queue_key
from .session import SessionStatus, application_id, inspect_session


def calendar_reader(config: Config):
    zone = ZoneInfo(config.timezone)
    client = CalendarClient(config)
    gate = QueueGate(config.state.coordination_directory, queue_key(config), config.schedule.poll_seconds)
    return lambda: gate.check(client.check, datetime.now(zone))


def report_calendar(reading, slots) -> None:
    suffix = f" ({reading.reason})" if reading.reason else ""
    print(reading.status + suffix, flush=True)
    for slot in slots:
        print(f"  {slot.isoformat(timespec='minutes')}", flush=True)


def run_calendar(config: Config, once: bool) -> int:
    read = calendar_reader(config)
    office = f"{config.calendar.url} | {config.calendar.office_id} | {config.calendar.expected_title}"
    last_status = None
    alerts = config.notifications if "telegram" in config.notifications.channels else None
    target = None
    if not once and config.booking.mode == "auto_reserve":
        if not config.session.enabled or not config.session.openai_model or not config.env("OPENAI_API_KEY").strip():
            raise ConfigError("auto_reserve requires session.enabled, session.openai_model and OPENAI_API_KEY.")
        if config.session.auto_login:
            login.credentials(config)
        target = application_id(config)
    pending = None
    queued = False
    failures = 0
    with ExitStack() as stack:
        store = stack.enter_context(SnapshotStore(config.state.database, office, config.state.history_days))
        worker = stack.enter_context(ThreadPoolExecutor(max_workers=1)) if target else None

        def check():
            nonlocal last_status, pending, queued, failures
            start = time_ns()
            reading = read()
            changes = store.record(reading, alerts)
            changed = bool(reading.status != last_status or changes.added or changes.removed)
            telemetry.emit(config, "calendar.poll", reading.status, start, log=changed)
            if alerts and not once:
                threshold = alerts.error_after_consecutive_failures
                if reading.status == UNKNOWN:
                    failures += 1
                    if failures == threshold:
                        telegram.notify(config, "Не удалось проверить календарь несколько раз подряд.")
                else:
                    if failures >= threshold and alerts.notify_on_recovery:
                        telegram.notify(config, "Проверка календаря восстановлена.")
                    failures = 0
            if once or ("console" in config.notifications.channels and changed):
                report_calendar(reading, reading.slots if once else changes.added)
            if worker and reading.status == OPEN and reading.slots:
                queued = queued or bool(changes.added) or pending is None
                if queued and (pending is None or pending.done()):
                    pending = worker.submit(agent.on_opening, config, target)
                    queued = False
            if alerts and not once and reading.status != UNKNOWN:
                while rows := store.pending_slots():
                    times = "\n".join(datetime.fromisoformat(slot).strftime("%d.%m.%Y %H:%M") for _, slot in rows)
                    if not telegram.send(config, f"Registro Civil — новые окна (Монтевидео)\n{times}\n{config.calendar.booking_url}"):
                        break
                    store.mark_sent(rows)
            last_status = reading.status
            return reading

        if once:
            return int(check().status == UNKNOWN)
        monitor(check, sleep, config.schedule.poll_seconds, config.http.max_backoff_minutes * 60)
    return 0


def run_session(config: Config, stage_id: str, once: bool, *, open_agenda: bool = False) -> int:
    with ExitStack() as stack:
        @cache
        def get_page():
            return stack.enter_context(open_browser())

        return poll_session(config, stage_id, get_page, once or open_agenda, open_agenda)


def poll_session(config: Config, stage_id: str, get_page, once: bool, open_agenda: bool) -> int:
    previous = None
    login_notified = False
    active = config.model_copy(deep=True)
    while True:
        reading = inspect_session(active, stage_id, get_page, open_page=open_agenda)
        status = reading.status
        if status == SessionStatus.LOGIN_REQUIRED:
            active.session.auto_login = False
        elif status == SessionStatus.AGENDA_READY:
            active.session.auto_login = config.session.auto_login
        if status == SessionStatus.PENDING_PAYMENT:
            print(status, flush=True)
            return 0
        if once:
            print(status, *reading.dates, flush=True)
            if reading.reason:
                print(reading.reason, file=sys.stderr, flush=True)
            return int(status not in {SessionStatus.AGENDA_READY, SessionStatus.CALENDAR_DATES, SessionStatus.CALENDAR_EMPTY})
        if status != previous and "console" in config.notifications.channels:
            print(status, flush=True)
        login_notified = report_login(config, status, login_notified)
        previous = status
        sleep(3600 if status == SessionStatus.LOGIN_REQUIRED else config.schedule.session_check_seconds)


def report_login(config: Config, status: SessionStatus, notified: bool) -> bool:
    if "telegram" not in config.notifications.channels:
        return False
    if status == SessionStatus.LOGIN_REQUIRED and not notified:
        return telegram.send(config, "Registro Civil — требуется вход в MEC.")
    if status == SessionStatus.AGENDA_READY and notified:
        if config.notifications.notify_on_recovery:
            telegram.send(config, "Registro Civil — доступ к Agenda восстановлен.")
        return False
    return notified


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Uruguay Registro Civil appointment watcher")
    commands = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("check-config", "validate a v4 monitor configuration"),
        ("check-once", "read the public calendar once"),
        ("run", "watch the public calendar continuously"),
        ("browser-check", "check JavaScript in the dedicated browser"),
        ("session-check", "read the existing MEC stage once"),
        ("session-open", "submit the verified question step once and read personal calendar dates"),
        ("session-watch", "check the MEC inbox periodically while idle"),
    ):
        commands.add_parser(command, help=help_text).add_argument("config", type=Path, metavar="YAML")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        return dispatch(args, config)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Cannot access the calendar state database.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def dispatch(args, config: Config) -> int:
    if config.session.auto_login and (args.command.startswith("session-") or args.command == "check-config"):
        login.credentials(config)
    if args.command in {"run", "session-watch", "check-config"} and "telegram" in config.notifications.channels:
        telegram.validate_settings(config)
    if args.command == "browser-check":
        return browser_check(config.session)
    if args.command.startswith("session-"):
        if not config.session.enabled:
            raise ConfigError("Enable session.enabled to use browser commands.")
        stage_id = application_id(config)
        return run_session(config, stage_id, once=args.command == "session-check",
                           open_agenda=args.command == "session-open")
    if args.command != "check-config":
        return run_calendar(config, once=args.command == "check-once")
    print(f"Configuration OK ({config.booking.mode}, {', '.join(config.notifications.channels)}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
