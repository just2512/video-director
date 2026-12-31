"""Regression tests for the disconnect-aware /api/events SSE handler.

W3-SSE-DISCONNECT-RELEASE-20261231: the handler must notice a closed client
socket promptly (EOF/RST), unsubscribe its queue and let a non-daemon
(``daemon_threads=False`` / ``block_on_close=True``) test server close quickly.
The SSE wire protocol itself must remain byte-compatible with the previous
implementation: 200 + ``text/event-stream``/``no-cache``/``keep-alive`` headers,
the initial ``event: hello`` frame, ``data: {json}`` event frames and the
``: keepalive`` heartbeat every 15 seconds.

All tests use real loopback sockets and no 15s sleeps; they are portable
between Windows and Linux.
"""
from __future__ import annotations

import importlib
import json
import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import pytest

HELLO_EVENT = b'event: hello\ndata: {"connected": true}\n\n'


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    """Same teardown semantics as the browser test servers.

    ``daemon_threads = False`` plus ``block_on_close = True`` make
    ``server_close()`` join every request-handler thread, so a handler that
    still waits on a dead SSE client directly delays server teardown.
    """

    daemon_threads = False
    block_on_close = True


@pytest.fixture()
def web_server(tmp_path, monkeypatch):
    """Isolated webui.server module (storage root under pytest tmp_path)."""
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    import webui.server as server_module

    server_module = importlib.reload(server_module)
    server_module.COMPOSER_ROOT = storage
    server_module.STORAGE = storage.parent
    with server_module._SSE_LOCK:
        server_module._SSE_SUBSCRIBERS.clear()
    yield server_module


def _subscriber_count(web_server) -> int:
    with web_server._SSE_LOCK:
        return len(web_server._SSE_SUBSCRIBERS)


