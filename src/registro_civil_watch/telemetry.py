"""Optional OTLP/HTTP exporters for status codes and durations only."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
import json
import secrets
import sys
from threading import BoundedSemaphore
from time import time_ns
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

from .monitor import NoRedirect

SERVICE = "registro-civil-watch"
_worker = ThreadPoolExecutor(max_workers=1)
_capacity = BoundedSemaphore(24)


def attribute(name, value):
    return {"key": name, "value": {"stringValue": value}}


def post(endpoint, auth, signal, record):
    resource = {"attributes": [attribute("service.name", SERVICE)]}
    group = "Logs" if signal == "logs" else "Spans"
    payload = {"resource" + group: [{"resource": resource, "scope" + group: [
        {"logRecords" if signal == "logs" else "spans": [record]}
    ]}]}
    try:
        if urlsplit(endpoint).scheme != "https":
            raise ValueError
        request = Request(endpoint.rstrip("/") + "/v1/" + signal, data=json.dumps(payload).encode(),
                          headers={"Authorization": auth, "Content-Type": "application/json"})
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            result = json.loads(response.read(4096) or b"{}")
            if not isinstance(result, dict) or result.get("partialSuccess"):
                raise ValueError
    except (ValueError, OSError, HTTPException):
        print(f"OTLP {signal} export failed.", file=sys.stderr, flush=True)


def export(config, event, status, start, end, log):
    try:
        env = config.env
        trace_id, span_id = secrets.token_hex(16), secrets.token_hex(8)
        common = {"traceId": trace_id, "spanId": span_id, "attributes": [attribute("outcome", status)]}
        endpoint = env("BETTERSTACK_OTLP_ENDPOINT")
        token = env("BETTERSTACK_OTLP_SOURCE_TOKEN")
        if endpoint and token:
            post(endpoint, "Bearer " + token, "traces", {
                **common, "name": event, "kind": 1, "startTimeUnixNano": str(start), "endTimeUnixNano": str(end),
            })
        endpoint = env("GRAFANA_CLOUD_OTLP_ENDPOINT")
        user, key = env("GRAFANA_CLOUD_OTLP_INSTANCE_ID"), env("GRAFANA_CLOUD_OTLP_API_KEY")
        if log and endpoint and user and key:
            auth = b64encode(f"{user}:{key}".encode()).decode()
            post(endpoint, "Basic " + auth, "logs", {
                **common, "timeUnixNano": str(end), "severityNumber": 9, "severityText": "INFO",
                "body": {"stringValue": f"{SERVICE} {event} {status}"},
            })
    finally:
        _capacity.release()


def emit(config, event, status, start, *, log=True):
    if not (config.env("BETTERSTACK_OTLP_ENDPOINT") or config.env("GRAFANA_CLOUD_OTLP_ENDPOINT")):
        return
    if _capacity.acquire(blocking=False):
        _worker.submit(export, config, event, status, start, time_ns(), log)
