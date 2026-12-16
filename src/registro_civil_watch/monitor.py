"""Bounded requests and persisted observations for the public calendar."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import sqlite3
import ssl
from time import time
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from .calendar import UNKNOWN, Reading, parse_calendar
from .config import Calendar, Config, ConfigError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_seconds(value: str, now: datetime) -> int:
    seconds = value.strip()
    if seconds.isascii() and seconds.isdigit():
        digits = seconds.lstrip("0") or "0"
        if len(digits) > 10:
            return 2_147_483_647
        return min(int(digits), 2_147_483_647)
    try:
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(0, ceil((deadline - now).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return 0


def add_intermediates(context: ssl.SSLContext, path: Path) -> None:
    try:
        certificate_text = path.read_text(encoding="ascii")
        extra = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        extra.load_verify_locations(cadata=certificate_text)
        certificates = extra.get_ca_certs()
        if not certificates or any(cert["issuer"] == cert["subject"] for cert in certificates):
            raise ValueError("The file must contain intermediate certificates only")
        context.load_verify_locations(cadata=certificate_text)
    except (OSError, ValueError):
        raise ConfigError("Cannot load TLS intermediate certificates.") from None


def tls_context(path: Path | None) -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
    if path is not None:
        add_intermediates(context, path)
    return context


class CalendarClient:
    def __init__(self, config: Config, get=None):
        self.config = config
        self.context = tls_context(config.http.tls_intermediates)
        self.get = get or build_opener(HTTPSHandler(context=self.context), NoRedirect()).open

    def check(self, now: datetime) -> Reading:
        request = Request(str(self.config.calendar.url), headers={
            "Accept": "text/html, application/xhtml+xml",
            "User-Agent": "RegistroCivilWatch",
        }, method="GET")
        try:
            with self.get(request, timeout=self.config.http.timeout_seconds) as response:
                html = self.read_html(response)
        except HTTPError as error:
            with error:
                wait = retry_seconds(error.headers.get("Retry-After", ""), now)
                return Reading(UNKNOWN, retry_after=wait, reason=f"HTTP {error.code}")
        except URLError as error:
            reason = "TLS verification failed" if isinstance(error.reason, ssl.SSLError) else "network error"
            return Reading(UNKNOWN, reason=reason)
        except (HTTPException, OSError):
            return Reading(UNKNOWN, reason="network error")
        except (LookupError, ValueError):
            return Reading(UNKNOWN, reason="invalid calendar response")
        return parse_calendar(html, self.config.calendar, now)

    def read_html(self, response) -> str:
        if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
            raise ValueError("Unexpected content type")
        limit = self.config.http.max_bytes
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Calendar response too large")
        length = response.headers.get("Content-Length")
        if length is not None and len(data) != int(length):
            raise ValueError("Incomplete calendar response")
        return data.decode(response.headers.get_content_charset() or "utf-8")


@dataclass(frozen=True)
class Changes:
    added: tuple[datetime, ...] = ()
    removed: tuple[datetime, ...] = ()


def queue_key(config: Config) -> str:
    url = urlsplit(str(config.calendar.url))
    params = parse_qs(url.query)
    identity = (url.netloc, url.path, params.get("e"), params.get("a"), config.calendar.office_id)
    return sha256(repr(identity).encode("utf-8")).hexdigest()


class QueueGate:
    def __init__(self, directory: Path, queue: str, interval: int, calendar: Calendar):
        directory.mkdir(parents=True, exist_ok=True)
        self.database = directory / f"{queue}.sqlite3"
        self.interval = interval
        identity = (str(calendar.url), calendar.expected_title, calendar.office_id, calendar.office_label)
        self.calendar = sha256(repr(identity).encode("utf-8")).hexdigest()

    def check(self, fetch, now: datetime, *, accept_since: float | None = None) -> Reading:
        with closing(sqlite3.connect(self.database, timeout=0)) as db, db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return Reading(UNKNOWN, reason="queue request already in progress")
                raise
            db.execute("CREATE TABLE IF NOT EXISTS next_poll (deadline REAL NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS verified_reading ("
                "calendar TEXT PRIMARY KEY, started_at REAL NOT NULL, status TEXT NOT NULL)"
            )
            pending = db.execute("SELECT deadline FROM next_poll").fetchone()
            current = time()
            if accept_since is not None:
                recent = db.execute(
                    "SELECT status FROM verified_reading WHERE calendar = ? AND started_at >= ?",
                    (self.calendar, accept_since),
                ).fetchone()
                if recent:
                    return Reading(recent[0], reason="queue already checked")
            if pending and pending[0] > current:
                return Reading(UNKNOWN, retry_after=ceil(pending[0] - current), reason="queue cooldown")
            reading = fetch(now)
            deadline = time() + max(self.interval, reading.retry_after)
            db.execute("DELETE FROM next_poll")
            db.execute("INSERT INTO next_poll VALUES (?)", (deadline,))
            if reading.status != UNKNOWN:
                db.execute(
                    "INSERT INTO verified_reading VALUES (?, ?, ?) "
                    "ON CONFLICT (calendar) DO UPDATE SET started_at = excluded.started_at, status = excluded.status",
                    (self.calendar, current, reading.status),
                )
            return reading


class SnapshotStore:
    def __init__(self, path: Path, calendar: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.calendar = calendar
        self.db.execute("CREATE TABLE IF NOT EXISTS calendar_snapshot (calendar TEXT PRIMARY KEY, slots TEXT NOT NULL)")

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.db.close()

    def record(self, reading: Reading) -> Changes:
        if reading.status == UNKNOWN:
            return Changes()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT slots FROM calendar_snapshot WHERE calendar = ?", (self.calendar,),
            ).fetchone()
            previous = {datetime.fromisoformat(value) for value in json.loads(row[0])} if row else set()
            current = set(reading.slots)
            self.db.execute(
                "INSERT INTO calendar_snapshot (calendar, slots) VALUES (?, ?) "
                "ON CONFLICT (calendar) DO UPDATE SET slots = excluded.slots",
                (self.calendar, json.dumps([value.isoformat() for value in reading.slots])),
            )
        return Changes(tuple(sorted(current - previous)), tuple(sorted(previous - current)))


def monitor(check, sleep, poll_seconds: int, max_backoff_seconds: int) -> None:
    delay = poll_seconds
    while True:
        reading = check()
        if reading.status == UNKNOWN:
            delay = min(delay * 2, max(poll_seconds, max_backoff_seconds))
        else:
            delay = poll_seconds
        sleep(max(delay, reading.retry_after))
