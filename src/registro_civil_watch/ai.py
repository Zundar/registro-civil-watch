"""Optional direct OpenAI requests. Never log prompts, headers or responses."""

from datetime import datetime, timezone
from http.client import HTTPException
import json
import re
from time import sleep
from urllib.error import HTTPError
from urllib.request import Request, build_opener

from .config import Config
from .monitor import NoRedirect, retry_seconds


class AIUnavailable(RuntimeError):
    """The API could not return a usable response."""


class InvalidAnswer(ValueError):
    """The model did not give a single number."""


def numeric_answer(payload: dict) -> str:
    if payload["status"] != "completed":
        raise InvalidAnswer
    messages = [item for item in payload["output"] if item["type"] != "reasoning"]
    if len(messages) == 1 and messages[0]["type"] == "message":
        parts = messages[0]["content"]
        if len(parts) == 1 and parts[0]["type"] == "output_text":
            text = parts[0]["text"]
            if isinstance(text, str) and re.fullmatch(r"-?[0-9]+(?:[.,][0-9]+)?", text.strip()):
                return text.strip().replace(",", ".")
    raise InvalidAnswer


def ask(question: str, config: Config) -> str:
    key = config.env("OPENAI_API_KEY").strip()
    model = config.session.openai_model
    if not model or not key or not key.isascii() or not key.isprintable():
        raise AIUnavailable
    request = Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps({
            "model": model, "store": False, "max_output_tokens": 128,
            "instructions": "Responde solo con el número, sin texto.",
            "input": question,
        }).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    client = build_opener(NoRedirect())
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            with client.open(request, timeout=20) as response:
                return numeric_answer(json.loads(response.read(65536)))
        except HTTPError as error:
            with error:
                if error.code not in {408, 429, 500, 502, 503, 504}:
                    break
                if error.code == 429 and b'insufficient_quota' in error.read(4096):
                    break
                delay = max(delay, retry_seconds(error.headers.get("Retry-After", ""), datetime.now(timezone.utc)))
                if delay > 20:
                    break
        except InvalidAnswer:
            if attempt == 2:
                raise
        except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, RecursionError):
            pass
        if attempt < 2:
            sleep(delay)
    raise AIUnavailable
