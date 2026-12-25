---
title: "Environment variables, host mapping, and state persistence"
description: "Reference for MODE, LOG_FILE, DOCKER_CONTAINER_NAME, LISTEN_PORT, STORAGE_HOST_MAP, STATE_FILE persistence across restarts, and storage poller options."
---

# Configuration

All configuration is done through environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MODE` | `log_tail` | Collection mode: `log_tail` or `webhook` |
| `DOCKER_CONTAINER_NAME` | `duplicacy-cli-cron` | Container name to tail logs from (log_tail mode) |
| `LOG_FILE` | _(empty)_ | Path to log file; alternative to Docker socket (log_tail mode) |
| `LISTEN_PORT` | `9750` | Port for the metrics and webhook HTTP server |
| `WEBHOOK_PATH` | `/webhook` | Path for the webhook POST endpoint (webhook mode) |
| `MACHINE_NAME` | _(empty)_ | Machine name label. In `log_tail` mode it must be set (or learned from a `DUPLICACY_META` / notification line) before backup metrics are emitted. |
| `SNAPSHOT_ID` | _(empty)_ | Snapshot id for `log_tail` users whose logs have no section headers / `DUPLICACY_META` (e.g. stock `duplicacy backup`). Lets post-run summary metrics resolve. |
| `TAILSCALE_DOMAIN` | _(empty)_ | Tailscale domain suffix to strip from storage URLs (e.g. `example.ts.net`). Without it, a hostname with dots is shortened to its first label. |
| `STORAGE_HOST_MAP` | _(empty)_ | JSON object mapping hostname/IP to display name |
| `REPLAY_HOURS` | `25` | Hours of Docker log history to replay on startup |
| `TIMESTAMP_FILE` | `/data/duplicacy_exporter_last_ts` | Legacy Docker log cursor from versions before the single checkpoint. It is read once, to seed the cursor when `STATE_FILE` has none, and never written again: the cursor now lives in `STATE_FILE`. |
| `DOCKER_RESUME_OVERLAP` | `5` | Seconds before the saved Docker log cursor to ask for on a reconnect. Lines already parsed in the overlap are dropped, so none is lost or counted twice. |
| `MAX_LOG_BUFFER` | `1048576` | Maximum Docker log buffer size in bytes before discarding partial data (1 MB) |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `PERSIST_ENABLED` | `true` | Save the last completed backup/storage/prune values to disk and reload them on startup, so metrics survive a restart (see [Persistence](#persistence-across-restarts)). Set to `false` to opt out. |
| `STATE_FILE` | `/data/duplicacy_exporter_state.json` | Where the durable metric state is stored. Mount a volume at its directory so state survives container re-creation, not just restarts. |
| `PERSIST_INTERVAL` | `15` | Seconds between state snapshots. A snapshot is only written when a value actually changed. |
| `SHUTDOWN_TIMEOUT` | `5` | Seconds shutdown waits for each worker thread to stop before the final state write. |
| `POLLER_ENABLED` | `false` | Enable the optional [storage poller](storage-poller.md). Truthy values: `1`, `true`, `yes`. Off by default. |
| `POLLER_INTERVAL` | `86400` | Seconds between storage poller cycles (default 24h) |
| `POLLER_REPOSITORIES` | _(empty)_ | JSON list of repositories to poll. Each item: `{"path": "...", "storage": "...", "storage_name": "...", "snapshot_id": "..."}` (`path` required; `storage` defaults to `default`; the others optional). See [Which storage is polled](storage-poller.md#which-storage-is-polled). |
| `DUPLICACY_BIN` | `duplicacy` | Path to the duplicacy CLI binary used by the poller |
| `POLLER_TIMEOUT` | `1800` | Per-command timeout in seconds for `duplicacy list` / `check` |

## Storage host mapping example

Map raw IPs or hostnames to friendly names:

```bash
STORAGE_HOST_MAP='{"192.168.1.10":"nas","10.0.0.5":"offsite"}'
```

## Persistence across restarts

Prometheus metrics live only in memory, so without persistence a restart wipes
them: in `webhook` mode the values stay gone until the *next* backup reports,
which can leave Home Assistant sensors `unavailable`/`unknown` for hours.

Persistence is **on by default**. The last completed backup, storage-poller and
prune values are snapshotted to `STATE_FILE` (default `/data/duplicacy_exporter_state.json`)
and reloaded on startup, so `/metrics` re-serves them immediately. Only durable
"last completed" values are persisted — the real-time progress gauges
(`*_running`, `*_speed_*`, `*_progress_*`, live chunk counts) are not, since they
reflect an in-flight backup and settle from live data within one cycle.

Mount a volume at the state file's directory so it also survives container
**re-creation** (image upgrades), not just a `docker restart`:

```yaml
    volumes:
      - duplicacy-exporter-data:/data   # or a bind mount, e.g. /mnt/user/appdata/duplicacy-exporter:/data
```

The state file is one JSON checkpoint with a schema version. Besides the metric
values it holds the Docker log cursor (the timestamp of the newest parsed line),
the parser's open runs and the recent webhook deliveries. All of it is captured
at one instant, so after a restart the exporter replays exactly the log lines
whose effect was not saved: no counter is lost or counted twice. Each write goes
to a temporary file, is flushed to disk and then renamed over the old file, so a
crash never leaves a half-written file. A file with an unknown schema or a
damaged structure is ignored as a whole, never half-applied; the older format
(a bare list of values) still loads. Values that are not finite numbers are
never written or restored.

On `docker stop` the exporter stops its tailer and poller threads first and
then writes the checkpoint a last time.

If the directory is not writable the exporter logs one warning and continues
without persistence (metrics still work, they just won't survive a restart).
