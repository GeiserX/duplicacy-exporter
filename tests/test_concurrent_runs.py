"""Interleaved logs from concurrent backups must not cross-attribute metrics."""

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import duplicacy_exporter as dx  # noqa: E402
from duplicacy_exporter import (  # noqa: E402
    BackupState,
    RunContext,
    backup_chunks_uploaded,
    last_bytes_uploaded,
    last_directories_skipped,
    last_duration,
    last_files_skipped,
    last_files_total,
    last_revision,
    registry,
)

M = "interleave-host"


def _val(metric, labels):
    return metric.labels(*labels)._value.get()


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_two_tagged_runs_interleaved_keep_their_own_numbers():
    state = BackupState()
    a, b = ("photos", "nas-a", M), ("music", "nas-b", M)
    lines = [
        "[run:a] DUPLICACY_META snapshot_id=photos",
        "[run:b] DUPLICACY_META snapshot_id=music",
        "[run:a] --- Backup -> Primary (photos) ---",
        "[run:b] --- Backup -> Primary (music) ---",
        "[run:a] Storage set to sftp://u@nas-a.example.com/x",
        "[run:b] Storage set to sftp://u@nas-b.example.com/y",
        "[run:a] Uploaded chunk 1 size 10, 1MB/s 00:00:10 10.0%",
        "[run:b] Uploaded chunk 1 size 10, 1MB/s 00:00:10 50.0%",
        "[run:b] Uploaded chunk 2 size 10, 1MB/s 00:00:10 90.0%",
        "[run:b] Backup for /srv/music at revision 7 completed",
        "[run:a] Uploaded chunk 2 size 10, 1MB/s 00:00:10 20.0%",
        "[run:a] Uploaded chunk 3 size 10, 1MB/s 00:00:10 30.0%",
        "[run:b] Files: 10 total, 1K bytes; 1 new, 1K bytes",
        "[run:a] Backup for /srv/My Photos at revision 42 completed",
        "[run:b] All chunks: 5 total, 1K bytes; 1 new, 1K bytes, 2K bytes uploaded",
        "[run:a] Files: 99 total, 1K bytes; 1 new, 1K bytes",
        "[run:b] Total running time: 00:00:20",
        "[run:a] All chunks: 5 total, 1K bytes; 1 new, 1K bytes, 3K bytes uploaded",
        "[run:b] 4 files were not included due to access errors",
        "[run:a] Total running time: 1 day 00:00:30",
    ]
    for line in lines:
        state.process_line(line)

    assert _val(last_revision, a) == 42
    assert _val(last_revision, b) == 7
    assert _val(backup_chunks_uploaded, a) == 3
    assert _val(backup_chunks_uploaded, b) == 2
    assert _val(last_files_total, a) == 99
    assert _val(last_files_total, b) == 10
    assert _val(last_bytes_uploaded, a) == 3 * 1024
    assert _val(last_bytes_uploaded, b) == 2 * 1024
    assert _val(last_duration, a) == 86430
    assert _val(last_duration, b) == 20
    assert _val(last_files_skipped, a) == 0
    assert _val(last_files_skipped, b) == 4
    # The untagged default context saw nothing.
    assert state.current_snapshot == ""
    assert state.in_backup is False


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_meta_run_id_selects_context():
    state = BackupState()
    state.process_line("DUPLICACY_META run_id=r1 snapshot_id=docs storage_target=nas")
    state.process_line("[run:r1] Backup for /docs at revision 3 completed")
    assert _val(last_revision, ("docs", "nas", M)) == 3
    assert state.current_snapshot == ""


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_untagged_stats_follow_the_completed_backup_not_the_next_section():
    """A new section that starts before the previous run's trailing stats must
    not receive those stats (the default context freezes the labels)."""
    state = BackupState()
    first, second = ("alpha", "nas-c", M), ("beta", "nas-d", M)
    for line in [
        "--- Backup -> Primary (alpha) ---",
        "Storage set to sftp://u@nas-c.example.com/x",
        "Backup for /alpha at revision 5 completed",
        "--- Backup -> Primary (beta) ---",
        "Storage set to sftp://u@nas-d.example.com/y",
        "Files: 11 total, 1K bytes; 1 new, 1K bytes",
        "1 directory and 2 files were not included due to access errors",
    ]:
        state.process_line(line)
    assert _val(last_files_total, first) == 11
    assert _val(last_files_skipped, first) == 2
    assert _val(last_directories_skipped, first) == 1
    assert registry.get_sample_value(
        "duplicacy_backup_last_files_total",
        dict(zip(dx.BACKUP_LABELS, second))) is None
    assert state.in_backup is True  # beta still running


@patch("duplicacy_exporter.MACHINE_NAME", M)
def test_tag_only_line_is_ignored():
    state = BackupState()
    state.process_line("[run:x]   ")
    assert "x" not in state.contexts


@patch("duplicacy_exporter.MACHINE_NAME", M)
@patch("duplicacy_exporter.MAX_RUN_CONTEXTS", 3)
def test_contexts_are_bounded_and_idle_ones_go_first():
    state = BackupState()
    state.process_line("[run:busy] --- Backup -> Primary (busy) ---")
    for i in range(5):
        state.process_line(f"[run:idle{i}] some line")
    assert len(state.contexts) == 3
    assert "busy" in state.contexts
    assert "" in state.contexts


def test_run_context_roundtrip_and_validation():
    ctx = RunContext("r", "m", "s")
    ctx.storage_target = "t"
    ctx.in_backup = True
    ctx.uploaded = 4
    ctx.completed_labels = ("s", "t", "m")
    again = RunContext.from_dict(ctx.to_dict())
    assert again.to_dict() == ctx.to_dict()
    for bad in ({"uploaded": -1}, {"in_backup": "yes"},
                {"completed_labels": ["a", "b"]}, {"machine": 3}, []):
        try:
            RunContext.from_dict(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
