---
title: "Enable the optional storage poller for size and revisions"
description: "Run duplicacy list and check on a schedule to export approximate storage size, chunk counts, and snapshot revisions, with per-storage targeting options."
---

# Storage poller

The Web UI webhook cannot carry storage size or revision counts. The optional
storage poller, off by default, fills that gap by running the duplicacy CLI on a
schedule:

- `duplicacy -log list -all` → revision count and latest revision per snapshot id
- `duplicacy -log check -tabular -stats` → total chunk count and total storage size

Both commands get `-storage <name>` when the repository names a storage (see below), and `-id <snapshot_id>`
instead of `-all` when it names a snapshot id. A command that exits non-zero counts as an error
(`duplicacy_poller_errors_total`), publishes nothing and does not advance
`duplicacy_poller_last_success_timestamp_seconds`, even when its output still has a size line.

Enable it with `POLLER_ENABLED=true` and a `POLLER_REPOSITORIES` JSON list:

```yaml
environment:
  - POLLER_ENABLED=true
  - POLLER_INTERVAL=86400          # once a day
  - POLLER_REPOSITORIES=[{"path":"/repos/photos","storage":"offsite","snapshot_id":"photos"}]
volumes:
  - /srv/duplicacy/photos:/repos/photos   # an initialised duplicacy repository
```

!!! warning "Security and cost"
    The poller runs the `duplicacy` binary against your storage. It needs the binary (bundled in the image),
    the storage credentials and an initialised repository inside the exporter container: mount the
    repository's `.duplicacy` directory or pass the credentials in the environment. That is why it is off by
    default. `duplicacy check` lists every chunk, which is slow and can cost money on remote storage, so keep
    `POLLER_INTERVAL` large. The exporter works without the poller; the bundled binary only enables it.

## Which storage is polled

Each repository item takes:

| Key | Meaning |
|-----|---------|
| `path` | The initialised repository directory (required) |
| `storage` | The `storage_target` label, and the storage name passed as `-storage`. `default`, or no `storage`, passes no flag. |
| `storage_name` | Optional. The storage name for `-storage` when it differs from the label; `storage` then stays only the label. An empty `storage_name` passes no flag. |
| `snapshot_id` | Optional. Poll one snapshot id instead of all of them. |

!!! note "Upgrading from 0.7.0 or older"
    Older versions never passed `-storage`, so they always polled the repository's default storage whatever
    `storage` said. If you used `storage` only as a display label for the default storage, add
    `"storage_name": ""` to keep that behaviour.

## What lives where

| You want… | Use |
|-----------|-----|
| Per-run speed, progress, files, uploaded bytes | `log_tail` or `webhook` |
| Storage size + revision counts | poller (not in the webhook) |
| Prune completion tracking | `log_tail` (not in the webhook, not in the poller) |

The storage-size value is **approximate**: Duplicacy's `check` prints sizes in a
lossy human format (e.g. `5,120M`), which the exporter converts back to bytes.
