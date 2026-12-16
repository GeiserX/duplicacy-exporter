"""
Duplicacy Prometheus Exporter v0.7.0

Exports real-time and summary backup metrics from Duplicacy CLI or Web UI.

Modes:
  - log_tail: Tails Docker container logs (or a log file) for real-time metrics
  - webhook:  Receives POST from Duplicacy Web UI report_url

Optional storage poller (opt-in, off by default): periodically runs the
duplicacy CLI ``list`` / ``check`` commands to export storage size and revision
counts, which the Web UI webhook payload cannot carry.

Durable metric state (on by default): the last completed backup / storage / prune
values are snapshotted to ``STATE_FILE`` and reloaded on startup, so a restart no
longer leaves Home Assistant sensors unavailable until the next backup runs
(issue duplicacy-ha#12).
"""

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler

from prometheus_client import (
    CollectorRegistry,
    Gauge,
    Counter,
    Info,
    generate_latest,
    CONTENT_TYPE_LATEST,
)

VERSION = "0.7.0"

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MODE = os.getenv("MODE", "log_tail")  # log_tail | webhook
LISTEN_PORT = int(os.getenv("LISTEN_PORT", "9750"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
DOCKER_CONTAINER_NAME = os.getenv("DOCKER_CONTAINER_NAME", "duplicacy-cli-cron")
LOG_FILE = os.getenv("LOG_FILE", "")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook")
MACHINE_NAME = os.getenv("MACHINE_NAME", "")
# Explicit snapshot id for stock-CLI log_tail users whose logs carry no section
# headers / DUPLICACY_META lines. Seeds BackupState so summary metrics resolve.
SNAPSHOT_ID = os.getenv("SNAPSHOT_ID", "")
TAILSCALE_DOMAIN = os.getenv("TAILSCALE_DOMAIN", "")
REPLAY_HOURS = int(os.getenv("REPLAY_HOURS", "25"))
# Legacy Docker log cursor (before the single checkpoint). Read once to seed the
# cursor when STATE_FILE has none; the cursor now lives in STATE_FILE, written
# in the same atomic checkpoint as the counters it produced.
TIMESTAMP_FILE = os.getenv("TIMESTAMP_FILE", "/data/duplicacy_exporter_last_ts")
MAX_LOG_BUFFER = int(os.getenv("MAX_LOG_BUFFER", str(1024 * 1024)))  # 1 MB
# On a Docker reconnect, ask for this many seconds before the saved cursor and
# drop what was already parsed, so no line at the boundary is lost or doubled.
DOCKER_RESUME_OVERLAP = int(os.getenv("DOCKER_RESUME_OVERLAP", "5"))
# How long shutdown waits for each worker thread before the final state write.
SHUTDOWN_TIMEOUT = float(os.getenv("SHUTDOWN_TIMEOUT", "5"))

# --- Optional storage poller (opt-in, off by default) ---------------------
# The Duplicacy Web UI webhook cannot carry storage size or revision counts.
# When enabled, the poller runs the duplicacy CLI to collect them. It needs the
# duplicacy binary plus storage credentials / an initialised repository inside
# the exporter container, so it is disabled unless POLLER_ENABLED is truthy.
POLLER_ENABLED = os.getenv("POLLER_ENABLED", "").strip().lower() in {"1", "true", "yes"}
POLLER_INTERVAL = int(os.getenv("POLLER_INTERVAL", "86400"))  # seconds between cycles
DUPLICACY_BIN = os.getenv("DUPLICACY_BIN", "duplicacy")
POLLER_TIMEOUT = int(os.getenv("POLLER_TIMEOUT", "1800"))  # per-command timeout (seconds)

# --- Durable metric state (on by default) ---------------------------------
# Prometheus metrics live only in memory, so a restart wipes them and HA sensors
# go unavailable/unknown until the next backup reports (issue duplicacy-ha#12).
# We snapshot the durable "last completed" values to STATE_FILE and reload them
# on startup. Mount a volume at STATE_FILE's directory (default /data) so the
# state also survives container re-creation (image upgrades), not just restarts.
PERSIST_ENABLED = os.getenv("PERSIST_ENABLED", "true").strip().lower() in {"1", "true", "yes"}
STATE_FILE = os.getenv("STATE_FILE", "/data/duplicacy_exporter_state.json")
PERSIST_INTERVAL = int(os.getenv("PERSIST_INTERVAL", "15"))  # seconds between snapshots

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("duplicacy-exporter")

# ---------------------------------------------------------------------------
# Storage host mapping
# ---------------------------------------------------------------------------

def _load_storage_host_map() -> dict:
    """Parse STORAGE_HOST_MAP env var: JSON mapping hostname/IP -> display name.

    Example: {"192.168.1.10": "nas", "10.0.0.5": "offsite"}
    """
    raw = os.getenv("STORAGE_HOST_MAP", "")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid STORAGE_HOST_MAP JSON, ignoring")
        return {}

_STORAGE_HOST_MAP = _load_storage_host_map()


def _load_poller_repositories() -> list:
    """Parse POLLER_REPOSITORIES env var: JSON list of repository descriptors.

    Each item is an object: {"path": str (required),
                             "storage": str (optional, default "default"),
                             "storage_name": str (optional),
                             "snapshot_id": str (optional)}.
    Returns [] (with a warning) on invalid JSON or a non-list value.
    """
    raw = os.getenv("POLLER_REPOSITORIES", "")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Invalid POLLER_REPOSITORIES JSON, ignoring")
        return []
    if not isinstance(parsed, list):
        logger.warning("POLLER_REPOSITORIES must be a JSON list, ignoring")
        return []
    return parsed


def _get_first(payload: dict, *keys, default=0):
    """Return the first present, non-None value among ``keys`` in ``payload``.

    Duplicacy's report payloads occasionally rename or omit fields; this picks
    the first usable alias and falls back to ``default`` when none are present.
    """
    for key in keys:
        value = payload.get(key)
        if value is not None:
            return value
    return default


def _extract_storage_target(url: str) -> str:
    """Derive a human-readable target name from a storage URL.

    minio://garage@nas.example.ts.net:9000/... -> nas
    sftp://user@offsite.example.ts.net/...     -> offsite
    minio://garage@192.168.1.10:9000/...       -> (via STORAGE_HOST_MAP)
    """
    m = re.search(r"@([^:/]+)", url)
    if not m:
        m = re.search(r"://([^:/]+)", url)
    if not m:
        return url

    host = m.group(1)

    if host in _STORAGE_HOST_MAP:
        return _STORAGE_HOST_MAP[host]

    ts_suffix = f".{TAILSCALE_DOMAIN}"
    if TAILSCALE_DOMAIN and host.endswith(ts_suffix):
        return host[: -len(ts_suffix)]

    if "." in host and not host.replace(".", "").isdigit():
        return host.split(".")[0]

    return host


def _basename(path: str) -> str:
    """Last path component of a source directory, used as a backup identifier.

    Handles POSIX (/) and Windows (\\) separators and trailing slashes.
    """
    if not path:
        return ""
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

registry = CollectorRegistry()

EXPORTER_INFO = Info(
    "duplicacy_exporter",
    "Duplicacy exporter metadata",
    registry=registry,
)
EXPORTER_INFO.info({"version": VERSION, "mode": MODE})

BACKUP_LABELS = ["snapshot_id", "storage_target", "machine"]
PRUNE_LABELS = ["storage_target", "machine"]

backup_running = Gauge(
    "duplicacy_backup_running",
    "Whether a backup is currently in progress (1=running, 0=idle)",
    BACKUP_LABELS, registry=registry,
)
backup_speed_bps = Gauge(
    "duplicacy_backup_speed_bytes_per_second",
    "Current backup speed in bytes per second",
    BACKUP_LABELS, registry=registry,
)
backup_progress = Gauge(
    "duplicacy_backup_progress_ratio",
    "Backup progress from 0.0 to 1.0",
    BACKUP_LABELS, registry=registry,
)
backup_chunks_uploaded = Gauge(
    "duplicacy_backup_chunks_uploaded",
    "Chunks uploaded in the current backup run",
    BACKUP_LABELS, registry=registry,
)
backup_chunks_skipped = Gauge(
    "duplicacy_backup_chunks_skipped",
    "Chunks skipped in the current backup run",
    BACKUP_LABELS, registry=registry,
)

last_success_ts = Gauge(
    "duplicacy_backup_last_success_timestamp_seconds",
    "Unix timestamp of the last successful backup completion",
    BACKUP_LABELS, registry=registry,
)
last_duration = Gauge(
    "duplicacy_backup_last_duration_seconds",
    "Duration of the last completed backup in seconds",
    BACKUP_LABELS, registry=registry,
)
last_files_total = Gauge(
    "duplicacy_backup_last_files_total",
    "Total number of files in the last backup",
    BACKUP_LABELS, registry=registry,
)
last_files_new = Gauge(
    "duplicacy_backup_last_files_new",
    "Number of new files in the last backup",
    BACKUP_LABELS, registry=registry,
)
last_bytes_uploaded = Gauge(
    "duplicacy_backup_last_bytes_uploaded",
    "Bytes uploaded in the last backup",
    BACKUP_LABELS, registry=registry,
)
last_bytes_new = Gauge(
    "duplicacy_backup_last_bytes_new",
    "New bytes (before upload/compression) in the last backup",
    BACKUP_LABELS, registry=registry,
)
last_chunks_new = Gauge(
    "duplicacy_backup_last_chunks_new",
    "New chunks in the last backup",
    BACKUP_LABELS, registry=registry,
)
last_exit_code = Gauge(
    "duplicacy_backup_last_exit_code",
    "Exit code of the last backup (0=success, 1=failure)",
    BACKUP_LABELS, registry=registry,
)
last_revision = Gauge(
    "duplicacy_backup_last_revision",
    "Revision number of the last completed backup",
    BACKUP_LABELS, registry=registry,
)
total_bytes_uploaded = Counter(
    "duplicacy_backup_bytes_uploaded_total",
    "Total bytes uploaded across all backup runs",
    BACKUP_LABELS, registry=registry,
)
last_files_size = Gauge(
    "duplicacy_backup_last_files_size_bytes",
    "Total logical size of all files in the last backup snapshot",
    BACKUP_LABELS, registry=registry,
)
last_chunks_size = Gauge(
    "duplicacy_backup_last_chunks_size_bytes",
    "Total size of chunks referenced by the last backup "
    "(compressed; NOT deduplicated across revisions)",
    BACKUP_LABELS, registry=registry,
)
last_files_skipped = Gauge(
    "duplicacy_backup_last_files_skipped",
    "Files left out of the last backup because they could not be read "
    "(duplicacy: 'N files were not included due to access errors')",
    BACKUP_LABELS, registry=registry,
)
last_directories_skipped = Gauge(
    "duplicacy_backup_last_directories_skipped",
    "Directories left out of the last backup because they could not be read",
    BACKUP_LABELS, registry=registry,
)

# --- Storage poller metrics (only populated when the poller is enabled) ----
STORAGE_LABELS = ["storage_target", "machine"]
SNAPSHOT_LABELS = ["snapshot_id", "storage_target", "machine"]

storage_total_size = Gauge(
    "duplicacy_storage_total_size_bytes",
    "Total size of all chunks in the storage as reported by `duplicacy check` "
    "(approximate; reconstructed from Duplicacy's human-readable size formatting)",
    STORAGE_LABELS, registry=registry,
)
storage_total_chunks = Gauge(
    "duplicacy_storage_total_chunks",
    "Total number of chunks in the storage as reported by `duplicacy check`",
    STORAGE_LABELS, registry=registry,
)
snapshot_revisions = Gauge(
    "duplicacy_snapshot_revisions",
    "Number of revisions for a snapshot id as reported by `duplicacy list`",
    SNAPSHOT_LABELS, registry=registry,
)
snapshot_last_revision = Gauge(
    "duplicacy_snapshot_last_revision",
    "Highest (latest) revision number for a snapshot id as reported by "
    "`duplicacy list`",
    SNAPSHOT_LABELS, registry=registry,
)
poller_last_success_ts = Gauge(
    "duplicacy_poller_last_success_timestamp_seconds",
    "Unix timestamp of the last fully successful storage poller cycle",
    registry=registry,
)
poller_errors_total = Counter(
    "duplicacy_poller_errors_total",
    "Total number of storage poller errors (missing binary, timeout, or "
    "parse failure) across all cycles",
    registry=registry,
)

prune_running = Gauge(
    "duplicacy_prune_running",
    "Whether a prune is currently in progress",
    PRUNE_LABELS, registry=registry,
)
last_prune_success_ts = Gauge(
    "duplicacy_prune_last_success_timestamp_seconds",
    "Unix timestamp of the last successful prune",
    PRUNE_LABELS, registry=registry,
)

# Diagnostics — distinguish "exporter alive but seeing no labelled backups" from
# "everything fine but idle", which otherwise look identical (empty /metrics).
exporter_last_activity_ts = Gauge(
    "duplicacy_exporter_last_activity_timestamp_seconds",
    "Unix timestamp of the last log line the exporter parsed",
    registry=registry,
)
backups_seen = Counter(
    "duplicacy_exporter_backups_seen_total",
    "Completed backups detected in the logs, including any that could not be "
    "labelled due to a missing snapshot_id/storage_target/machine",
    registry=registry,
)

# ---------------------------------------------------------------------------
# Durable metric state (persist across restarts)
# ---------------------------------------------------------------------------
#
# Maps each persisted metric's registry name (as emitted by
# ``CollectorRegistry.collect()``) to its metric object. Note that a Counter
# created with a ``_total`` suffix collects under the BASE name (prometheus_client
# strips the suffix), so e.g. ``duplicacy_backup_bytes_uploaded_total`` is keyed
# here as ``duplicacy_backup_bytes_uploaded``.
#
# Only DURABLE "last completed" values are persisted. The real-time progress
# gauges (running / speed / progress / live chunk counters) and the version Info
# are deliberately excluded: restoring a stale "running" or an old version would
# be misleading, and those settle from live data within one cycle anyway.
PERSISTED_METRICS = {
    "duplicacy_backup_last_success_timestamp_seconds": last_success_ts,
    "duplicacy_backup_last_duration_seconds": last_duration,
    "duplicacy_backup_last_files_total": last_files_total,
    "duplicacy_backup_last_files_new": last_files_new,
    "duplicacy_backup_last_bytes_uploaded": last_bytes_uploaded,
    "duplicacy_backup_last_bytes_new": last_bytes_new,
    "duplicacy_backup_last_chunks_new": last_chunks_new,
    "duplicacy_backup_last_exit_code": last_exit_code,
    "duplicacy_backup_last_revision": last_revision,
    "duplicacy_backup_last_files_size_bytes": last_files_size,
    "duplicacy_backup_last_chunks_size_bytes": last_chunks_size,
    "duplicacy_backup_last_files_skipped": last_files_skipped,
    "duplicacy_backup_last_directories_skipped": last_directories_skipped,
    "duplicacy_backup_bytes_uploaded": total_bytes_uploaded,  # Counter -> *_total
    "duplicacy_storage_total_size_bytes": storage_total_size,
    "duplicacy_storage_total_chunks": storage_total_chunks,
    "duplicacy_snapshot_revisions": snapshot_revisions,
    "duplicacy_snapshot_last_revision": snapshot_last_revision,
    "duplicacy_poller_last_success_timestamp_seconds": poller_last_success_ts,
    "duplicacy_poller_errors": poller_errors_total,  # Counter -> *_total
    "duplicacy_prune_last_success_timestamp_seconds": last_prune_success_ts,
    "duplicacy_exporter_last_activity_timestamp_seconds": exporter_last_activity_ts,
    "duplicacy_exporter_backups_seen": backups_seen,  # Counter -> *_total
}


CHECKPOINT_SCHEMA = 2


class CheckpointError(ValueError):
    """The checkpoint file is structurally invalid and must not be applied."""


class StopSignal(threading.Event):
    """A stop event that also runs registered closers when it is set.

    A worker blocked in a socket read cannot poll an event, so it registers a
    closer that shuts its socket; ``set()`` then unblocks it at once.
    """

    def __init__(self):
        super().__init__()
        self._closers = {}
        self._closers_lock = threading.Lock()

    def on_stop(self, key, closer):
        with self._closers_lock:
            self._closers[key] = closer
        if self.is_set():
            self._run(closer)

    def forget(self, key):
        with self._closers_lock:
            self._closers.pop(key, None)

    def set(self):
        super().set()
        with self._closers_lock:
            closers = list(self._closers.values())
        for closer in closers:
            self._run(closer)

    @staticmethod
    def _run(closer):
        try:
            closer()
        except Exception as exc:  # noqa: BLE001 - shutdown must go on
            logger.debug("Stop closer failed: %s", exc)


def _pause(stop: threading.Event, seconds: float):
    """Sleep up to ``seconds``, returning early once ``stop`` is set."""
    # Counted in steps, not against a clock, so a patched ``time.sleep``
    # (tests) shortens the pause the same way it shortens a plain sleep.
    left = seconds
    while left > 0 and not stop.is_set():
        step = min(0.5, left)
        time.sleep(step)
        left -= step


def _fsync_directory(directory: str):
    """Make a rename durable. Best effort: not every platform allows it."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class MetricsPersistence:
    """Snapshots durable metric values to disk and restores them on startup.

    Prometheus metrics are held only in the in-memory registry, so a restart
    drops them and HA sensors read nothing until the next backup reports
    (issue duplicacy-ha#12). This keeps the last values across restarts.

    The file is one JSON checkpoint (``schema`` 2): the metric values plus,
    when a :class:`BackupState` is attached, the Docker log cursor, the parser
    contexts and the webhook delivery history. All of it is captured under the
    state lock, so the cursor always matches the counters it produced: a
    restart replays exactly the lines whose effect was not saved.

    ``save()`` writes only when the checkpoint changed (cheap when idle) and is
    atomic and durable (temp file, ``fsync``, ``os.replace``, directory
    ``fsync``). Non-finite values are never written. An I/O failure logs one
    actionable line and is retried on the next cycle, so a transient error (a
    full disk) does not freeze the file for the rest of the process. Never
    raises.
    """

    def __init__(self, path, registry, metrics, interval=PERSIST_INTERVAL,
                 state=None, stop_event=None):
        self.path = path
        self.registry = registry
        self.metrics = metrics  # registry-name -> metric object
        self.interval = interval
        self.state = state
        self.stop_event = stop_event or threading.Event()
        self._last_serialized = None
        self._failing = False  # inside a streak of failed writes
        self._stopped = False  # ends run_forever (tests, shutdown)
        self._lock = threading.Lock()

    def snapshot(self) -> list:
        """Current durable metric values as a list of {name, labels, value}."""
        records = []
        for metric in self.registry.collect():
            if metric.name not in self.metrics:
                continue
            for sample in metric.samples:
                # ``_created`` samples are timestamps, not values -- skip them.
                if sample.name.endswith("_created"):
                    continue
                if not math.isfinite(sample.value):
                    continue
                records.append({
                    "name": metric.name,
                    "labels": dict(sample.labels),
                    "value": sample.value,
                })
        return records

    def checkpoint(self) -> dict:
        """The whole checkpoint document, captured consistently."""
        lock = self.state.lock if self.state is not None else contextlib.nullcontext()
        with lock:
            doc = {"schema": CHECKPOINT_SCHEMA, "metrics": self.snapshot()}
            if self.state is not None:
                doc.update(self.state.checkpoint_state())
        return doc

    def save(self) -> bool:
        """Atomically persist the checkpoint if it changed. Never raises."""
        try:
            serialized = json.dumps(self.checkpoint(), sort_keys=True, allow_nan=False)
            with self._lock:
                if serialized == self._last_serialized:
                    return False
                directory = os.path.dirname(os.path.abspath(self.path)) or "."
                os.makedirs(directory, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
                try:
                    with os.fdopen(fd, "w") as handle:
                        handle.write(serialized)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(tmp, self.path)
                finally:
                    if os.path.exists(tmp):
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                _fsync_directory(directory)
                self._last_serialized = serialized
            if self._failing:
                self._failing = False
                logger.info("Metric persistence recovered: %s written again", self.path)
            return True
        except (OSError, ValueError) as exc:
            if not self._failing:
                self._failing = True
                logger.warning(
                    "Cannot write metric state %s (%s); retrying every %ds. If it "
                    "keeps failing, mount a writable volume at its directory.",
                    self.path, exc, self.interval)
            return False

    @staticmethod
    def _validate(doc) -> tuple:
        """Split a loaded checkpoint into (metric records, state part).

        Accepts the legacy schema-1 file (a bare list of records). Raises
        :class:`CheckpointError` on anything structurally wrong, so a damaged
        file is ignored as a whole and never half-applied.
        """
        if isinstance(doc, list):
            return doc, None
        if not isinstance(doc, dict):
            raise CheckpointError("not a JSON object or list")
        schema = doc.get("schema")
        if isinstance(schema, bool) or not isinstance(schema, int):
            raise CheckpointError("missing or non-integer schema version")
        if schema != CHECKPOINT_SCHEMA:
            raise CheckpointError(
                f"schema {schema} is not supported (this build reads {CHECKPOINT_SCHEMA})")
        records = doc.get("metrics")
        if not isinstance(records, list):
            raise CheckpointError("'metrics' is not a list")
        return records, doc

    def restore(self) -> int:
        """Load and re-apply persisted values. Call ONCE before metrics update."""
        try:
            with open(self.path) as handle:
                doc = json.load(handle)
        except FileNotFoundError:
            logger.info("No persisted metric state at %s (first run)", self.path)
            return 0
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Ignoring unreadable metric state %s: %s", self.path, exc)
            return 0
        try:
            records, state_part = self._validate(doc)
            if self.state is not None and state_part is not None:
                # Validate the state part fully before touching any metric.
                apply_state = self.state.prepare_checkpoint_state(state_part)
            else:
                apply_state = None
        except CheckpointError as exc:
            logger.warning("Ignoring metric state %s: %s", self.path, exc)
            return 0

        restored = 0
        for record in records:
            try:
                name = record["name"]
                labels = record.get("labels") or {}
                value = float(record["value"])
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if not math.isfinite(value) or not isinstance(labels, dict):
                continue
            metric = self.metrics.get(name)
            if metric is None:
                continue
            try:
                child = metric.labels(**labels) if labels else metric
                if isinstance(metric, Counter):
                    if value <= 0:
                        continue  # nothing to restore; a fresh counter is already 0
                    child.inc(value)
                else:
                    child.set(value)
                restored += 1
            except (ValueError, TypeError) as exc:
                logger.warning("Could not restore %s%s: %s", name, labels, exc)
        if apply_state is not None:
            apply_state()
        logger.info("Restored %d persisted metric series from %s", restored, self.path)
        return restored

    def run_forever(self):
        """Background loop: persist changed state every ``interval`` seconds."""
        logger.info("Metric persistence active: %s (every %ds)",
                    self.path, self.interval)
        while not self._stopped and not self.stop_event.is_set():
            _pause(self.stop_event, self.interval)
            if self.stop_event.is_set():
                break  # the final write happens in main() after the workers stop
            self.save()


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

RE_CHUNK_LINE = re.compile(
    r"(?P<action>Uploaded|Skipped) chunk (?P<chunk_num>\d+) "
    r"size (?P<size>\d+), "
    r"(?P<speed>[\d.]+)(?P<speed_unit>[KMG]?B/s) "
    r"(?:(?P<days>\d+) days? )?(?P<eta>\d{2}:\d{2}:\d{2}) "
    r"(?P<progress>[\d.]+)%"
)

RE_STORAGE_SET = re.compile(r"Storage set to (?P<storage_url>\S+)")

# The path may contain spaces ("/mnt/My Photos"), so match lazily up to the
# fixed " at revision N completed" tail.
RE_BACKUP_END = re.compile(
    r"Backup for (?P<path>.+?) at revision (?P<revision>\d+) completed"
)

RE_STATS_FILES = re.compile(
    r"Files:\s*(?P<total>[\d,]+)\s*total,\s*(?P<total_bytes>[\d,.]+)(?P<total_unit>[KMG]?)\s*bytes;\s*"
    r"(?P<new>[\d,]+)\s*new,\s*(?P<new_bytes>[\d,.]+)(?P<new_unit>[KMG]?)\s*bytes"
)

RE_STATS_CHUNKS = re.compile(
    r"All chunks:\s*(?P<total>[\d,]+)\s*total,\s*(?P<total_bytes>[\d,.]+)(?P<total_unit>[KMG]?)\s*bytes;\s*"
    r"(?P<new>[\d,]+)\s*new,\s*(?P<new_bytes>[\d,.]+)(?P<new_unit>[KMG]?)\s*bytes,\s*"
    r"(?P<uploaded_bytes>[\d,.]+)(?P<uploaded_unit>[KMG]?)\s*bytes uploaded"
)

# Printed after the stats when a backup could not read some entries
# (LOG_WARN BACKUP_SKIPPED in duplicacy_backupmanager.go), e.g.
#   "238 files were not included due to access errors"
#   "1 file was not included due to access errors"
#   "1 directory and 1240 files were not included due to access errors"
# The backup still exits 0, so this line is the only sign of the gap.
RE_BACKUP_SKIPPED = re.compile(
    r"(?:(?P<dirs>\d+) director(?:y|ies)(?: and )?)?"
    r"(?:(?P<files>\d+) files?)? (?:was|were) not included due to access errors"
)

# Duplicacy's PrettyTime prints "HH:MM:SS", "1 day HH:MM:SS" or
# "N days HH:MM:SS"; the older "D:HH:MM:SS" form is still accepted.
RE_STATS_TIME = re.compile(
    r"Total running time:\s*(?:(?P<days>\d+)(?::|\s+days?\s+))?"
    r"(?P<hours>\d{2}):(?P<minutes>\d{2}):(?P<seconds>\d{2})"
)

# Section headers from dual-executor.sh:
#   "--- Backup -> Primary (appdata) ---"
#   "--- Backup -> Secondary (appdataC) ---"
#   "--- Prune Primary ---"
#   "--- Prune Secondary ---"
# Legacy: "--- Backup Output ---", "--- Prune Output ---"
RE_SECTION_HEADER = re.compile(
    r"^---\s*(?P<type>Backup|Prune)\s*"
    r"(?:->\s*)?(?P<direction>Primary|Secondary|Output)"
    r"(?:\s*\((?P<storage>[\w-]+)\))?\s*---$"
)

# Structured metadata marker (from enhanced dual-executor.sh):
#   "DUPLICACY_META snapshot_id=appdata direction=primary"
RE_META_LINE = re.compile(r"^DUPLICACY_META\s+(?P<kvpairs>.+)$")

_PRUNE_COMPLETION_PATTERNS = [
    "all fossil collections have been removed",
    "no snapshot to delete",
    "prune completed",
    "nothing to prune",
]


# Docker's RFC3339Nano prefix: up to 9 fractional digits (trailing zeros are
# trimmed) and a ``Z`` or numeric offset. Python 3.10's ``fromisoformat`` accepts
# neither nanoseconds nor ``Z``, so the prefix is parsed by hand.
RE_DOCKER_TS = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})T(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?(?P<tz>Z|[+-]\d{2}:\d{2})$"
)


def _parse_docker_timestamp_ns(line: str) -> tuple[int, str]:
    """Like :func:`_parse_docker_timestamp`, but returns integer nanoseconds.

    Integer nanoseconds keep Docker's full precision, so two lines logged in the
    same microsecond still sort and compare exactly (a float cannot).
    Returns (0, original_line) when the line has no timestamp prefix.
    """
    if len(line) < 20 or line[4] != '-':
        return 0, line
    space = line.find(' ')
    if space < 0:
        return 0, line
    m = RE_DOCKER_TS.match(line[:space])
    if not m:
        return 0, line
    tz = m.group("tz")
    try:
        dt = datetime.fromisoformat(
            f"{m.group('date')}T{m.group('time')}{'+00:00' if tz == 'Z' else tz}")
    except ValueError:
        return 0, line
    frac = (m.group("frac") or "").ljust(9, "0")
    return int(dt.timestamp()) * 1_000_000_000 + int(frac), line[space + 1:]


def _parse_docker_timestamp(line: str) -> tuple[float, str]:
    """Parse RFC3339Nano timestamp prefix from Docker log lines (timestamps=true).

    Returns (unix_ts, stripped_line). If no timestamp found, returns (0, original_line).
    Docker format: ``2006-01-02T15:04:05.999999999Z <log content>``
    """
    ts_ns, rest = _parse_docker_timestamp_ns(line)
    if not ts_ns:
        return 0.0, line
    return ts_ns / 1_000_000_000, rest


def _parse_size(value_str: str, unit: str) -> float:
    value = float(value_str.replace(",", ""))
    multipliers = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
    return value * multipliers.get(unit, 1)


def _parse_speed(speed_str: str, unit: str) -> float:
    speed = float(speed_str)
    multipliers = {"B/s": 1, "KB/s": 1024, "MB/s": 1024 ** 2, "GB/s": 1024 ** 3}
    return speed * multipliers.get(unit, 1)


def _parse_duration(days: str, hours: str, minutes: str, seconds: str) -> float:
    d = int(days) if days else 0
    return d * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds)


# ---------------------------------------------------------------------------
# Backup state tracker
# ---------------------------------------------------------------------------

# Optional structured run id at the start of a line, e.g. a wrapper that pipes
# each duplicacy process through ``sed "s/^/[run:$RUN_ID] /"``. Lines that carry
# one are parsed in their own context, so two backups that write to one log at
# the same time never mix their revision, stats or skip counts. Untagged lines
# share the default context, which behaves exactly as before.
RE_RUN_TAG = re.compile(r"^\[run[:=](?P<run>[A-Za-z0-9_.:@/-]{1,128})\]\s*")
# Upper bound on live run contexts; the least recently used finished one goes.
MAX_RUN_CONTEXTS = 64
# Upper bound on line hashes kept for the newest Docker timestamp.
MAX_CURSOR_SEEN = 1024
_META_RUN_KEYS = ("run_id", "run")


class RunContext:
    """Parser state for one backup/prune stream (one run id, or the default).

    ``completed_labels`` freezes the labels of the backup whose completion line
    was seen last. Duplicacy prints the statistics and the "not included" line
    AFTER the completion line, so they are attributed to that backup even when
    another section has started in between.
    """

    FIELDS = ("machine", "snapshot", "storage_target", "in_backup", "in_prune",
              "uploaded", "skipped", "completed_labels")

    def __init__(self, run_id: str = "", machine: str = "", snapshot: str = ""):
        self.run_id = run_id
        self.machine = machine
        self.snapshot = snapshot
        self.storage_target = ""
        self.in_backup = False
        self.in_prune = False
        self.uploaded = 0
        self.skipped = 0
        self.completed_labels = None  # tuple | None
        self.last_used = 0

    def backup_labels(self) -> tuple | None:
        if not self.snapshot or not self.storage_target or not self.machine:
            return None
        return (self.snapshot, self.storage_target, self.machine)

    def prune_labels(self) -> tuple | None:
        if not self.storage_target or not self.machine:
            return None
        return (self.storage_target, self.machine)

    def summary_labels(self) -> tuple | None:
        """Labels for post-completion lines (stats, skipped entries)."""
        return self.completed_labels or self.backup_labels()

    def to_dict(self) -> dict:
        data = {name: getattr(self, name) for name in self.FIELDS}
        data["completed_labels"] = (
            list(self.completed_labels) if self.completed_labels else None)
        data["run_id"] = self.run_id
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "RunContext":
        """Rebuild a context from :meth:`to_dict`. Raises on a malformed record."""
        if not isinstance(data, dict):
            raise ValueError("context is not an object")
        ctx = cls(str(data.get("run_id", "")))
        for name in ("machine", "snapshot", "storage_target"):
            value = data.get(name, "")
            if not isinstance(value, str):
                raise ValueError(f"context field {name} is not a string")
            setattr(ctx, name, value)
        for name in ("in_backup", "in_prune"):
            value = data.get(name, False)
            if not isinstance(value, bool):
                raise ValueError(f"context field {name} is not a boolean")
            setattr(ctx, name, value)
        for name in ("uploaded", "skipped"):
            value = data.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"context field {name} is not a count")
            setattr(ctx, name, value)
        labels = data.get("completed_labels")
        if labels is not None:
            if (not isinstance(labels, list) or len(labels) != len(BACKUP_LABELS)
                    or not all(isinstance(v, str) and v for v in labels)):
                raise ValueError("context completed_labels is malformed")
            ctx.completed_labels = tuple(labels)
        return ctx


def _default_context_property(field):
    def getter(self):
        return getattr(self.contexts[""], field)

    def setter(self, value):
        setattr(self.contexts[""], field, value)

    return property(getter, setter)


class BackupState:
    """Tracks backup/prune state across log lines with correct label resolution.

    Labels are only emitted after BOTH the section header (snapshot_id) AND
    the "Storage set to" line (storage_target) have been parsed, preventing
    the label-drift problem where stale values from previous sections leaked
    into new metric series.

    State is kept per run context (see :data:`RE_RUN_TAG`): untagged lines use
    the default context, and each ``[run:<id>]`` gets its own. The attributes
    ``current_snapshot``, ``current_storage_target``, ``in_backup`` and so on
    read and write the default context.
    """

    machine = _default_context_property("machine")
    current_snapshot = _default_context_property("snapshot")
    current_storage_target = _default_context_property("storage_target")
    in_backup = _default_context_property("in_backup")
    in_prune = _default_context_property("in_prune")
    uploaded_count = _default_context_property("uploaded")
    skipped_count = _default_context_property("skipped")

    def __init__(self):
        self.lock = threading.RLock()
        self.contexts = {"": RunContext("", MACHINE_NAME, SNAPSHOT_ID)}
        self._use_seq = 0
        self._log_time = 0.0
        # Docker log cursor: the newest line timestamp parsed (integer ns) and
        # the hashes of the lines parsed at exactly that timestamp.
        self.cursor_ns = 0
        self.cursor_seen = set()
        # Webhook delivery history per backup series:
        # "\x1f"-joined labels -> {"end": newest applied end_time, "keys": [...]}
        self.webhook_history = {}

    # -- webhook idempotency -------------------------------------------------

    @staticmethod
    def _series_key(labels: tuple) -> str:
        return "\x1f".join(labels)

    def webhook_verdict(self, labels: tuple, event_key: str, end_time: float) -> str:
        """``ok``, ``duplicate`` or ``stale`` for a report. Hold ``self.lock``."""
        entry = self.webhook_history.get(self._series_key(labels))
        if entry is None:
            return "ok"
        if event_key in entry["keys"]:
            return "duplicate"
        if end_time and end_time < entry["end"]:
            return "stale"
        return "ok"

    def webhook_record(self, labels: tuple, event_key: str, end_time: float):
        """Remember an applied report. Hold ``self.lock``."""
        key = self._series_key(labels)
        entry = self.webhook_history.pop(key, None) or {"end": 0, "keys": []}
        entry["end"] = max(entry["end"], end_time or 0)
        entry["keys"] = (entry["keys"] + [event_key])[-WEBHOOK_DEDUP_KEYS:]
        self.webhook_history[key] = entry  # re-insert: most recent last
        while len(self.webhook_history) > MAX_WEBHOOK_SERIES:
            self.webhook_history.pop(next(iter(self.webhook_history)))

    # -- Docker cursor -------------------------------------------------------

    def process_docker_line(self, raw_line: str) -> bool:
        """Parse one timestamped Docker log line unless it was already parsed.

        Lines older than the cursor are dropped; a line at exactly the cursor
        timestamp is dropped when its hash was seen. This makes a reconnect that
        overlaps already-read log idempotent. Returns True if the line was used.
        """
        ts_ns, line = _parse_docker_timestamp_ns(raw_line)
        with self.lock:
            if ts_ns:
                digest = hashlib.blake2b(line.encode("utf-8", "replace"),
                                         digest_size=8).hexdigest()
                if ts_ns < self.cursor_ns:
                    return False
                if ts_ns == self.cursor_ns and digest in self.cursor_seen:
                    return False
            self.process_line(line, log_time=ts_ns / 1_000_000_000 if ts_ns else 0.0)
            if ts_ns:
                if ts_ns > self.cursor_ns:
                    self.cursor_ns = ts_ns
                    self.cursor_seen = {digest}
                elif len(self.cursor_seen) < MAX_CURSOR_SEEN:
                    self.cursor_seen.add(digest)
            return True

    # -- checkpoint ----------------------------------------------------------

    def checkpoint_state(self) -> dict:
        """Parser state for the checkpoint. Call with ``self.lock`` held."""
        return {
            "cursor": {"docker_ns": self.cursor_ns,
                       "seen": sorted(self.cursor_seen)},
            "contexts": [ctx.to_dict() for ctx in self.contexts.values()],
            "webhook": [
                {"series": key.split("\x1f"), "end": entry["end"],
                 "keys": list(entry["keys"])}
                for key, entry in self.webhook_history.items()
            ],
        }

    def prepare_checkpoint_state(self, doc: dict):
        """Validate the state part of a checkpoint; return a function applying it.

        Raises :class:`CheckpointError` when it is malformed, before anything
        changes. Missing parts (an older checkpoint) are left at their defaults.
        """
        cursor_ns, seen = 0, set()
        cursor = doc.get("cursor")
        if cursor is not None:
            if not isinstance(cursor, dict):
                raise CheckpointError("'cursor' is not an object")
            cursor_ns = cursor.get("docker_ns", 0)
            if isinstance(cursor_ns, bool) or not isinstance(cursor_ns, int) or cursor_ns < 0:
                raise CheckpointError("'cursor.docker_ns' is not a non-negative integer")
            raw_seen = cursor.get("seen", [])
            if (not isinstance(raw_seen, list) or len(raw_seen) > MAX_CURSOR_SEEN
                    or not all(isinstance(h, str) for h in raw_seen)):
                raise CheckpointError("'cursor.seen' is malformed")
            seen = set(raw_seen)
        contexts = None
        raw_contexts = doc.get("contexts")
        if raw_contexts is not None:
            if not isinstance(raw_contexts, list) or len(raw_contexts) > MAX_RUN_CONTEXTS + 1:
                raise CheckpointError("'contexts' is malformed")
            contexts = {}
            try:
                for raw in raw_contexts:
                    ctx = RunContext.from_dict(raw)
                    contexts[ctx.run_id] = ctx
            except ValueError as exc:
                raise CheckpointError(str(exc)) from exc
            for ctx in contexts.values():
                # The environment wins over a saved label: a MACHINE_NAME or
                # SNAPSHOT_ID set since the last run must take effect.
                if MACHINE_NAME:
                    ctx.machine = MACHINE_NAME
                if SNAPSHOT_ID and not ctx.snapshot:
                    ctx.snapshot = SNAPSHOT_ID
            contexts.setdefault("", RunContext("", MACHINE_NAME, SNAPSHOT_ID))

        history = None
        raw_history = doc.get("webhook")
        if raw_history is not None:
            if not isinstance(raw_history, list) or len(raw_history) > MAX_WEBHOOK_SERIES:
                raise CheckpointError("'webhook' is malformed")
            history = {}
            for item in raw_history:
                if not isinstance(item, dict):
                    raise CheckpointError("'webhook' entry is not an object")
                series, end, keys = item.get("series"), item.get("end"), item.get("keys")
                if (not isinstance(series, list) or len(series) != len(BACKUP_LABELS)
                        or not all(isinstance(v, str) for v in series)):
                    raise CheckpointError("'webhook' series is malformed")
                if (isinstance(end, bool) or not isinstance(end, (int, float))
                        or not math.isfinite(end) or end < 0):
                    raise CheckpointError("'webhook' end is not a finite time")
                if (not isinstance(keys, list) or len(keys) > WEBHOOK_DEDUP_KEYS
                        or not all(isinstance(k, str) for k in keys)):
                    raise CheckpointError("'webhook' keys are malformed")
                history[self._series_key(tuple(series))] = {"end": end, "keys": list(keys)}

        def apply():
            with self.lock:
                if history is not None:
                    self.webhook_history = history
                self.cursor_ns = cursor_ns
                self.cursor_seen = seen
                if contexts is not None:
                    self.contexts = contexts
            if cursor_ns:
                logger.info("Restored Docker log cursor %d ns", cursor_ns)

        return apply

    # -- context bookkeeping -------------------------------------------------

    def _context(self, run_id: str) -> RunContext:
        self._use_seq += 1
        ctx = self.contexts.get(run_id)
        if ctx is None:
            ctx = RunContext(run_id, MACHINE_NAME, SNAPSHOT_ID)
            self.contexts[run_id] = ctx
            self._evict_contexts()
        ctx.last_used = self._use_seq
        return ctx

    def _evict_contexts(self):
        while len(self.contexts) > MAX_RUN_CONTEXTS:
            candidates = [c for c in self.contexts.values() if c.run_id]
            idle = [c for c in candidates if not c.in_backup and not c.in_prune]
            victim = min(idle or candidates, key=lambda c: c.last_used)
            logger.debug("Dropping run context %s (limit %d)",
                         victim.run_id, MAX_RUN_CONTEXTS)
            del self.contexts[victim.run_id]

    # -- legacy helpers (default context unless one is given) ----------------

    def _backup_labels(self, ctx: RunContext | None = None) -> tuple | None:
        return (ctx or self.contexts[""]).backup_labels()

    def _prune_labels(self, ctx: RunContext | None = None) -> tuple | None:
        return (ctx or self.contexts[""]).prune_labels()

    def _end_active_backup(self, ctx: RunContext | None = None):
        """End backup on section transition (interleaved logs from concurrent runs)."""
        ctx = ctx or self.contexts[""]
        if ctx.in_backup:
            bl = ctx.backup_labels()
            if bl:
                logger.warning("Closing active backup %s -> %s (new section arrived before completion)",
                               bl[0], bl[1])
                backup_running.labels(*bl).set(0)
                backup_speed_bps.labels(*bl).set(0)
                backup_progress.labels(*bl).set(0)
        ctx.in_backup = False

    def _end_active_prune(self, ctx: RunContext | None = None):
        """End prune section on transition (sets running=0 but not success ts)."""
        ctx = ctx or self.contexts[""]
        if ctx.in_prune:
            pl = ctx.prune_labels()
            if pl:
                prune_running.labels(*pl).set(0)
        ctx.in_prune = False

    # -- line processing -----------------------------------------------------

    def process_line(self, line: str, log_time: float = 0.0):
        line = line.strip()
        if not line:
            return
        with self.lock:
            self._log_time = log_time or time.time()
            exporter_last_activity_ts.set(self._log_time)
            run_id = ""
            tag = RE_RUN_TAG.match(line)
            if tag:
                run_id = tag.group("run")
                line = line[tag.end():]
                if not line:
                    return
            self._process_line_inner(line, run_id)

    def _process_line_inner(self, line: str, run_id: str = ""):
        # --- Structured metadata marker (may name its own run context) ---
        m = RE_META_LINE.match(line)
        if m:
            pairs = {}
            for kv in m.group("kvpairs").split():
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    pairs[k] = v
            for key in _META_RUN_KEYS:
                if pairs.get(key):
                    run_id = pairs[key]
                    break
            ctx = self._context(run_id)
            if "snapshot_id" in pairs:
                ctx.snapshot = pairs["snapshot_id"]
            if "storage_target" in pairs:
                ctx.storage_target = pairs["storage_target"]
            if "machine" in pairs:
                ctx.machine = pairs["machine"]
            logger.debug("META[%s]: snapshot=%s target=%s",
                         run_id, ctx.snapshot, ctx.storage_target)
            return

        ctx = self._context(run_id)

        # --- Section headers ---
        header = RE_SECTION_HEADER.match(line)
        if header:
            sec_type = header.group("type").lower()
            direction = header.group("direction").lower()
            storage_name = header.group("storage") or ""

            if sec_type == "backup":
                self._end_active_backup(ctx)
                self._end_active_prune(ctx)

                ctx.in_backup = True
                ctx.in_prune = False
                ctx.uploaded = 0
                ctx.skipped = 0
                ctx.storage_target = ""

                if storage_name:
                    if direction == "secondary" and storage_name.endswith("C"):
                        ctx.snapshot = storage_name[:-1]
                    else:
                        ctx.snapshot = storage_name

                logger.info("Backup section: %s (%s) snapshot=%s",
                            direction, storage_name, ctx.snapshot)

            elif sec_type == "prune":
                self._end_active_backup(ctx)
                self._end_active_prune(ctx)

                ctx.in_prune = True
                ctx.storage_target = ""

                logger.info("Prune section: %s", direction)
            return

        # --- Storage URL (resolves storage_target, enables metric creation) ---
        m = RE_STORAGE_SET.search(line)
        if m:
            raw_url = m.group("storage_url")
            ctx.storage_target = _extract_storage_target(raw_url)

            if ctx.in_backup:
                bl = ctx.backup_labels()
                if bl:
                    backup_running.labels(*bl).set(1)
                    backup_progress.labels(*bl).set(0)
                    backup_speed_bps.labels(*bl).set(0)
                    backup_chunks_uploaded.labels(*bl).set(0)
                    backup_chunks_skipped.labels(*bl).set(0)
            elif ctx.in_prune:
                pl = ctx.prune_labels()
                if pl:
                    prune_running.labels(*pl).set(1)

            logger.debug("Storage target: %s (from %s)",
                         ctx.storage_target, raw_url)
            return

        # --- Chunk upload/skip (real-time progress) ---
        m = RE_CHUNK_LINE.search(line)
        if m and ctx.in_backup:
            bl = ctx.backup_labels()
            if not bl:
                return

            if m.group("action") == "Uploaded":
                ctx.uploaded += 1
                backup_chunks_uploaded.labels(*bl).set(ctx.uploaded)
            else:
                ctx.skipped += 1
                backup_chunks_skipped.labels(*bl).set(ctx.skipped)

            backup_speed_bps.labels(*bl).set(
                _parse_speed(m.group("speed"), m.group("speed_unit"))
            )
            backup_progress.labels(*bl).set(
                float(m.group("progress")) / 100.0
            )
            return

        # --- Backup completed ---
        m = RE_BACKUP_END.search(line)
        if m:
            backups_seen.inc()
            bl = ctx.backup_labels()
            if not bl:
                logger.warning(
                    "Backup completed but could not be labelled "
                    "(snapshot_id=%r storage_target=%r machine=%r) - metrics dropped. "
                    "Set SNAPSHOT_ID and MACHINE_NAME, or emit DUPLICACY_META / "
                    "section headers.",
                    ctx.snapshot, ctx.storage_target, ctx.machine,
                )
                return
            revision = int(m.group("revision"))
            backup_running.labels(*bl).set(0)
            backup_progress.labels(*bl).set(1.0)
            backup_speed_bps.labels(*bl).set(0)
            last_success_ts.labels(*bl).set(self._log_time)
            last_exit_code.labels(*bl).set(0)
            last_revision.labels(*bl).set(revision)
            # The "not included" line, if any, comes after this one; a backup
            # without it skipped nothing.
            last_files_skipped.labels(*bl).set(0)
            last_directories_skipped.labels(*bl).set(0)
            ctx.in_backup = False
            ctx.completed_labels = bl
            logger.info("Backup completed: %s -> %s rev %d", bl[0], bl[1], revision)
            return

        # --- Entries left out (follows the completion line and the stats) ---
        m = RE_BACKUP_SKIPPED.search(line)
        if m and (m.group("files") or m.group("dirs")):
            bl = ctx.summary_labels()
            if not bl:
                return
            files = int(m.group("files") or 0)
            dirs = int(m.group("dirs") or 0)
            last_files_skipped.labels(*bl).set(files)
            last_directories_skipped.labels(*bl).set(dirs)
            logger.warning("Backup %s -> %s left out %d files and %d directories "
                           "(access errors)", bl[0], bl[1], files, dirs)
            return

        # --- BACKUP_STATS Files ---
        m = RE_STATS_FILES.search(line)
        if m:
            bl = ctx.summary_labels()
            if not bl:
                return
            last_files_total.labels(*bl).set(int(m.group("total").replace(",", "")))
            last_files_new.labels(*bl).set(int(m.group("new").replace(",", "")))
            last_bytes_new.labels(*bl).set(
                _parse_size(m.group("new_bytes"), m.group("new_unit"))
            )
            return

        # --- BACKUP_STATS All chunks ---
        m = RE_STATS_CHUNKS.search(line)
        if m:
            bl = ctx.summary_labels()
            if not bl:
                return
            uploaded = _parse_size(m.group("uploaded_bytes"), m.group("uploaded_unit"))
            last_bytes_uploaded.labels(*bl).set(uploaded)
            last_chunks_new.labels(*bl).set(int(m.group("new").replace(",", "")))
            total_bytes_uploaded.labels(*bl).inc(uploaded)
            return

        # --- BACKUP_STATS Total running time ---
        m = RE_STATS_TIME.search(line)
        if m:
            bl = ctx.summary_labels()
            if not bl:
                return
            last_duration.labels(*bl).set(
                _parse_duration(m.group("days"), m.group("hours"),
                                m.group("minutes"), m.group("seconds"))
            )
            return

        # --- Backup failure ---
        if ctx.in_backup and ("Backup failed" in line or "backup failed" in line):
            bl = ctx.backup_labels()
            if bl:
                backup_running.labels(*bl).set(0)
                backup_speed_bps.labels(*bl).set(0)
                last_exit_code.labels(*bl).set(1)
            ctx.in_backup = False
            logger.warning("Backup failure detected")
            return

        # --- Prune completion ---
        if ctx.in_prune:
            lower = line.lower()
            if any(p in lower for p in _PRUNE_COMPLETION_PATTERNS):
                pl = ctx.prune_labels()
                if pl:
                    prune_running.labels(*pl).set(0)
                    last_prune_success_ts.labels(*pl).set(self._log_time)
                ctx.in_prune = False
                logger.info("Prune completed: %s", pl)
                return

        # --- Notification line (machine/snapshot, informational fallback) ---
        if "\u2014" in line and "*" in line:
            self._end_active_prune(ctx)

            machine_match = re.search(r"\*(.+?)\*", line)
            snapshot_match = re.search(r"_(.+?)_", line.split("\u2014", 1)[-1])
            if machine_match and not MACHINE_NAME:
                ctx.machine = machine_match.group(1)
            if snapshot_match and not ctx.in_backup:
                ctx.snapshot = snapshot_match.group(1)
            logger.debug("Notification: machine=%s snapshot=%s in_backup=%s",
                         ctx.machine, ctx.snapshot, ctx.in_backup)


# ---------------------------------------------------------------------------
# Webhook handler (for Duplicacy Web UI report_url)
# ---------------------------------------------------------------------------

# Largest webhook body accepted; a Web UI report is under 2 KB.
WEBHOOK_MAX_BODY = 1024 * 1024
# Delivery keys remembered per backup series, and series remembered in total.
WEBHOOK_DEDUP_KEYS = 32
MAX_WEBHOOK_SERIES = 1024
# An end_time further ahead of this clock than this is not trusted.
WEBHOOK_MAX_CLOCK_SKEW = 86400

_WEBHOOK_NUMBER_FIELDS = (
    "start_time", "end_time",
    "total_files", "new_files", "total_file_size", "new_file_size",
    "total_chunks", "new_chunks", "total_chunk_size", "new_chunk_size",
    "total_file_chunks", "new_file_chunks",
    "total_file_chunk_size", "new_file_chunk_size",
    "total_metadata_chunks", "new_metadata_chunks",
    "total_metadata_chunk_size", "new_metadata_chunk_size",
    "upload_chunk_size", "uploaded_chunk_size",
    "upload_file_chunk_size", "upload_metadata_chunk_size",
)
_WEBHOOK_STRING_FIELDS = (
    "computer", "directory", "result", "storage", "storage_url",
    "id", "snapshot_id", "name", "repository_id",
)


class WebhookRejected(ValueError):
    """The webhook payload is invalid; nothing was changed."""


def _validate_webhook_payload(payload) -> dict:
    """Check every field the exporter reads before any metric changes.

    Returns a copy with ``None`` values dropped. Raises :class:`WebhookRejected`
    naming the first bad field.
    """
    if not isinstance(payload, dict):
        raise WebhookRejected("payload is not a JSON object")
    clean = {k: v for k, v in payload.items() if v is not None}
    for key in _WEBHOOK_NUMBER_FIELDS:
        if key not in clean:
            continue
        value = clean[key]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise WebhookRejected(f"'{key}' must be a finite non-negative number")
    for key in _WEBHOOK_STRING_FIELDS:
        if key in clean and not isinstance(clean[key], str):
            raise WebhookRejected(f"'{key}' must be a string")
    start, end = clean.get("start_time", 0), clean.get("end_time", 0)
    if start and end and end < start:
        raise WebhookRejected("'end_time' is before 'start_time'")
    return clean


class WebhookHandler:
    """Applies Duplicacy Web UI reports.

    Reports are idempotent and ordered per backup series: a retried delivery of
    the same run is dropped (so ``duplicacy_backup_bytes_uploaded_total`` is
    never counted twice), and a report whose ``end_time`` is older than the
    newest one already applied is dropped as stale. The delivery history is
    kept in the :class:`BackupState`, so it is saved in the checkpoint.
    """

    def __init__(self, state: BackupState):
        self.state = state

    @staticmethod
    def _event_key(payload: dict, start: float, end: float) -> str:
        if end:
            return f"t:{start!r}:{end!r}"
        canonical = json.dumps(payload, sort_keys=True, default=str)
        return "h:" + hashlib.blake2b(canonical.encode(), digest_size=12).hexdigest()

    def handle(self, payload) -> str:
        """Apply one report. Returns ``ok``, ``duplicate`` or ``stale``.

        Raises :class:`WebhookRejected` (and changes nothing) when invalid.
        """
        payload = _validate_webhook_payload(payload)
        logger.debug("Webhook raw payload: %s", json.dumps(payload, sort_keys=True))

        machine = payload.get("computer") or MACHINE_NAME or "unknown"
        storage = payload.get("storage") or payload.get("storage_url") or ""
        storage_target = _extract_storage_target(storage) if storage else "unknown"

        # Duplicacy Web UI's report payload has no "id" field, so the previous
        # payload.get("id", computer) collapsed every backup on one machine into a
        # single series (issue duplicacy-ha#9). Resolve a distinct per-backup id:
        # explicit id-like fields first, then the source directory (always present
        # and distinct per backup), then a machine:storage composite as last resort.
        snapshot_id = (
            payload.get("id")
            or payload.get("snapshot_id")
            or payload.get("name")
            or payload.get("repository_id")
            or _basename(payload.get("directory", ""))
            or f"{machine}:{storage_target}"
        )
        labels = (snapshot_id, storage_target, machine)

        logger.info("Webhook resolved: snapshot_id=%s storage=%s machine=%s",
                     snapshot_id, storage_target, machine)
        if "directory" not in payload:
            logger.warning(
                "Webhook payload has no 'directory' - backups to one storage "
                "cannot be told apart; got keys=%s", sorted(payload))

        result = payload.get("result", "")
        success = result.lower() == "success"

        start_time = payload.get("start_time", 0)
        end_time = payload.get("end_time", 0)
        now = time.time()
        # A report time we can order by: present, and not absurdly ahead of us.
        trusted_end = end_time if 0 < end_time <= now + WEBHOOK_MAX_CLOCK_SKEW else 0
        duration = end_time - start_time if (start_time and end_time) else 0

        # The Web UI report field is `upload_chunk_size` (no "d"); accept the
        # historical `uploaded_chunk_size` spelling too for forward/backward safety.
        uploaded = _get_first(payload, "upload_chunk_size", "uploaded_chunk_size")
        event_key = self._event_key(payload, start_time, trusted_end)

        with self.state.lock:
            verdict = self.state.webhook_verdict(labels, event_key, trusted_end)
            if verdict != "ok":
                logger.info("Webhook %s for %s (end_time=%s): ignored",
                            verdict, snapshot_id, end_time)
                return verdict

            last_exit_code.labels(*labels).set(0 if success else 1)
            if success:
                last_success_ts.labels(*labels).set(trusted_end or now)
            if start_time and end_time:
                last_duration.labels(*labels).set(duration)

            last_files_total.labels(*labels).set(payload.get("total_files", 0))
            last_files_new.labels(*labels).set(payload.get("new_files", 0))
            last_chunks_new.labels(*labels).set(payload.get("new_chunks", 0))
            last_bytes_uploaded.labels(*labels).set(uploaded)
            last_bytes_new.labels(*labels).set(payload.get("new_file_size", 0))
            last_files_size.labels(*labels).set(_get_first(payload, "total_file_size"))
            last_chunks_size.labels(*labels).set(_get_first(payload, "total_chunk_size"))
            if uploaded > 0:
                total_bytes_uploaded.labels(*labels).inc(uploaded)

            # Average speed of the finished run; 0 when nothing was uploaded,
            # when the duration is unknown, or when the run failed.
            speed = uploaded / duration if (success and duration > 0) else 0
            backup_speed_bps.labels(*labels).set(speed)
            backup_running.labels(*labels).set(0)
            # A failed run did not reach 100%.
            backup_progress.labels(*labels).set(1.0 if success else 0.0)

            self.state.webhook_record(labels, event_key, trusted_end)

        logger.info("Webhook: %s result=%s uploaded=%d duration=%ds",
                     snapshot_id, result, uploaded, duration)
        return "ok"


# ---------------------------------------------------------------------------
# Storage poller (opt-in): runs the duplicacy CLI for storage size + revisions
# ---------------------------------------------------------------------------
#
# Output formats are taken from the duplicacy source (src/duplicacy_*.go):
#   list:  "Snapshot <id> revision <n> created at 2006-01-02 15:04 ..."
#   check: "<N> snapshots and <M> revisions"
#          "Total chunk size is <PrettyNumber> in <C> chunks"
# With `-log` each line is prefixed by "<ts> <LEVEL> <LOGID> ", e.g.
#   "2025-10-15 12:49:01.234 INFO SNAPSHOT_INFO Snapshot home revision 5 ..."
# so the regexes below are unanchored (re.search) and tolerate the prefix.

RE_LIST_REVISION = re.compile(
    r"Snapshot\s+(?P<snapshot_id>\S+)\s+revision\s+(?P<revision>\d+)\s+created at"
)
RE_CHECK_TOTAL = re.compile(
    r"Total chunk size is\s+(?P<size>[\d,.]+[KMGT]?)\s+in\s+(?P<chunks>[\d,]+)\s+chunks"
)

# Duplicacy's PrettyNumber (src/duplicacy_utils.go) formats sizes irregularly:
#   >1000G -> "<n>G"; >G -> "<a>,<bbb>M"; >M -> "<a>,<bbb>K"; >K -> "<n>K"; else "<n>".
# The comma in the M/K branches separates the high group from the low three
# digits (it is NOT general thousands grouping), so we re-multiply head*1000+tail.
_SIZE_MULTIPLIERS = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}


def _parse_pretty_size(token: str) -> float:
    """Convert a Duplicacy PrettyNumber size token (e.g. "1,234M") to bytes.

    Reverses Duplicacy's lossy human formatting, so the result is approximate
    (worst case ~0.65% low due to integer truncation inside Duplicacy). Also
    tolerates plain decimal forms like "5.6G" and bare comma-grouped integers.
    """
    token = token.strip()
    unit = ""
    if token and token[-1] in "KMGT":
        unit = token[-1]
        token = token[:-1]
    if "," in token:
        head, tail = token.rsplit(",", 1)
        value = int(head.replace(",", "")) * 1000 + int(tail)
    elif "." in token:
        value = float(token)
    else:
        value = int(token)
    return value * _SIZE_MULTIPLIERS[unit]


def _parse_list_output(text: str) -> dict:
    """Parse `duplicacy list` output into {snapshot_id: (count, last_revision)}.

    ``count`` is the number of revision lines seen for that id; ``last_revision``
    is the highest revision number observed.
    """
    result: dict = {}
    for line in text.splitlines():
        m = RE_LIST_REVISION.search(line)
        if not m:
            continue
        sid = m.group("snapshot_id")
        rev = int(m.group("revision"))
        count, last = result.get(sid, (0, 0))
        result[sid] = (count + 1, max(last, rev))
    return result


def _parse_check_stats(text: str) -> tuple:
    """Parse `duplicacy check -stats` output into (total_chunks, total_bytes).

    Reads the "Total chunk size is <size> in <N> chunks" summary line. Raises
    ValueError if that line is absent (so a failed/garbled run is not silently
    recorded as zero).
    """
    for line in text.splitlines():
        m = RE_CHECK_TOTAL.search(line)
        if not m:
            continue
        total_chunks = int(m.group("chunks").replace(",", ""))
        total_bytes = _parse_pretty_size(m.group("size"))
        return total_chunks, total_bytes
    raise ValueError("no 'Total chunk size is ... in ... chunks' line in check output")


class StoragePoller:
    """Daemon that periodically queries the duplicacy CLI per configured repo.

    For each repository it runs ``duplicacy -log list`` (revision counts) and
    ``duplicacy -log check -tabular -stats`` (storage size + chunk count), then
    publishes the parsed values as Prometheus metrics. Any failure increments
    ``duplicacy_poller_errors_total`` and is logged; the loop never raises out.
    """

    def __init__(self, repositories: list, interval: int = POLLER_INTERVAL,
                 stop_event=None):
        self.repositories = repositories
        self.interval = interval
        self.machine = MACHINE_NAME or socket.gethostname()
        self.stop_event = stop_event or threading.Event()

    @staticmethod
    def _storage_preference(repo: dict) -> tuple:
        """(display label, duplicacy ``-storage`` name or None) for a repo.

        ``storage`` is both the label and the storage name passed to
        ``-storage``; ``default`` (or no ``storage``) passes no flag, which is
        what duplicacy does anyway. ``storage_name``, when present, is the
        storage name on its own and ``storage`` stays only the label; an empty
        ``storage_name`` passes no flag (the old, label-only behaviour).
        """
        label = repo.get("storage") or "default"
        if "storage_name" in repo:
            preference = repo.get("storage_name") or None
            if not repo.get("storage") and preference:
                label = preference
        else:
            preference = label if label != "default" else None
        return label, preference

    @staticmethod
    def _run(cmd: list, path: str) -> str:
        """Run one duplicacy command; raise unless it exited 0."""
        proc = subprocess.run(
            cmd, timeout=POLLER_TIMEOUT, capture_output=True, text=True, cwd=path,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise RuntimeError(
                f"{' '.join(cmd[1:3])} exited {proc.returncode}"
                + (f": {detail[-1]}" if detail else ""))
        return proc.stdout

    def _poll_repository(self, repo: dict):
        """Run list + check for one repo and set its metrics. Raises on failure.

        Nothing is published unless both commands exited 0 and parsed: a
        failed ``check`` that still printed a size line must not look fresh.
        """
        path = repo["path"]
        storage_target, preference = self._storage_preference(repo)

        list_cmd = [DUPLICACY_BIN, "-log", "list"]
        check_cmd = [DUPLICACY_BIN, "-log", "check", "-tabular", "-stats"]
        if preference:
            list_cmd += ["-storage", preference]
            check_cmd += ["-storage", preference]
        snapshot_id = repo.get("snapshot_id")
        if snapshot_id:
            list_cmd += ["-id", snapshot_id]
            check_cmd += ["-id", snapshot_id]
        else:
            list_cmd.append("-all")

        revisions = _parse_list_output(self._run(list_cmd, path))
        total_chunks, total_bytes = _parse_check_stats(self._run(check_cmd, path))

        for sid, (count, last_rev) in revisions.items():
            sl = (sid, storage_target, self.machine)
            snapshot_revisions.labels(*sl).set(count)
            snapshot_last_revision.labels(*sl).set(last_rev)
        storage_total_chunks.labels(storage_target, self.machine).set(total_chunks)
        storage_total_size.labels(storage_target, self.machine).set(total_bytes)

        logger.info(
            "Poller: %s (storage=%s) chunks=%d bytes=%d snapshots=%d",
            path, storage_target, total_chunks, total_bytes, len(revisions))

    def run_once(self):
        """Run one poll cycle over all repositories. Never raises."""
        all_ok = True
        for repo in self.repositories:
            path = repo.get("path", "<missing>")
            try:
                self._poll_repository(repo)
            except Exception as exc:  # noqa: BLE001 - poller must never crash
                all_ok = False
                poller_errors_total.inc()
                logger.warning("Poller error for %s: %s", path, exc)
        if all_ok and self.repositories:
            poller_last_success_ts.set(time.time())

    def run_forever(self):
        """Poll loop for the daemon thread. Sleeps ``interval`` between cycles."""
        logger.info("Storage poller started: %d repositor%s, interval=%ds",
                    len(self.repositories),
                    "y" if len(self.repositories) == 1 else "ies",
                    self.interval)
        while not self.stop_event.is_set():
            self.run_once()
            _pause(self.stop_event, self.interval)


# ---------------------------------------------------------------------------
# Readiness (/ready)
# ---------------------------------------------------------------------------

class Readiness:
    """What ``/ready`` reports: startup finished and each collector connected.

    ``/health`` stays a pure liveness check. ``/ready`` is 200 once ``main()``
    has finished starting and every registered collector is connected: the
    Docker log stream is open, or the log file is open. A connected collector
    that sees no lines (the nightly backup has not started) is ready; being
    idle is normal. Webhook mode has no collector to wait for.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self.initialized = False
            self.components = {}

    def set(self, name: str, ok: bool, detail: str):
        with self._lock:
            previous = self.components.get(name)
            self.components[name] = (ok, detail)
        if previous is None or previous[0] != ok:
            logger.log(logging.INFO if ok else logging.WARNING,
                       "Readiness %s: %s (%s)", name, "ready" if ok else "not ready", detail)

    def mark_initialized(self):
        with self._lock:
            self.initialized = True

    def status(self) -> tuple:
        """(ready, detail lines)."""
        with self._lock:
            lines = [] if self.initialized else ["startup: initializing"]
            ready = self.initialized
            for name in sorted(self.components):
                ok, detail = self.components[name]
                lines.append(f"{name}: {'ok' if ok else 'not ready'} ({detail})")
                ready = ready and ok
        return ready, lines


READINESS = Readiness()


# ---------------------------------------------------------------------------
# HTTP server (serves /metrics and optionally /webhook)
# ---------------------------------------------------------------------------

class MetricsHTTPHandler(BaseHTTPRequestHandler):
    webhook_handler = None

    def do_GET(self):
        if self.path == "/metrics":
            output = generate_latest(registry)
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.end_headers()
            self.wfile.write(output)
        elif self.path in ("/health", "/healthz"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK\n")
        elif self.path in ("/ready", "/readyz"):
            ready, lines = READINESS.status()
            body = ("READY\n" if ready else "NOT READY\n") + "".join(
                f"{line}\n" for line in lines)
            self._reply(200 if ready else 503, body.encode())
        else:
            self.send_response(404)
            self.end_headers()

    def _reply(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != WEBHOOK_PATH or not self.webhook_handler:
            self.send_response(404)
            self.end_headers()
            return
        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._reply(400, b"invalid Content-Length\n")
            return
        if content_length < 0 or content_length > WEBHOOK_MAX_BODY:
            self._reply(413 if content_length > 0 else 400, b"bad request size\n")
            return
        body = self.rfile.read(content_length)
        try:
            payload = json.loads(body)
            verdict = self.webhook_handler.handle(payload)
        except (json.JSONDecodeError, UnicodeDecodeError, WebhookRejected) as exc:
            logger.error("Webhook rejected: %s", exc)
            self._reply(400, f"{exc}\n".encode())
            return
        except Exception as exc:  # noqa: BLE001 - never crash the server
            logger.exception("Webhook error: %s", exc)
            self._reply(500, b"internal error\n")
            return
        # A duplicate or stale report is answered 200 too: a retry would only
        # repeat it.
        self._reply(200, b"OK\n" if verdict == "ok" else f"IGNORED {verdict}\n".encode())

    def log_message(self, format, *args):
        pass


# ---------------------------------------------------------------------------
# Log tail mode: Docker container logs
# ---------------------------------------------------------------------------

def _load_last_timestamp() -> float:
    """Read the pre-checkpoint ``TIMESTAMP_FILE`` (migration only).

    Versions before the single checkpoint kept the Docker cursor in its own
    file. It is read once, when the checkpoint has no cursor yet, and never
    written again: the cursor now lives in ``STATE_FILE`` with the counters.
    """
    try:
        with open(TIMESTAMP_FILE, "r") as f:
            value = float(f.read().strip())
    except (OSError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _docker_since(state: BackupState, now: float) -> int:
    """The ``since`` for a Docker logs request.

    With a cursor: a few seconds before it (the overlap is deduplicated by
    :meth:`BackupState.process_docker_line`), but never further back than
    ``REPLAY_HOURS``. Without one: the full ``REPLAY_HOURS`` replay.
    """
    floor = int(now) - REPLAY_HOURS * 3600
    with state.lock:
        cursor_ns = state.cursor_ns
    if not cursor_ns:
        return floor
    return max(floor, cursor_ns // 1_000_000_000 - DOCKER_RESUME_OVERLAP)


def tail_docker_logs(state: BackupState, container_name: str, stop_event=None):
    """Tail Docker container logs via the Docker Engine API over Unix socket."""
    import http.client
    import socket as _socket

    stop = stop_event if stop_event is not None else StopSignal()

    class _UnixConn(http.client.HTTPConnection):
        def __init__(self, sock_path):
            super().__init__("localhost")
            self._sock_path = sock_path

        def connect(self):
            self.sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            self.sock.connect(self._sock_path)

    def _abort(conn):
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(_socket.SHUT_RDWR)
            except OSError:
                pass

    sock_path = os.getenv("DOCKER_HOST", "/var/run/docker.sock")
    logger.info("Tailing logs from container %s via %s", container_name, sock_path)

    with state.lock:
        if not state.cursor_ns:
            legacy = _load_last_timestamp()
            if legacy > 0:
                # The old file held microseconds; everything up to the end of
                # that microsecond was already counted.
                state.cursor_ns = int(round(legacy * 1_000_000)) * 1000 + 999
                state.cursor_seen = set()
        cursor_ns = state.cursor_ns
    if cursor_ns:
        logger.info("Resuming from log cursor %d ns (skipping already-counted entries)",
                    cursor_ns)
    else:
        logger.info("Replaying logs from last %dh", REPLAY_HOURS)

    while not stop.is_set():
        conn = None
        try:
            since = _docker_since(state, time.time())
            conn = _UnixConn(sock_path)
            stop.on_stop("docker-logs", lambda c=conn: _abort(c))
            conn.request(
                "GET",
                f"/containers/{container_name}/logs"
                f"?follow=true&stdout=true&stderr=true&timestamps=true&since={since}",
            )
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read().decode(errors="replace")
                raise RuntimeError(f"Docker API {resp.status}: {body}")
            READINESS.set("log_tail", True, f"streaming container {container_name}")

            buf = b""
            while not stop.is_set():
                chunk = resp.read1(4096)
                if not chunk:
                    break
                buf += chunk

                # H10: cap buffer to prevent unbounded growth
                if len(buf) > MAX_LOG_BUFFER:
                    logger.warning("Log buffer exceeded %d bytes, discarding partial data", MAX_LOG_BUFFER)
                    buf = b""
                    continue

                while len(buf) >= 8:
                    frame_size = int.from_bytes(buf[4:8], "big")
                    total = 8 + frame_size
                    if len(buf) < total:
                        break
                    payload = buf[8:total].decode("utf-8", errors="replace")
                    buf = buf[total:]
                    for subline in payload.rstrip("\n").split("\n"):
                        if subline:
                            state.process_docker_line(subline)

            if stop.is_set():
                break
            # The stream ended (container stopped or restarted). Reconnect from
            # the cursor after a short pause instead of spinning.
            READINESS.set("log_tail", False,
                          f"log stream of {container_name} ended, reconnecting")
            _pause(stop, 1)
        except Exception as exc:
            if stop.is_set():
                break
            READINESS.set("log_tail", False, f"Docker log stream error: {exc}")
            logger.warning("Docker log tail error (will retry in 10s): %s", exc)
            _pause(stop, 10)
        finally:
            stop.forget("docker-logs")
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - best effort
                    pass
    logger.info("Docker log tailer stopped")


# ---------------------------------------------------------------------------
# Log tail mode: Log file
# ---------------------------------------------------------------------------

def tail_log_file(state: BackupState, file_path: str, stop_event=None):
    stop = stop_event if stop_event is not None else threading.Event()
    logger.info("Tailing log file: %s", file_path)
    # Where the next open starts reading. None means the end of the file: on
    # the first open we skip history. After a truncation, a rotation or a
    # missing file, everything at the path is unread, so we start at 0.
    resume_at = None
    last_stat_warning = 0.0
    pending = ""  # a line the writer has not finished yet

    def feed(chunk):
        nonlocal pending
        pending += chunk
        if pending.endswith("\n"):
            state.process_line(pending)
            pending = ""

    def flush():
        nonlocal pending
        if pending:
            state.process_line(pending)
            pending = ""

    while not stop.is_set():
        try:
            with open(file_path, "r") as f:
                READINESS.set("log_tail", True, f"tailing {file_path}")
                if resume_at is None:
                    f.seek(0, 2)
                else:
                    f.seek(resume_at)
                resume_at = None
                while True:
                    line = f.readline()
                    if line:
                        feed(line)
                        continue
                    if stop.is_set():
                        flush()
                        return
                    time.sleep(0.5)
                    try:
                        st = os.stat(file_path)
                    except FileNotFoundError:
                        reason = "disappeared"
                    except OSError as exc:
                        # The open fd still works: keep tailing, and detect
                        # again when stat works again.
                        now = time.monotonic()
                        if now - last_stat_warning >= 60:
                            last_stat_warning = now
                            logger.warning(
                                "Cannot stat %s (%s); rotation detection paused",
                                file_path, exc,
                            )
                        continue
                    else:
                        # Each check is best effort: one that fails is skipped.
                        try:
                            rotated = st.st_ino != os.fstat(f.fileno()).st_ino
                        except (AttributeError, OSError):
                            rotated = False
                        try:
                            truncated = st.st_size < f.tell()
                        except (AttributeError, OSError):
                            truncated = False
                        if rotated:
                            reason = "rotated"
                        elif truncated:
                            reason = "truncated"
                        else:
                            continue
                    if reason != "truncated":
                        # Read what was written to the old file before it
                        # was renamed or deleted.
                        for line in iter(f.readline, ""):
                            feed(line)
                    flush()
                    # Start the new content from byte 0, as `tail -F` does.
                    # logrotate copytruncate always truncates to 0, so every
                    # byte now in the file is new. A backup run that starts
                    # in the same second must keep its section header.
                    resume_at = 0
                    logger.info("Log file %s %s, reopening from the start",
                                file_path, reason)
                    break
        except FileNotFoundError:
            # Whatever appears at the path later is unread content.
            resume_at = 0
            READINESS.set("log_tail", False, f"{file_path} not found")
            logger.warning("Log file %s not found, retrying in 10s...", file_path)
            _pause(stop, 10)
        except Exception as exc:
            flush()
            READINESS.set("log_tail", False, f"cannot read {file_path}: {exc}")
            logger.warning("Log file tail error (retrying in 10s): %s", exc)
            _pause(stop, 10)
    flush()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    logger.info("Starting duplicacy-exporter v%s (mode=%s, port=%d)",
                VERSION, MODE, LISTEN_PORT)

    if MODE == "log_tail" and not MACHINE_NAME:
        logger.warning(
            "MACHINE_NAME is not set - log_tail backup metrics are dropped until a "
            "machine label resolves. Set MACHINE_NAME (and SNAPSHOT_ID for stock CLI "
            "logs that have no section headers)."
        )

    state = BackupState()
    stop = StopSignal()
    workers = []

    # Reload durable metric state BEFORE any thread updates metrics, so /metrics
    # serves the last values immediately on restart (issue duplicacy-ha#12).
    # The same checkpoint restores the Docker cursor and the parser contexts.
    persistence = None
    persist_thread = None
    if PERSIST_ENABLED:
        persistence = MetricsPersistence(
            STATE_FILE, registry, PERSISTED_METRICS, PERSIST_INTERVAL,
            state=state, stop_event=stop)
        persistence.restore()
        persistence.save()  # write initial state + surface any write error early
        # Always run the loop: a failed write is retried, never given up on.
        persist_thread = threading.Thread(target=persistence.run_forever, daemon=True)
        persist_thread.start()

    if MODE == "log_tail":
        READINESS.set("log_tail", False, "starting")
        if LOG_FILE:
            tailer = threading.Thread(
                target=tail_log_file, args=(state, LOG_FILE, stop), daemon=True
            )
        else:
            tailer = threading.Thread(
                target=tail_docker_logs,
                args=(state, DOCKER_CONTAINER_NAME, stop),
                daemon=True,
            )
        tailer.start()
        workers.append(tailer)
        logger.info("Log tailer thread started")

    if POLLER_ENABLED:
        repositories = _load_poller_repositories()
        if repositories:
            poller = StoragePoller(repositories, POLLER_INTERVAL, stop_event=stop)
            poller_thread = threading.Thread(
                target=poller.run_forever, daemon=True
            )
            poller_thread.start()
            workers.append(poller_thread)
            logger.info("Storage poller thread started")
        else:
            logger.warning(
                "POLLER_ENABLED is set but POLLER_REPOSITORIES is empty/invalid "
                "- storage poller not started")

    webhook = WebhookHandler(state)
    MetricsHTTPHandler.webhook_handler = webhook

    server = HTTPServer(("0.0.0.0", LISTEN_PORT), MetricsHTTPHandler)
    logger.info("Serving metrics on http://0.0.0.0:%d/metrics", LISTEN_PORT)
    logger.info("Webhook endpoint: http://0.0.0.0:%d%s", LISTEN_PORT, WEBHOOK_PATH)

    # Translate SIGTERM (docker stop / restart) into the same graceful path as
    # Ctrl-C so the final state snapshot is written on container shutdown.
    def _graceful_shutdown(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _graceful_shutdown)

    READINESS.mark_initialized()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        _shutdown(stop, workers, persistence, persist_thread)
        server.server_close()


def _shutdown(stop, workers, persistence, persist_thread):
    """Stop the workers first, then write the final checkpoint.

    A worker that still parsed lines after the final write would leave the
    counters and the cursor on disk behind what it counted. Each write is
    consistent anyway (it is taken under the state lock), so a worker stuck
    past ``SHUTDOWN_TIMEOUT`` (a poller inside a long ``duplicacy check``)
    only delays nothing: it is left to die with the process.
    """
    stop.set()
    for worker in workers:
        worker.join(SHUTDOWN_TIMEOUT)
        if worker.is_alive() is True:
            logger.warning("Worker %s did not stop within %.0fs",
                           getattr(worker, "name", worker), SHUTDOWN_TIMEOUT)
    if persist_thread is not None:
        persist_thread.join(SHUTDOWN_TIMEOUT)
    if persistence is not None:
        persistence.save()

if __name__ == "__main__":
    main()
