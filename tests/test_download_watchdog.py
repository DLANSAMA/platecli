"""A download can always be stopped, even while a read is blocked. Loopback only."""

from __future__ import annotations

import socket
import struct
import threading
import types

import pytest

from bambu_cli import netsafety
from bambu_cli.constants import EXIT_NETWORK_ERROR
from bambu_cli.download import downloader as D
from bambu_cli.errors import BambuError
from bambu_cli.operation import OperationCancelled, OperationControl

HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: model/stl\r\n"
CHUNKED = HEAD + b"Transfer-Encoding: chunked\r\n"


class _Server:
    """Answers one connection with ``start``, then drips a byte at a time, resets, or goes quiet."""

    def __init__(self, start: bytes, then: str):
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.stop = threading.Event()
        self.started = threading.Event()
        self._start, self._then = start, then
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        conn, _ = self._listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(self._start)
            self.started.set()
            if self._then == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                return
            while not self.stop.wait(0.02):
                if self._then == "drip":
                    try:
                        conn.sendall(b"a")
                    except OSError:
                        return

    def close(self):
        self.stop.set()
        self._thread.join(5)
        self._listener.close()


@pytest.fixture
def serve(monkeypatch):
    real = socket.create_connection
    servers = []

    def start(first: bytes, then: str) -> _Server:
        server = _Server(first, then)
        servers.append(server)
        # A public address in the URL, so the address check is the real one.
        monkeypatch.setattr(
            netsafety.socket,
            "create_connection",
            lambda _addr, timeout=None, source=None: real(("127.0.0.1", server.port), timeout),
        )
        return server

    yield start
    for server in servers:
        server.close()


def _args(tmp_path, **over):
    base = dict(
        url="http://93.184.216.34/a.stl", output=str(tmp_path), name=None, max_download_mb=1, json=True, progress=False
    )
    return types.SimpleNamespace(**{**base, **over})


DRIPS = {
    "header": CHUNKED + b"X-Pad: ",
    "chunk-size-line": CHUNKED + b"\r\n5;",
    "body": HEAD + b"Content-Length: 900000\r\n\r\n",
    "body-without-length": HEAD + b"\r\n",
}


@pytest.mark.parametrize("first", DRIPS.values(), ids=DRIPS)
@pytest.mark.parametrize("listing", [False, True], ids=["download", "list-files"])
def test_a_drip_ends_at_the_deadline(serve, monkeypatch, tmp_path, first, listing):
    monkeypatch.setattr(D, "download_deadline_seconds", lambda *_a, **_k: 0.4)
    serve(first, "drip")
    with pytest.raises(BambuError) as ei:
        D._cmd_download(_args(tmp_path, list_files=listing))
    assert ei.value.exit_code == EXIT_NETWORK_ERROR
    assert ei.value.detail["cause"] == "download_deadline"
    assert list(tmp_path.iterdir()) == []


def test_cancel_ends_a_blocked_read(serve, tmp_path):
    server = serve(DRIPS["header"], "drip")
    control = OperationControl()
    canceller = threading.Thread(target=lambda: (server.started.wait(5), control.cancel()))
    canceller.start()
    with pytest.raises(OperationCancelled):
        D._cmd_download(_args(tmp_path), control=control)
    canceller.join()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("first", [b"", HEAD + b"Content-Length: 900000\r\n\r\nsolid"], ids=["header", "body"])
@pytest.mark.parametrize("then", ["reset", "quiet"])
@pytest.mark.parametrize("listing", [False, True], ids=["download", "list-files"])
def test_a_lost_or_silent_connection_is_a_network_error(serve, monkeypatch, tmp_path, first, then, listing):
    monkeypatch.setattr(D, "DOWNLOAD_TIMEOUT", 0.3)
    serve(first, then)
    with pytest.raises(BambuError) as ei:
        D._cmd_download(_args(tmp_path, list_files=listing))
    assert ei.value.exit_code == EXIT_NETWORK_ERROR
    assert "Local file" not in str(ei.value)
    assert list(tmp_path.iterdir()) == []


def test_the_watchdog_leaves_nothing_behind():
    before = threading.active_count()
    with netsafety.TransferWatchdog(60) as dog:
        left, right = socket.socketpair()
        netsafety.TransferWatchdog.adopt_socket(left)
        assert len(dog._sockets) == 1
    assert dog.fired is None
    assert threading.active_count() == before
    assert dog._sockets[0].fileno() == -1
    left.sendall(b"x")  # an unfired watchdog does not touch the connection
    assert right.recv(1) == b"x"
    netsafety.TransferWatchdog.adopt_socket(left)  # no watchdog here: nothing happens
    left.close()
    right.close()


def test_a_connection_made_after_the_deadline_is_cut_at_once():
    left, right = socket.socketpair()
    with netsafety.TransferWatchdog(0) as dog:
        dog._thread.join(5)
        assert dog.fired == "deadline"
        netsafety.TransferWatchdog.adopt_socket(left)
        assert right.recv(1) == b""
    left.close()
    right.close()


@pytest.mark.parametrize("where", ["open", "read"])
def test_no_route_to_host_is_not_blamed_on_the_disk(monkeypatch, tmp_path, where):
    lost = OSError(113, "No route to host")
    response = types.SimpleNamespace(read=lambda _n: (_ for _ in ()).throw(lost))

    def fail(*_a):
        raise lost

    with pytest.raises(D.urllib.error.URLError) as ei:
        if where == "read":
            D._read_chunk(response, 10)
        else:
            monkeypatch.setattr(D, "polite_open", lambda *_a, **_k: fail())
            D._open(None, None)
    assert ei.value.reason is lost


@pytest.mark.parametrize("error", [TimeoutError("slow"), ConnectionResetError(104, "reset")])
def test_job_list_files_reports_a_lost_connection_as_the_network(monkeypatch, capsys, error):
    import json
    import sys

    from bambu_cli import cli
    from bambu_cli.job import orchestrate

    def lost(*_a, **_k):
        raise error

    monkeypatch.setattr(orchestrate, "inspect_source_catalog", lost)
    monkeypatch.setattr(sys, "argv", ["plate", "job", "https://example.com/parts.zip", "--list-files", "--json"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == EXIT_NETWORK_ERROR
    assert json.loads(capsys.readouterr().out)["failed_step"] == "download"
