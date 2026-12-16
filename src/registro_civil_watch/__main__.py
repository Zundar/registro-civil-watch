import argparse
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
from time import sleep
from zoneinfo import ZoneInfo

from .browser import browser_command
from .calendar import UNKNOWN
from .config import Config, ConfigError, load_config
from .monitor import CalendarClient, QueueGate, SnapshotStore, monitor, queue_key
from .session import SessionStatus, complete_recovery, inspect_session, open_session


def calendar_reader(config: Config):
    zone = ZoneInfo(config.timezone)
    client = CalendarClient(config)
    gate = QueueGate(config.state.coordination_directory, queue_key(config), config.schedule.poll_seconds, config.calendar)
    return lambda accept_since=None: gate.check(client.check, datetime.now(zone), accept_since=accept_since)


def report_calendar(reading, slots) -> None:
    suffix = f" ({reading.reason})" if reading.reason else ""
    print(reading.status + suffix, flush=True)
    for slot in slots:
        print(f"  {slot.isoformat(timespec='minutes')}", flush=True)


def run_calendar(config: Config, once: bool) -> int:
    read = calendar_reader(config)
    office = f"{config.calendar.url} | {config.calendar.office_id} | {config.calendar.expected_title}"
    last_status = None
    with SnapshotStore(config.state.database, office) as store:
        def check():
            nonlocal last_status
            reading = read()
            changes = store.record(reading)
            if once or reading.status != last_status or changes.added or changes.removed:
                report_calendar(reading, reading.slots if once else changes.added)
            last_status = reading.status
            return reading

        if once:
            return int(check().status == UNKNOWN)
        monitor(check, sleep, config.schedule.poll_seconds, config.http.max_backoff_minutes * 60)
    return 0


def recheck_calendar(config: Config, recovered_at: float) -> None:
    reading = calendar_reader(config)(recovered_at)
    report_calendar(reading, reading.slots)
    if reading.status != UNKNOWN:
        complete_recovery(config, recovered_at)


def run_session(config: Config, once: bool, *, open_agenda: bool = False) -> int:
    if config.session.connection != "external_cdp":
        raise ConfigError("Use dedicated external Chrome for MEC session checks and manual handoff.")
    previous = None
    while True:
        result = open_session(config) if open_agenda else inspect_session(config)
        if open_agenda:
            print(result.status, flush=True)
            return int(result.status != SessionStatus.AGENDA_READY)
        if once or (result.announce and (result.status != previous or result.status == SessionStatus.LOGIN_REQUIRED)):
            print(result.status, flush=True)
        if result.recovered_at is not None:
            recheck_calendar(config, result.recovered_at)
        if once:
            return int(result.status != SessionStatus.AGENDA_READY)
        previous = result.status
        sleep(config.schedule.session_check_seconds)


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
        ("session-check", "read the existing MEC stage once"),
        ("session-open", "verify and open the existing MEC Agenda stage once"),
        ("session-watch", "check the MEC inbox periodically while idle"),
    ):
        commands.add_parser(command, help=help_text).add_argument("config", type=Path, metavar="YAML")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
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
