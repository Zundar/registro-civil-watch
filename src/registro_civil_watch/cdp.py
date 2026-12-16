"""Constrain Playwright CDP discovery and WebSocket upgrades to one loopback listener."""

from contextlib import contextmanager
from http.client import HTTPException, HTTPResponse
from io import BufferedReader, RawIOBase
from ipaddress import ip_address
import json
import re
from select import select
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
from time import monotonic
from urllib.parse import SplitResult, urlsplit

from .config import ConfigError, loopback_cdp

LIMIT = 16_384


class DeadlineReader(RawIOBase):
    """A buffered HTTP reader that charges every receive to one deadline."""

    def __init__(self, peer: socket.socket, deadline: float):
        self.peer = peer
        self.deadline = deadline

    def makefile(self, _mode: str):
        return BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Chrome discovery deadline elapsed")
        self.peer.settimeout(remaining)
        return self.peer.recv_into(buffer)


def version_document(address: SplitResult) -> dict:
    deadline = monotonic() + 5
    with socket.create_connection((address.hostname, address.port), timeout=5) as peer:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Chrome discovery deadline elapsed")
        peer.settimeout(remaining)
        peer.sendall(f"GET /json/version HTTP/1.1\r\nHost: {address.netloc}\r\nConnection: close\r\n\r\n".encode("ascii"))
        with HTTPResponse(DeadlineReader(peer, deadline)) as response:
            response.begin()
            if response.status != 200:
                raise ValueError
            data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError
    return json.loads(data)


def discover(endpoint: str) -> SplitResult:
    try:
        address = urlsplit(loopback_cdp(endpoint))
        target = urlsplit(version_document(address)["webSocketDebuggerUrl"])
        listener = ip_address(address.hostname)
        target_port = target.port if target.port is not None else 80
        if target.scheme != "ws" or any(("@" in target.netloc, target.query, target.fragment)):
            raise ValueError
        if (ip_address(target.hostname or ""), target_port) != (listener, address.port):
            raise ValueError
        if not re.fullmatch(r"/devtools/browser/[0-9a-f-]{36}", target.path):
            raise ValueError
    except (HTTPException, OSError, ValueError, KeyError, TypeError):
        raise ConfigError("Chrome did not provide a WebSocket on the configured loopback listener.") from None
    host = f"[{listener}]" if listener.version == 6 else str(listener)
    return target._replace(netloc=f"{host}:{address.port}")


def read_upgrade(peer: socket.socket) -> tuple[bytes, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        block = peer.recv(4096)
        if not block or len(data) + len(block) > LIMIT:
            raise ValueError("Invalid WebSocket upgrade")
        data += block
    header, _, remainder = data.partition(b"\r\n\r\n")
    return header, remainder


def relay_bytes(left: socket.socket, right: socket.socket) -> None:
    while True:
        readable, _, _ = select([left, right], [], [])
        for source in readable:
            data = source.recv(65_536)
            if not data:
                return
            destination = right if source is left else left
            destination.sendall(data)


def forward_upgrade(client: socket.socket, backend: socket.socket, target: SplitResult) -> None:
    header, remaining = read_upgrade(client)
    first, *headers = header.split(b"\r\n")
    if first != f"GET {target.path} HTTP/1.1".encode("ascii"):
        return
    headers = [header for header in headers if not header.lower().startswith(b"host:")]
    headers.insert(0, b"Host: " + target.netloc.encode("ascii"))
    backend.sendall(b"\r\n".join([first, *headers, b"", b""]) + remaining)
    response, remaining = read_upgrade(backend)
    # Playwright follows WebSocket redirects, so only forward a successful upgrade.
    if response.split(b"\r\n", 1)[0].startswith(b"HTTP/1.1 101 "):
        client.sendall(response + b"\r\n\r\n" + remaining)
        relay_bytes(client, backend)


@contextmanager
def cdp_transport(endpoint: str):
    target = discover(endpoint)

    class Handler(BaseRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(10)
            try:
                with socket.create_connection((target.hostname, target.port), timeout=10) as backend:
                    forward_upgrade(self.request, backend, target)
            except (OSError, ValueError):
                return

    with ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"ws://127.0.0.1:{server.server_address[1]}{target.path}"
        finally:
            server.shutdown()
            thread.join()
