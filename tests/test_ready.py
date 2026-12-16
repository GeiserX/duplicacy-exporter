"""/ready reflects startup and collector connectivity; /health stays liveness."""

import io
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import duplicacy_exporter as dx  # noqa: E402
from duplicacy_exporter import READINESS, BackupState, MetricsHTTPHandler  # noqa: E402


class _Req:
    def __init__(self, path):
        self.data = f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        self.sent = b""

    def makefile(self, mode, buffering=-1):
        return io.BytesIO(self.data) if "r" in mode else io.BytesIO()

    def sendall(self, data):
        self.sent += data


def _get(path):
    req = _Req(path)
    MetricsHTTPHandler(req, ("127.0.0.1", 1), MagicMock())
    return int(req.sent.split(b" ", 2)[1]), req.sent.split(b"\r\n\r\n", 1)[1]


@pytest.fixture(autouse=True)
def _fresh_readiness():
    READINESS.reset()
    yield
    READINESS.reset()


def test_not_ready_until_initialized_but_healthy():
    status, body = _get("/ready")
    assert status == 503 and b"startup: initializing" in body
    assert _get("/health")[0] == 200


def test_webhook_mode_ready_after_startup():
    READINESS.mark_initialized()
    assert _get("/ready") == (200, b"READY\n")
    assert _get("/readyz")[0] == 200


def test_collector_down_is_not_ready():
    READINESS.mark_initialized()
    READINESS.set("log_tail", False, "Docker log stream error: refused")
    status, body = _get("/ready")
    assert status == 503
    assert b"log_tail: not ready (Docker log stream error: refused)" in body
    assert _get("/health")[0] == 200


def test_docker_stream_open_but_idle_is_ready():
    """A connected stream with no lines yet (nightly backup idle) is ready."""
    READINESS.mark_initialized()
    seen = threading.Event()

    class IdleResp:
        status = 200

        def read1(self, n):
            seen.set()
            raise KeyboardInterrupt("stop while idle")

    with patch("socket.socket"), \
            patch("http.client.HTTPConnection.request"), \
            patch("http.client.HTTPConnection.getresponse", lambda c: IdleResp()), \
            patch("duplicacy_exporter._load_last_timestamp", return_value=0.0):
        with pytest.raises(KeyboardInterrupt):
            dx.tail_docker_logs(BackupState(), "idle-container")
    assert seen.is_set()
    assert _get("/ready")[0] == 200


def test_docker_error_makes_not_ready():
    READINESS.mark_initialized()
    with patch("socket.socket"), \
            patch("http.client.HTTPConnection.request",
                  side_effect=ConnectionRefusedError("refused")), \
            patch("duplicacy_exporter._load_last_timestamp", return_value=0.0), \
            patch("time.sleep", side_effect=KeyboardInterrupt("stop")):
        with pytest.raises(KeyboardInterrupt):
            dx.tail_docker_logs(BackupState(), "c")
    assert _get("/ready")[0] == 503


def test_log_file_missing_then_present(tmp_path):
    READINESS.mark_initialized()
    log = tmp_path / "d.log"
    stop = threading.Event()
    calls = 0

    def fake_sleep(_s):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert _get("/ready")[0] == 503  # not found yet
            log.write_text("")
        if READINESS.status()[0] or calls > 100:
            stop.set()

    with patch("time.sleep", side_effect=fake_sleep):
        dx.tail_log_file(BackupState(), str(log), stop)
    assert _get("/ready")[0] == 200


@patch("duplicacy_exporter.MODE", "webhook")
@patch("duplicacy_exporter.LISTEN_PORT", 0)
@patch("duplicacy_exporter.PERSIST_ENABLED", False)
def test_main_marks_ready_before_serving():
    states = []
    server = MagicMock()
    server.serve_forever.side_effect = lambda: (states.append(READINESS.status()[0]),
                                                (_ for _ in ()).throw(KeyboardInterrupt()))
    with patch.object(dx, "HTTPServer", return_value=server):
        dx.main()
    assert states == [True]
