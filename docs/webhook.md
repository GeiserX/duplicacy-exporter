---
title: "Duplicacy Web UI webhook JSON payload and validation rules"
description: "Fields parsed from the Duplicacy Web UI report_url POST, snapshot_id derivation from directory, strict HTTP 400 validation, and duplicate/stale handling."
---

# Webhook payload

In `webhook` mode the exporter consumes Duplicacy **Web UI's** `report_url` POST.
That report is a single flat JSON object and is sent **only for backups** (not for
prune, copy, or check). It carries these 26 fields:

| Field | Meaning |
|-------|---------|
| `computer` | Machine name (used for the `machine` label) |
| `directory` | Source directory backed up (the per-backup differentiator → `snapshot_id`) |
| `start_time`, `end_time` | Unix timestamps; their difference is the duration |
| `result` | `"Success"` for a good run; a failed run reports another value, such as `"Failed"` or `"Error"`. Anything other than `Success` (in any case) counts as a failure. |
| `storage`, `storage_url` | Destination storage URL (used for the `storage_target` label) |
| `total_files`, `new_files` | File counts (total / new this revision) |
| `total_file_size`, `new_file_size` | Logical file bytes (total / new) |
| `total_chunks`, `new_chunks` | Chunk counts (total / new) |
| `total_chunk_size`, `new_chunk_size` | Chunk bytes after compression (total / new) |
| `total_file_chunks`, `new_file_chunks` | File-content chunk counts |
| `total_file_chunk_size`, `new_file_chunk_size` | File-content chunk bytes |
| `total_metadata_chunks`, `new_metadata_chunks` | Metadata chunk counts |
| `total_metadata_chunk_size`, `new_metadata_chunk_size` | Metadata chunk bytes |
| `upload_chunk_size` | **Bytes actually uploaded** this run (note: no "d" — `upload`, not `uploaded`) |
| `upload_file_chunk_size`, `upload_metadata_chunk_size` | Uploaded file / metadata chunk bytes |

!!! note "No id, revision, prune or storage-size field"
    The report has no `id`, `snapshot_id` or `revision` field, and none for prune runs or storage size. The
    exporter uses the last path component of `directory` as `snapshot_id`, so two backups on one machine stay
    apart unless their directories share a last component (`/a/data` and `/b/data` to the same storage share
    one series). Revision counts and storage size come from the [storage poller](storage-poller.md).
    The report also says nothing about files the backup could not read, so `duplicacy_backup_last_files_skipped`
    and `duplicacy_backup_last_directories_skipped` exist only in the log modes.

## How a report is applied

- **Checked first.** The exporter checks every field it reads before it changes any metric. A number that is
  negative, not finite or sent as a string, a text field that is not a string, or an `end_time` before
  `start_time` gets HTTP 400, and nothing changes.
- **Retries count once.** A second delivery of the same run (same `start_time` and `end_time`) is answered
  `200 IGNORED duplicate` and changes nothing, so `duplicacy_backup_bytes_uploaded_total` is never counted
  twice. A report without `end_time` is matched on its whole content instead.
- **Old reports do not overwrite new ones.** A report whose `end_time` is older than the newest one already
  applied for that backup is answered `200 IGNORED stale`.
- **Freshness is the run's end.** `duplicacy_backup_last_success_timestamp_seconds` is the report's
  `end_time`, not the moment the report arrived. When `end_time` is missing, or more than a day ahead of the
  exporter's clock, the arrival time is used.
- **A failed run** sets `duplicacy_backup_last_exit_code` to 1, keeps the last success time, and sets progress
  and speed to 0.

The delivery history is saved in `STATE_FILE`, so a retry that arrives after a restart is still recognised.
