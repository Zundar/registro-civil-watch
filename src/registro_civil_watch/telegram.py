"""Send plain text without logging the bot URL or Telegram responses."""

from http.client import HTTPException
import json
import re
import sys
from urllib.request import Request, build_opener

from .config import Config, ConfigError
from .monitor import NoRedirect


def validate_settings(config: Config) -> None:
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", config.env("TELEGRAM_BOT_TOKEN")):
        raise ConfigError("Set TELEGRAM_BOT_TOKEN for Telegram notifications.")
    if not config.env("TELEGRAM_CHAT_ID").strip():
        raise ConfigError("Set TELEGRAM_CHAT_ID for Telegram notifications.")
    thread = config.env("TELEGRAM_MESSAGE_THREAD_ID")
    if thread and not re.fullmatch(r"[1-9][0-9]{0,18}", thread):
        raise ConfigError("Invalid TELEGRAM_MESSAGE_THREAD_ID.")


def send(config: Config, text: str) -> bool:
    payload = {"chat_id": config.env("TELEGRAM_CHAT_ID"), "text": text}
    if thread := config.env("TELEGRAM_MESSAGE_THREAD_ID"):
        payload["message_thread_id"] = int(thread)
    request = Request(
        f"https://api.telegram.org/bot{config.env('TELEGRAM_BOT_TOKEN')}/sendMessage",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            result = json.loads(response.read(65536))
            if isinstance(result, dict) and result.get("ok") is True:
                return True
    except (HTTPException, OSError, ValueError, RecursionError):
        pass
    print("Telegram delivery failed.", file=sys.stderr)
    return False


def notify(config: Config, text: str) -> None:
    if "telegram" in config.notifications.channels:
        send(config, "Registro Civil — " + text)
