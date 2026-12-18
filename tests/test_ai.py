from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import Mock, call
from urllib.error import HTTPError

import pytest

from registro_civil_watch import ai


def response(*texts):
    content = [{"type": "output_text", "text": text} for text in texts]
    message = {"type": "message", "content": content}
    return BytesIO(json.dumps({"status": "completed", "output": [message]}).encode())


def error(status, wait="", body=b""):
    return HTTPError("https://api.openai.com", status, "", {"Retry-After": wait}, BytesIO(body))


@pytest.fixture
def api(monkeypatch):
    client = Mock()
    monkeypatch.setattr(ai, "build_opener", lambda handler: client)
    monkeypatch.setattr(ai, "sleep", Mock())
    config = SimpleNamespace(session=SimpleNamespace(openai_model="test"), env=Mock(return_value="fake"))
    return config, client.open


def test_send_only_question_and_model_settings(api):
    config, send = api
    send.return_value = response(" -2,5 ")
    assert ai.ask("question", config) == "-2.5"
    config.env.assert_called_once_with("OPENAI_API_KEY")
    send.assert_called_once()
    request = send.call_args.args[0]
    assert request.full_url == "https://api.openai.com/v1/responses"
    assert request.get_header("Authorization") == "Bearer fake"
    data = json.loads(request.data)
    assert data["input"] == "question" and data["model"] == "test" and data["store"] is False
    assert b"fake" not in request.data


def test_transient_failures_then_success(api):
    config, send = api
    send.side_effect = [TimeoutError(), error(503), response("0")]
    assert ai.ask("question", config) == "0"
    assert ai.sleep.call_args_list == [call(1), call(2)]


def test_retry_after_and_invalid_answer(api):
    config, send = api
    send.side_effect = [error(429, "5"), response("7 or 8"), response("8")]
    assert ai.ask("question", config) == "8"
    assert ai.sleep.call_args_list == [call(5), call(2)]


@pytest.mark.parametrize("failure", [
    error(401), error(403), error(400), error(302), error(429, "60"),
    error(429, body=b'{"error":{"code":"insufficient_quota"}}'),
])
def test_no_retry(api, failure):
    config, send = api
    send.side_effect = failure
    with pytest.raises(ai.AIUnavailable):
        ai.ask("question", config)
    send.assert_called_once()
    ai.sleep.assert_not_called()


def test_missing_key(api):
    config, send = api
    config.env.return_value = ""
    with pytest.raises(ai.AIUnavailable):
        ai.ask("question", config)
    send.assert_not_called()


def test_invalid_answers_are_bounded(api):
    config, send = api
    send.side_effect = [response("7 or 8"), response("3", "4"), response(1)]
    with pytest.raises(ai.InvalidAnswer):
        ai.ask("question", config)
    assert send.call_count == 3
    assert ai.sleep.call_count == 2


def test_timeouts_are_bounded(api):
    config, send = api
    send.side_effect = TimeoutError()
    with pytest.raises(ai.AIUnavailable):
        ai.ask("question", config)
    assert send.call_count == 3
    assert ai.sleep.call_count == 2


@pytest.mark.parametrize("name,arguments,valid", [
    ("playwright", {"expression": 'page.locator("article").first.inner_text()'}, True),
    ("playwright", {"expression": 'page.title()', "extra": True}, False),
    ("playwright", {"expression": 'import os'}, False),
    ("select_day", {"option": 1}, False),
])
def test_single_playwright_tool(api, name, arguments, valid):
    config, send = api
    payload = {"status": "completed", "output": [{"type": "function_call", "name": name,
                                                 "arguments": json.dumps(arguments)}]}
    send.side_effect = lambda *_a, **_kw: BytesIO(json.dumps(payload).encode())
    if valid:
        assert ai.decide(config, {}) == arguments["expression"]
        body = json.loads(send.call_args.args[0].data)
        assert body["parallel_tool_calls"] is False and body["store"] is False
        assert [tool["name"] for tool in body["tools"]] == ["playwright"]
    else:
        with pytest.raises(ai.InvalidAnswer):
            ai.decide(config, {})
