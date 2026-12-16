"""Atomic checkpoint: metrics, Docker cursor and parser context in one file."""

import json
import math
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import duplicacy_exporter as dx  # noqa: E402
from duplicacy_exporter import (  # noqa: E402
    PERSISTED_METRICS,
    BackupState,
    MetricsPersistence,
    StopSignal,
    registry,
    tail_docker_logs,
    tail_log_file,
    total_bytes_uploaded,
)

M = "ckpt-host"


def _frame(payload: bytes) -> bytes:
    return bytes([1, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


def _lines(*items):
    return b"".join(_frame(f"{ts} {text}\n".encode()) for ts, text in items)


class _Resp:
    def __init__(self, data, fail_after=False):
        self.status = 200
        self._data = data
        self._pos = 0
        self._fail_after = fail_after

    def read1(self, n):
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        if not chunk and self._fail_after:
            raise ConnectionResetError("dropped")
        return chunk

    def read(self):
        return b""


def _run_docker(state, responses, stop=None):
    """Feed ``responses`` to successive connections; record each ``since``."""
    sinces = []
    queue = list(responses)

    def fake_request(self_conn, method, url, *a, **k):
        if not queue:
            raise KeyboardInterrupt("done")
        sinces.append(int(url.rsplit("since=", 1)[1]))

    def fake_getresponse(self_conn):
        return queue.pop(0)

    with patch("socket.socket"), \
            patch("http.client.HTTPConnection.request", fake_request), \
            patch("http.client.HTTPConnection.getresponse", fake_getresponse), \
            patch("duplicacy_exporter._load_last_timestamp", return_value=0.0), \
            patch("duplicacy_exporter.time.sleep"):
        with pytest.raises(KeyboardInterrupt):
            tail_docker_logs(state, "c", stop)
    return sinces


def _uploaded(labels):
    return registry.get_sample_value(
        "duplicacy_backup_bytes_uploaded_total",
        dict(zip(dx.BACKUP_LABELS, labels))) or 0.0


RUN = [
    ("2026-01-02T03:00:00.000000001Z", "--- Backup -> Primary (ck) ---"),
    ("2026-01-02T03:00:00.000000002Z", "Storage set to sftp://u@ck-nas.example.com/x"),
    ("2026-01-02T03:00:01.5Z", "Backup for /ck at revision 3 completed"),
    ("2026-01-02T03:00:01.5Z", "All chunks: 5 total, 1K bytes; 1 new, 1K bytes, 1K bytes uploaded"),
]
LABELS = ("ck", "ck-nas", M)


# ---------------------------------------------------------------------------
# Docker cursor and reconnect
# ---------------------------------------------------------------------------

@patch("duplicacy_exporter.MACHINE_NAME", M)
@patch("duplicacy_exporter.REPLAY_HOURS", 10 ** 6)
def test_reconnect_resumes_from_cursor_and_does_not_double_count():
    state = BackupState()
    before = _uploaded(LABELS)
    first = _Resp(_lines(*RUN), fail_after=True)
    # The second connection overlaps everything already read, then has one
    # more line at the same nanosecond as the cursor but different text.
    again = _Resp(_lines(*RUN, ("2026-01-02T03:00:01.5Z", "1 file was not included due to access errors")))
    sinces = _run_docker(state, [first, again])

    assert _uploaded(LABELS) - before == 1024  # counted once, not twice
    cursor_s = 1767322801  # 2026-01-02T03:00:01Z
    assert sinces[1] == cursor_s - dx.DOCKER_RESUME_OVERLAP
    assert registry.get_sample_value(
        "duplicacy_backup_last_files_skipped",
        dict(zip(dx.BACKUP_LABELS, LABELS))) == 1


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_reconnect_without_cursor_and_bounded_overlap():
    state = BackupState()
    now = 2_000_000_000
    with patch("duplicacy_exporter.REPLAY_HOURS", 1):
        assert dx._docker_since(state, now) == now - 3600
        state.cursor_ns = (now - 10) * 1_000_000_000
        assert dx._docker_since(state, now) == now - 10 - dx.DOCKER_RESUME_OVERLAP
        state.cursor_ns = (now - 99999) * 1_000_000_000  # older than the replay
        assert dx._docker_since(state, now) == now - 3600


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_same_nanosecond_lines_are_kept_and_repeats_dropped():
    state = BackupState()
    seen = []
    state.process_line = lambda line, log_time=0.0: seen.append(line)
    ts = "2026-01-02T03:00:00.000000007Z"
    assert state.process_docker_line(f"{ts} a") is True
    assert state.process_docker_line(f"{ts} b") is True
    assert state.process_docker_line(f"{ts} a") is False
    assert state.process_docker_line("2026-01-02T03:00:00.000000006Z old") is False
    assert seen == ["a", "b"]


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_legacy_timestamp_file_seeds_the_cursor(tmp_path):
    ts_file = tmp_path / "last_ts"
    ts_file.write_text("1767322800.123456\n")
    state = BackupState()
    with patch("duplicacy_exporter.TIMESTAMP_FILE", str(ts_file)), \
            patch("socket.socket"), \
            patch("http.client.HTTPConnection.request",
                  side_effect=KeyboardInterrupt("stop")):
        with pytest.raises(KeyboardInterrupt):
            tail_docker_logs(state, "c")
    assert state.cursor_ns == 1767322800_123456_999


# ---------------------------------------------------------------------------
# Checkpoint file
# ---------------------------------------------------------------------------

@patch("duplicacy_exporter.MACHINE_NAME", M)
@patch("duplicacy_exporter.REPLAY_HOURS", 10 ** 6)
def test_restart_replays_nothing_twice(tmp_path):
    """Save a checkpoint, 'restart' into a fresh state, replay the same log."""
    path = str(tmp_path / "state.json")
    state = BackupState()
    before = _uploaded(LABELS)
    _run_docker(state, [_Resp(_lines(*RUN))])
    MetricsPersistence(path, registry, {}, state=state).save()

    doc = json.loads(Path(path).read_text())
    assert doc["schema"] == dx.CHECKPOINT_SCHEMA
    assert doc["cursor"]["docker_ns"] == 1767322801_500000000
    assert len(doc["cursor"]["seen"]) == 2
    ctx = next(c for c in doc["contexts"] if c["run_id"] == "")
    assert ctx["completed_labels"] == list(LABELS)

    fresh = BackupState()
    MetricsPersistence(path, registry, {}, state=fresh).restore()
    assert fresh.cursor_ns == state.cursor_ns
    assert fresh.contexts[""].completed_labels == LABELS
    _run_docker(fresh, [_Resp(_lines(*RUN))])
    assert _uploaded(LABELS) - before == 1024


@patch("duplicacy_exporter.MACHINE_NAME", "")
def test_saved_parser_context_resumes_a_run_mid_flight(tmp_path):
    path = str(tmp_path / "state.json")
    state = BackupState()
    for line in ("DUPLICACY_META machine=mid-host",
                 "--- Backup -> Primary (mid) ---",
                 "Storage set to sftp://u@mid-nas.example.com/x"):
        state.process_line(line)
    MetricsPersistence(path, registry, {}, state=state).save()

    fresh = BackupState()
    MetricsPersistence(path, registry, {}, state=fresh).restore()
    fresh.process_line("Backup for /mid at revision 8 completed")
    assert registry.get_sample_value(
        "duplicacy_backup_last_revision",
        {"snapshot_id": "mid", "storage_target": "mid-nas", "machine": "mid-host"}) == 8


def test_environment_overrides_saved_machine(tmp_path):
    path = str(tmp_path / "state.json")
    with patch("duplicacy_exporter.MACHINE_NAME", "old"):
        state = BackupState()
        MetricsPersistence(path, registry, {}, state=state).save()
    with patch("duplicacy_exporter.MACHINE_NAME", "new"):
        fresh = BackupState()
        MetricsPersistence(path, registry, {}, state=fresh).restore()
    assert fresh.machine == "new"


def _write(path, doc):
    Path(path).write_text(json.dumps(doc))


def test_legacy_list_checkpoint_still_restores(tmp_path):
    path = tmp_path / "s.json"
    _write(path, [{"name": "duplicacy_backup_last_revision",
                   "labels": {"snapshot_id": "lg", "storage_target": "t", "machine": "m"},
                   "value": 4}])
    state = BackupState()
    assert MetricsPersistence(str(path), registry, PERSISTED_METRICS, state=state).restore() == 1
    assert state.cursor_ns == 0


@pytest.mark.parametrize("doc", [
    {"schema": 99, "metrics": []},
    {"schema": "2", "metrics": []},
    {"metrics": []},
    {"schema": 2, "metrics": {}},
    {"schema": 2, "metrics": [], "cursor": {"docker_ns": -1}},
    {"schema": 2, "metrics": [], "cursor": {"docker_ns": 1.5}},
    {"schema": 2, "metrics": [], "cursor": {"docker_ns": 1, "seen": [1]}},
    {"schema": 2, "metrics": [], "contexts": [{"run_id": "", "uploaded": "x"}]},
    {"schema": 2, "metrics": [], "contexts": "nope"},
])
def test_invalid_checkpoint_is_ignored_as_a_whole(tmp_path, doc):
    doc = dict(doc)
    doc["metrics"] = doc["metrics"] if not isinstance(doc.get("metrics"), list) else [
        {"name": "duplicacy_backup_last_revision",
         "labels": {"snapshot_id": "bad", "storage_target": "t", "machine": "m"},
         "value": 77}]
    path = tmp_path / "s.json"
    _write(path, doc)
    state = BackupState()
    state.cursor_ns = 5
    assert MetricsPersistence(str(path), registry, PERSISTED_METRICS, state=state).restore() == 0
    assert state.cursor_ns == 5
    assert registry.get_sample_value(
        "duplicacy_backup_last_revision",
        {"snapshot_id": "bad", "storage_target": "t", "machine": "m"}) is None


def test_non_finite_values_never_written_or_restored(tmp_path):
    from prometheus_client import CollectorRegistry, Gauge
    reg = CollectorRegistry()
    g = Gauge("nf_g", "d", ["a"], registry=reg)
    g.labels("nan").set(float("nan"))
    g.labels("inf").set(float("inf"))
    g.labels("ok").set(2)
    path = tmp_path / "s.json"
    p = MetricsPersistence(str(path), reg, {"nf_g": g})
    assert p.save() is True
    text = path.read_text()
    assert "NaN" not in text and "Infinity" not in text
    assert {r["labels"]["a"] for r in json.loads(text)["metrics"]} == {"ok"}

    path.write_text('{"schema": 2, "metrics": [{"name": "nf_g", "labels": {"a": "x"}, "value": NaN}]}')
    reg2 = CollectorRegistry()
    g2 = Gauge("nf_g", "d", ["a"], registry=reg2)
    assert MetricsPersistence(str(path), reg2, {"nf_g": g2}).restore() == 0
    assert not any(math.isnan(s.value) for m in reg2.collect() for s in m.samples)


def test_save_fsyncs_file_and_directory(tmp_path):
    from prometheus_client import CollectorRegistry, Gauge
    reg = CollectorRegistry()
    g = Gauge("fs_g", "d", registry=reg)
    g.set(1)
    calls = []
    real_fsync = dx.os.fsync
    with patch("duplicacy_exporter.os.fsync", side_effect=lambda fd: (calls.append(fd), real_fsync(fd))):
        assert MetricsPersistence(str(tmp_path / "s.json"), reg, {"fs_g": g}).save()
    assert len(calls) == 2  # the temp file, then its directory


def test_checkpoint_is_taken_under_the_state_lock(tmp_path):
    state = BackupState()
    p = MetricsPersistence(str(tmp_path / "s.json"), registry, {}, state=state)
    seen = []
    real = state.checkpoint_state

    def checking():
        # RLock owned by this thread: acquire(blocking=False) succeeds only
        # for the owner, and _is_owned is the direct check.
        seen.append(state.lock._is_owned())
        return real()

    state.checkpoint_state = checking
    p.save()
    assert seen == [True]


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

def test_shutdown_stops_workers_before_the_final_write():
    order = []
    stop = StopSignal()
    worker = MagicMock()
    worker.join.side_effect = lambda t: order.append(("join", stop.is_set()))
    worker.is_alive.return_value = False
    persistence = MagicMock()
    persistence.save.side_effect = lambda: order.append(("save", stop.is_set()))
    dx._shutdown(stop, [worker], persistence, None)
    assert order == [("join", True), ("save", True)]


def test_stop_signal_runs_closers_and_late_registrations():
    stop = StopSignal()
    hits = []
    stop.on_stop("a", lambda: hits.append("a"))
    stop.on_stop("b", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    stop.set()
    stop.on_stop("late", lambda: hits.append("late"))
    assert hits == ["a", "late"]


def test_docker_tailer_unblocks_when_stopped():
    """A tailer blocked in a socket read returns once the stop signal closes it."""
    stop = StopSignal()
    state = BackupState()
    unblock = threading.Event()

    class BlockingResp:
        status = 200

        def read1(self, n):
            unblock.wait(5)
            return b""

    def fake_request(self_conn, *a, **k):
        self_conn.sock = MagicMock()
        self_conn.sock.shutdown.side_effect = lambda how: unblock.set()

    with patch("http.client.HTTPConnection.request", fake_request), \
            patch("http.client.HTTPConnection.getresponse", lambda c: BlockingResp()), \
            patch("duplicacy_exporter._load_last_timestamp", return_value=0.0):
        t = threading.Thread(target=tail_docker_logs, args=(state, "c", stop), daemon=True)
        t.start()
        assert not unblock.wait(0.2)
        stop.set()
        t.join(5)
    assert not t.is_alive()


def test_file_tailer_returns_when_stopped(tmp_path):
    log = tmp_path / "d.log"
    log.write_text("")
    stop = threading.Event()
    state = BackupState()
    t = threading.Thread(target=tail_log_file, args=(state, str(log), stop), daemon=True)
    t.start()
    stop.set()
    t.join(5)
    assert not t.is_alive()


def test_counter_restore_matches_total_bytes_series(tmp_path):
    """Guard: the checkpoint keys the uploaded-bytes counter by its base name."""
    assert PERSISTED_METRICS["duplicacy_backup_bytes_uploaded"] is total_bytes_uploaded