def _wait_until(predicate, timeout: float, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


@contextmanager
def _running_server(web_server):
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive(), "serve_forever thread is still running after close"


class _SSEClient:
    """Minimal raw-socket EventSource stand-in (keeps exact wire bytes)."""

    def __init__(self, port: int, timeout: float = 5.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.sock.sendall(
            b"GET /api/events HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Accept: text/event-stream\r\n"
            b"Connection: keep-alive\r\n"
            b"\r\n"
        )
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AssertionError("connection closed before SSE response headers")
            self.buffer += chunk
        self.headers, _, self.buffer = self.buffer.partition(b"\r\n\r\n")

    def read_block(self, timeout: float = 3.0) -> bytes:
        """Return the next SSE block, up to and including its terminating blank line."""
        deadline = time.monotonic() + timeout
        while b"\n\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"no SSE block within {timeout}s; buffer={self.buffer!r}")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except TimeoutError as exc:
                raise AssertionError(
                    f"no SSE block within {timeout}s; buffer={self.buffer!r}"
                ) from exc
            if not chunk:
                raise AssertionError("SSE connection closed while waiting for a block")
            self.buffer += chunk
        block, _, rest = self.buffer.partition(b"\n\n")
        self.buffer = rest
        return block + b"\n\n"

    def read_hello(self) -> bytes:
        block = self.read_block()
        assert block == HELLO_EVENT
        return block

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def abort(self) -> None:
        """Close with TCP RST (SO_LINGER 0) to exercise the reset path."""
        # Windows linger uses two shorts; POSIX struct linger uses two ints.
        linger_format = "hh" if sys.platform == "win32" else "ii"
        try:
            self.sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(linger_format, 1, 0)
            )
        except (OSError, ValueError):
            pass
        self.close()


def _assert_data_block(block: bytes) -> dict:
    assert block.startswith(b"data: "), block
    assert block.endswith(b"\n\n"), block
    return json.loads(block[len(b"data: "):-2].decode("utf-8"))


def test_request_thread_and_server_close_promptly_after_client_disconnect(web_server):
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = None
    try:
        client = _SSEClient(server.server_port)
        client.read_hello()
        assert _subscriber_count(web_server) == 1
        client.close()
        client = None
        started = time.monotonic()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        elapsed = time.monotonic() - started
        assert not thread.is_alive(), "serve_forever thread is still running after close"
        assert _subscriber_count(web_server) == 0
        assert elapsed < 5.0, (
            f"server_close() waited {elapsed:.2f}s for a disconnected SSE client"
        )
    finally:
        if client is not None:
            client.close()
        server.shutdown()
        server.server_close()


def test_subscriber_queue_is_removed_after_client_disconnect(web_server):
    with _running_server(web_server) as server:
        client = _SSEClient(server.server_port)
        try:
            client.read_hello()
            assert _subscriber_count(web_server) == 1
            client.close()
            assert _wait_until(lambda: _subscriber_count(web_server) == 0, timeout=3.0), (
                "SSE subscriber queue leaked after client disconnect"
            )
        finally:
            client.close()


def test_subscriber_queue_is_removed_after_client_reset(web_server):
    with _running_server(web_server) as server:
        client = _SSEClient(server.server_port)
        try:
            client.read_hello()
            assert _subscriber_count(web_server) == 1
            client.abort()
            assert _wait_until(lambda: _subscriber_count(web_server) == 0, timeout=3.0), (
                "SSE subscriber queue leaked after client reset"
            )
        finally:
            client.close()


def test_hello_and_published_event_are_delivered_with_exact_wire_format(web_server):
    with _running_server(web_server) as server:
        client = _SSEClient(server.server_port)
        try:
            header_text = client.headers.decode("iso-8859-1")
            header_lines = [line.strip().lower() for line in header_text.split("\r\n")]
            assert header_lines[0] == "http/1.0 200 ok"
            assert "content-type: text/event-stream" in header_lines
            assert "cache-control: no-cache" in header_lines
            assert "connection: keep-alive" in header_lines
            assert client.read_block() == HELLO_EVENT

            web_server.sse_publish("director", {"phase": "planning", "project_id": "p1"})
            block = client.read_block()
            assert _assert_data_block(block) == {
                "event": "director",
                "data": {"phase": "planning", "project_id": "p1"},
            }

            # sse_publish keeps ensure_ascii=False: non-ASCII data stays UTF-8 JSON.
            web_server.sse_publish("film_ai", {"phase": "proposed", "note": "中文事件"})
            block = client.read_block()
            raw_payload = block[len(b"data: "):-2]
            assert "中文事件".encode() in raw_payload
            assert json.loads(raw_payload.decode("utf-8")) == {
                "event": "film_ai",
                "data": {"phase": "proposed", "note": "中文事件"},
            }
        finally:
            client.close()


def test_keepalive_heartbeat_is_emitted_and_default_interval_stays_15s(web_server, monkeypatch):
    assert web_server.SSE_KEEPALIVE_SECONDS == 15.0
    monkeypatch.setattr(web_server, "SSE_KEEPALIVE_SECONDS", 0.2)
    with _running_server(web_server) as server:
        client = _SSEClient(server.server_port)
        try:
            client.read_hello()
            assert client.read_block(timeout=3.0) == b": keepalive\n\n"
            # Data delivery still works between keepalive frames.
            web_server.sse_publish("director", {"phase": "done"})
            block = client.read_block(timeout=3.0)
            while block == b": keepalive\n\n":
                block = client.read_block(timeout=3.0)
            assert _assert_data_block(block) == {"event": "director", "data": {"phase": "done"}}
        finally:
            client.close()


def test_reconnect_after_disconnect_receives_events(web_server):
    with _running_server(web_server) as server:
        first = _SSEClient(server.server_port)
        first.read_hello()
        first.close()
        assert _wait_until(lambda: _subscriber_count(web_server) == 0, timeout=3.0)

        second = _SSEClient(server.server_port)
        try:
            second.read_hello()
            assert _subscriber_count(web_server) == 1
            web_server.sse_publish("film_ai", {"phase": "planning"})
            block = second.read_block(timeout=3.0)
            while block == b": keepalive\n\n":
                block = second.read_block(timeout=3.0)
            assert _assert_data_block(block) == {
                "event": "film_ai",
                "data": {"phase": "planning"},
            }
            assert _subscriber_count(web_server) == 1
        finally:
            second.close()
        assert _wait_until(lambda: _subscriber_count(web_server) == 0, timeout=3.0)


def test_concurrent_clients_receive_events_and_one_disconnect_does_not_break_the_other(web_server):
    with _running_server(web_server) as server:
        first = _SSEClient(server.server_port)
        second = _SSEClient(server.server_port)
        try:
            first.read_hello()
            second.read_hello()
            assert _subscriber_count(web_server) == 2

            web_server.sse_publish("asset", {"phase": "imported", "project_id": "p1"})
            for client in (first, second):
                assert _assert_data_block(client.read_block(timeout=3.0)) == {
                    "event": "asset",
                    "data": {"phase": "imported", "project_id": "p1"},
                }

            first.close()
            assert _wait_until(lambda: _subscriber_count(web_server) == 1, timeout=3.0)

            # The still-connected client keeps receiving events.
            web_server.sse_publish("director", {"phase": "done"})
            block = second.read_block(timeout=3.0)
            while block == b": keepalive\n\n":
                block = second.read_block(timeout=3.0)
            assert _assert_data_block(block) == {"event": "director", "data": {"phase": "done"}}
            assert _subscriber_count(web_server) == 1
        finally:
            first.close()
            second.close()
        assert _wait_until(lambda: _subscriber_count(web_server) == 0, timeout=3.0)


def test_slow_consumer_queue_overflow_still_drops_subscriber_without_blocking(web_server):
    subscriber = web_server.sse_subscribe()
    assert subscriber.maxsize == 200
    for index in range(200):
        subscriber.put_nowait(json.dumps({"event": "flood", "data": {"index": index}}))
    started = time.monotonic()
    web_server.sse_publish("director", {"phase": "done"})
    assert time.monotonic() - started < 1.0
    with web_server._SSE_LOCK:
        assert subscriber not in web_server._SSE_SUBSCRIBERS
