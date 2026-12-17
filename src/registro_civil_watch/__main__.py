import argparse
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
from time import sleep
from zoneinfo import ZoneInfo

from . import login, telegram
from .browser import browser_command
from .calendar import UNKNOWN
from .config import Config, ConfigError, load_config
from .monitor import CalendarClient, QueueGate, SnapshotStore, monitor, queue_key
from .session import SessionStatus, inspect_session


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
    with SnapshotStore(config.state.database, office, config.state.history_days) as store:
        def check():
            nonlocal last_status
            reading = read()
            changes = store.record(reading, alerts)
            if once or ("console" in config.notifications.channels and (
                reading.status != last_status or changes.added or changes.removed
            )):
                report_calendar(reading, reading.slots if once else changes.added)
            if alerts and not once and reading.status != UNKNOWN:
                while rows := store.pending_slots():
                    times = "\n".join(datetime.fromisoformat(slot).strftime("%d.%m.%Y %H:%M") for _, slot in rows)
                    if not telegram.send(f"Registro Civil — новые окна (Монтевидео)\n{times}\n{config.calendar.booking_url}"):
                        break
                    store.mark_sent(rows)
            last_status = reading.status
            return reading

        if once:
            return int(check().status == UNKNOWN)
        monitor(check, sleep, config.schedule.poll_seconds, config.http.max_backoff_minutes * 60)
    return 0


def run_session(config: Config, once: bool, *, open_agenda: bool = False) -> int:
    if config.session.connection != "external_cdp":
        raise ConfigError("Use dedicated external Chrome for MEC session checks and manual handoff.")
    previous = None
    login_notified = False
    active = config.model_copy(deep=True)
    while True:
        status = inspect_session(active, open_page=open_agenda).status
        if status == SessionStatus.LOGIN_REQUIRED:
            active.session.auto_login = False
        elif status == SessionStatus.AGENDA_READY:
            active.session.auto_login = config.session.auto_login
        if status == SessionStatus.PENDING_PAYMENT:
            print(status, flush=True)
            return 0
        if once or open_agenda:
            print(status, flush=True)
            return int(status != SessionStatus.AGENDA_READY)
        if status != previous and "console" in config.notifications.channels:
            print(status, flush=True)
        if "telegram" in config.notifications.channels:
            if status == SessionStatus.LOGIN_REQUIRED and not login_notified:
                login_notified = telegram.send("Registro Civil — требуется вход в MEC.")
            elif status == SessionStatus.AGENDA_READY and login_notified:
                login_notified = False
                if config.notifications.notify_on_recovery:
                    telegram.send("Registro Civil — доступ к Agenda восстановлен.")
        previous = status
        sleep(3600 if status == SessionStatus.LOGIN_REQUIRED else config.schedule.session_check_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Uruguay Registro Civil appointment watcher")
    commands = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("check-config", "validate a v4 monitor configuration"),
        ("check-once", "read the public calendar once"),
        ("run", "watch the public calendar continuously"),
        ("browser-check", "check JavaScript in the dedicated browser"),
        ("browser-handoff", "reserve the dedicated browser tab for manual use"),
        ("browser-resume", "release manual control of the dedicated browser"),
        ("login-save", "save private Usuario Gub.uy credentials for this OS user"),
        ("session-check", "read the existing MEC stage once"),
        ("session-open", "verify and open the existing MEC Agenda stage once"),
        ("session-watch", "check the MEC inbox periodically while idle"),
    ):
        commands.add_parser(command, help=help_text).add_argument("config", type=Path, metavar="YAML")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.command == "login-save":
            login.save_credentials()
            print("Private login saved.")
            return 0
        if args.command in {"run", "session-watch", "check-config"} and "telegram" in config.notifications.channels:
            telegram.validate_settings()
        if args.command.startswith("browser-"):
            return browser_command(args.command, config.session)
        if args.command.startswith("session-"):
            return run_session(config, once=args.command == "session-check",
                               open_agenda=args.command == "session-open")
        if args.command != "check-config":
            return run_calendar(config, once=args.command == "check-once")
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("Cannot access the calendar state database.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    print(f"Configuration OK ({config.booking.mode}, {', '.join(config.notifications.channels)}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
