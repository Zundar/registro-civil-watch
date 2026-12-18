import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from registro_civil_watch import telemetry


def test_separate_signals_no_duplicate_logs_no_secrets(monkeypatch):
    env = {
        "GRAFANA_CLOUD_OTLP_ENDPOINT": "https://logs.invalid/otlp",
        "GRAFANA_CLOUD_OTLP_INSTANCE_ID": "instance",
        "GRAFANA_CLOUD_OTLP_API_KEY": "private-key",
        "BETTERSTACK_OTLP_ENDPOINT": "https://traces.invalid",
        "BETTERSTACK_OTLP_SOURCE_TOKEN": "private-token",
    }
    config = SimpleNamespace(env=env.get)
    send = Mock(side_effect=lambda *_a, **_kw: BytesIO(b"{}"))
    monkeypatch.setattr(telemetry, "build_opener", lambda _: SimpleNamespace(open=send))
    monkeypatch.setattr(telemetry._worker, "submit", lambda f, *args: f(*args))
    for changed in [True, False]:
        telemetry.emit(config, "calendar.poll", "CLOSED", 1, log=changed)
    requests = [call.args[0] for call in send.call_args_list]
    assert [r.full_url for r in requests] == ["https://traces.invalid/v1/traces",
        "https://logs.invalid/otlp/v1/logs", "https://traces.invalid/v1/traces"]
    assert all(b"private" not in req.data for req in requests)
    span = json.loads(requests[0].data)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    log = json.loads(requests[1].data)["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]
    assert log["traceId"] == span["traceId"]
    assert log["spanId"] == span["spanId"]
