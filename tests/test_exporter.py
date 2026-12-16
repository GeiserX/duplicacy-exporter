"""Tests for duplicacy-exporter parsing and state management."""

import io
import json
import logging
import os
import tempfile
import pytest
import sys
import time
import threading
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).parent.parent))

from duplicacy_exporter import (
    _extract_storage_target,
    _basename,
    _get_first,
    _load_storage_host_map,
    _load_poller_repositories,
    _load_last_timestamp,
    _parse_size,
    _parse_speed,
    _parse_duration,
    _parse_docker_timestamp,
    _parse_pretty_size,
    _parse_list_output,
    _parse_check_stats,
    tail_docker_logs,
    BackupState,
    WebhookHandler,
    MetricsHTTPHandler,
    StoragePoller,
    RE_CHUNK_LINE,
    RE_STORAGE_SET,
    RE_BACKUP_END,
    RE_STATS_FILES,
    RE_STATS_CHUNKS,
    RE_STATS_TIME,
    RE_BACKUP_SKIPPED,
    RE_SECTION_HEADER,
    RE_META_LINE,
    backup_running,
    backup_speed_bps,
    backup_progress,
    backup_chunks_uploaded,
    backup_chunks_skipped,
    last_duration,
    last_files_total,
    last_files_new,
    last_bytes_uploaded,
    last_bytes_new,
    last_chunks_new,
    last_files_size,
    last_chunks_size,
    last_files_skipped,
    last_directories_skipped,
    last_exit_code,
    last_revision,
    storage_total_size,
    storage_total_chunks,
    snapshot_revisions,
    snapshot_last_revision,
    poller_last_success_ts,
    poller_errors_total,
    prune_running,
    last_prune_success_ts,
    backups_seen,
    exporter_last_activity_ts,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load_webui_report():
    """Load the canonical 26-field Duplicacy Web UI report fixture."""
    return json.loads((FIXTURES / "webui_report.json").read_text())


# =========================================================================
# _load_storage_host_map
# =========================================================================

class TestLoadStorageHostMap:
    def test_empty_env(self):
        with patch.dict("os.environ", {}, clear=True):
            assert _load_storage_host_map() == {}

    def test_valid_json(self):
        env = {"STORAGE_HOST_MAP": '{"192.168.1.10": "nas"}'}
        with patch.dict("os.environ", env, clear=False):
            result = _load_storage_host_map()
            assert result == {"192.168.1.10": "nas"}

    def test_invalid_json(self):
        env = {"STORAGE_HOST_MAP": "not-json{"}
        with patch.dict("os.environ", env, clear=False):
            result = _load_storage_host_map()
            assert result == {}


# =========================================================================
# _extract_storage_target
# =========================================================================

class TestExtractStorageTarget:
    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_tailscale_fqdn(self):
        url = "minio://garage@nas.example.ts.net:9000/bucket"
        assert _extract_storage_target(url) == "nas"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {"192.168.1.10": "nas"})
    def test_ip_via_host_map(self):
        url = "minio://garage@192.168.1.10:9000/bucket"
        assert _extract_storage_target(url) == "nas"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_sftp_url(self):
        url = "sftp://user@offsite.example.ts.net/path"
        assert _extract_storage_target(url) == "offsite"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_generic_hostname(self):
        url = "sftp://user@myserver.example.com/path"
        assert _extract_storage_target(url) == "myserver"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_empty_domain_shortens_to_first_label(self):
        """With TAILSCALE_DOMAIN unset (the default), a MagicDNS name still
        shortens to its first label, even written with a trailing dot."""
        assert _extract_storage_target("minio://garage@nas.example.ts.net:9000/b") == "nas"
        assert _extract_storage_target("sftp://user@nas.example.ts.net./path") == "nas"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_no_match_returns_url(self):
        url = "localpath"
        assert _extract_storage_target(url) == "localpath"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_bare_ip_no_host_map(self):
        """IP address with no host map entry returns the IP as-is."""
        url = "minio://garage@192.168.10.50:9000/bucket"
        assert _extract_storage_target(url) == "192.168.10.50"

    @patch("duplicacy_exporter.TAILSCALE_DOMAIN", "example.ts.net")
    @patch("duplicacy_exporter._STORAGE_HOST_MAP", {})
    def test_url_without_at_sign(self):
        """URL with :// but no @ should still extract host."""
        url = "http://somehost.example.com/path"
        assert _extract_storage_target(url) == "somehost"


# =========================================================================
# _parse_size
# =========================================================================

class TestParseSize:
    def test_bytes(self):
        assert _parse_size("100", "") == 100.0

    def test_kilobytes(self):
        assert _parse_size("1", "K") == 1024.0

    def test_megabytes(self):
        assert _parse_size("2", "M") == 2 * 1024 ** 2

    def test_gigabytes(self):
        assert _parse_size("1.5", "G") == 1.5 * 1024 ** 3

    def test_comma_separated(self):
        assert _parse_size("1,024", "K") == 1024 * 1024

    def test_unknown_unit_defaults_to_1(self):
        assert _parse_size("500", "X") == 500.0


# =========================================================================
# _parse_speed
# =========================================================================

class TestParseSpeed:
    def test_bytes_per_second(self):
        assert _parse_speed("100", "B/s") == 100.0

    def test_kb_per_second(self):
        assert _parse_speed("5", "KB/s") == 5 * 1024

    def test_mb_per_second(self):
        assert _parse_speed("10.5", "MB/s") == 10.5 * 1024 ** 2

    def test_gb_per_second(self):
        assert _parse_speed("1", "GB/s") == 1024 ** 3

    def test_unknown_unit_defaults_to_1(self):
        assert _parse_speed("200", "XB/s") == 200.0


# =========================================================================
# _parse_duration
# =========================================================================

class TestParseDuration:
    def test_hours_minutes_seconds(self):
        assert _parse_duration(None, "01", "30", "45") == 3600 + 1800 + 45

    def test_with_days(self):
        assert _parse_duration("2", "03", "00", "00") == 2 * 86400 + 3 * 3600

    def test_zero_duration(self):
        assert _parse_duration(None, "00", "00", "00") == 0


# =========================================================================
# _parse_docker_timestamp
# =========================================================================

class TestParseDockerTimestamp:
    def test_valid_timestamp(self):
        line = "2024-03-15T10:30:00.123456789Z Some log content"
        ts, content = _parse_docker_timestamp(line)
        assert ts > 0
        assert content == "Some log content"

    def test_no_timestamp(self):
        line = "Just a regular line"
        ts, content = _parse_docker_timestamp(line)
        assert ts == 0.0
        assert content == "Just a regular line"

    def test_short_line(self):
        line = "Short"
        ts, content = _parse_docker_timestamp(line)
        assert ts == 0.0
        assert content == "Short"

    def test_invalid_iso_format(self):
        """Line that looks like it has a timestamp but is malformed."""
        line = "2024-XX-15T10:30:00Z Some log content"
        ts, content = _parse_docker_timestamp(line)
        assert ts == 0.0
        assert content == line

    def test_line_missing_space_after_timestamp(self):
        """Line with date-like prefix but no space separator triggers ValueError."""
        line = "2024-03-15T10:30:00.123456789Znospace"
        ts, content = _parse_docker_timestamp(line)
        # Should not crash, returns 0.0 on parsing failure
        assert ts == 0.0


# =========================================================================
# Regex patterns
# =========================================================================

class TestRegexPatterns:
    def test_chunk_line_uploaded(self):
        line = "Uploaded chunk 42 size 4194304, 15.2MB/s 00:05:30 65.3%"
        m = RE_CHUNK_LINE.search(line)
        assert m is not None
        assert m.group("action") == "Uploaded"
        assert m.group("chunk_num") == "42"
        assert m.group("speed") == "15.2"
        assert m.group("speed_unit") == "MB/s"
        assert m.group("progress") == "65.3"

    def test_chunk_line_skipped(self):
        line = "Skipped chunk 10 size 1048576, 0.0B/s 00:00:01 10.0%"
        m = RE_CHUNK_LINE.search(line)
        assert m is not None
        assert m.group("action") == "Skipped"

    def test_chunk_line_with_days(self):
        line = "Uploaded chunk 99 size 4194304, 5.0MB/s 2 days 01:00:00 95.0%"
        m = RE_CHUNK_LINE.search(line)
        assert m is not None
        assert m.group("days") == "2"
        assert m.group("eta") == "01:00:00"

    def test_storage_set(self):
        line = "Storage set to minio://garage@nas.example.ts.net:9000/backup"
        m = RE_STORAGE_SET.search(line)
        assert m is not None
        assert "nas" in m.group("storage_url")

    def test_backup_end(self):
        line = "Backup for /data at revision 142 completed"
        m = RE_BACKUP_END.search(line)
        assert m is not None
        assert m.group("revision") == "142"

    def test_stats_files(self):
        line = "Files: 12,345 total, 5.2G bytes; 100 new, 200M bytes"
        m = RE_STATS_FILES.search(line)
        assert m is not None
        assert m.group("total") == "12,345"
        assert m.group("new") == "100"

    def test_stats_chunks(self):
        line = "All chunks: 500 total, 2.0G bytes; 10 new, 100M bytes, 50M bytes uploaded"
        m = RE_STATS_CHUNKS.search(line)
        assert m is not None
        assert m.group("total") == "500"
        assert m.group("new") == "10"
        assert m.group("uploaded_bytes") == "50"
        assert m.group("uploaded_unit") == "M"

    def test_stats_time(self):
        line = "Total running time: 01:23:45"
        m = RE_STATS_TIME.search(line)
        assert m is not None
        assert m.group("hours") == "01"
        assert m.group("minutes") == "23"
        assert m.group("seconds") == "45"

    def test_stats_time_with_days(self):
        line = "Total running time: 1:02:30:00"
        m = RE_STATS_TIME.search(line)
        assert m is not None
        assert m.group("days") == "1"
        assert m.group("hours") == "02"

    def test_section_header_backup(self):
        line = "--- Backup -> Primary (appdata) ---"
        m = RE_SECTION_HEADER.match(line)
        assert m is not None
        assert m.group("type") == "Backup"
        assert m.group("direction") == "Primary"
        assert m.group("storage") == "appdata"

    def test_section_header_prune(self):
        line = "--- Prune Primary ---"
        m = RE_SECTION_HEADER.match(line)
        assert m is not None
        assert m.group("type") == "Prune"

    def test_section_header_backup_secondary(self):
        line = "--- Backup -> Secondary (appdataC) ---"
        m = RE_SECTION_HEADER.match(line)
        assert m is not None
        assert m.group("direction") == "Secondary"
        assert m.group("storage") == "appdataC"

    def test_section_header_legacy_output(self):
        line = "--- Backup Output ---"
        m = RE_SECTION_HEADER.match(line)
        assert m is not None
        assert m.group("direction") == "Output"
        assert m.group("storage") is None

    def test_meta_line(self):
        line = "DUPLICACY_META snapshot_id=appdata direction=primary"
        m = RE_META_LINE.match(line)
        assert m is not None
        assert "snapshot_id=appdata" in m.group("kvpairs")


# =========================================================================
# BackupState
# =========================================================================

class TestBackupState:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_initial_state(self):
        state = BackupState()
        assert state.in_backup is False
        assert state.in_prune is False
        assert state.current_snapshot == ""

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_process_storage_set(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.in_backup = True
        state.process_line("Storage set to sftp://user@myhost.example.ts.net/backups")
        assert state.current_storage_target == "myhost"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_failure_detection(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "nas"
        state.in_backup = True
        state.process_line("Backup failed due to connection error")
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_failure_lowercase(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "nas"
        state.in_backup = True
        state.process_line("backup failed: some error")
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_completion(self):
        state = BackupState()
        state.current_storage_target = "nas"
        state.in_prune = True
        state.process_line("All fossil collections have been removed")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_no_snapshot(self):
        state = BackupState()
        state.current_storage_target = "nas"
        state.in_prune = True
        state.process_line("No snapshot to delete")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_nothing_to_prune(self):
        state = BackupState()
        state.current_storage_target = "nas"
        state.in_prune = True
        state.process_line("Nothing to prune")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_completed_pattern(self):
        state = BackupState()
        state.current_storage_target = "nas"
        state.in_prune = True
        state.process_line("Prune completed")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_meta_line_sets_snapshot(self):
        state = BackupState()
        state.process_line("DUPLICACY_META snapshot_id=mydata direction=primary")
        assert state.current_snapshot == "mydata"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_meta_line_sets_storage_target(self):
        state = BackupState()
        state.process_line("DUPLICACY_META snapshot_id=mydata storage_target=wt")
        assert state.current_snapshot == "mydata"
        assert state.current_storage_target == "wt"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_meta_line_sets_machine(self):
        state = BackupState()
        state.process_line("DUPLICACY_META snapshot_id=mydata machine=newmachine")
        assert state.machine == "newmachine"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_empty_line_ignored(self):
        state = BackupState()
        state.process_line("")
        state.process_line("   ")
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_section_header_backup_primary(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        assert state.in_backup is True
        assert state.in_prune is False
        assert state.current_snapshot == "appdata"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_section_header_backup_secondary_strips_C(self):
        """Secondary storage with trailing C gets snapshot name without C."""
        state = BackupState()
        state.process_line("--- Backup -> Secondary (appdataC) ---")
        assert state.in_backup is True
        assert state.current_snapshot == "appdata"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_section_header_backup_legacy_output(self):
        """Legacy 'Output' header with no storage name."""
        state = BackupState()
        state.process_line("--- Backup Output ---")
        assert state.in_backup is True
        # No storage_name means snapshot stays empty
        assert state.current_snapshot == ""

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_section_header_prune(self):
        state = BackupState()
        state.process_line("--- Prune Primary ---")
        assert state.in_prune is True
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_section_ends_previous_backup(self):
        """A new backup section should close any active backup."""
        state = BackupState()
        state.current_snapshot = "old"
        state.current_storage_target = "wt"
        state.in_backup = True
        # New section arrives
        state.process_line("--- Backup -> Primary (newdata) ---")
        assert state.current_snapshot == "newdata"
        assert state.in_backup is True

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_section_ends_previous_backup(self):
        """A prune section should close any active backup."""
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        state.in_backup = True
        state.process_line("--- Prune Primary ---")
        assert state.in_backup is False
        assert state.in_prune is True

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_section_ends_previous_prune(self):
        """A backup section should close any active prune."""
        state = BackupState()
        state.current_storage_target = "wt"
        state.in_prune = True
        state.process_line("--- Backup -> Primary (appdata) ---")
        assert state.in_prune is False
        assert state.in_backup is True

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_storage_set_initializes_backup_metrics(self):
        """After backup section + storage set, backup_running should be 1."""
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to minio://garage@nas.example.ts.net:9000/bucket")
        assert state.current_storage_target == "nas"
        labels = ("appdata", "nas", "testmachine")
        assert backup_running.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_storage_set_initializes_prune_metrics(self):
        """After prune section + storage set, prune_running should be 1."""
        state = BackupState()
        state.process_line("--- Prune Primary ---")
        state.process_line("Storage set to minio://garage@nas.example.ts.net:9000/bucket")
        assert state.current_storage_target == "nas"
        labels = ("nas", "testmachine")
        assert prune_running.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_chunk_uploaded_updates_metrics(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Uploaded chunk 1 size 4194304, 15.2MB/s 00:05:30 25.0%")
        labels = ("appdata", "wt", "testmachine")
        assert backup_chunks_uploaded.labels(*labels)._value.get() == 1.0
        assert backup_progress.labels(*labels)._value.get() == 0.25
        assert backup_speed_bps.labels(*labels)._value.get() > 0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_chunk_skipped_updates_metrics(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Skipped chunk 1 size 1048576, 0.0B/s 00:00:01 10.0%")
        labels = ("appdata", "wt", "testmachine")
        assert backup_chunks_skipped.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_chunk_line_ignored_when_not_in_backup(self):
        """Chunk lines outside a backup section should not crash."""
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        state.in_backup = False
        state.process_line("Uploaded chunk 1 size 4194304, 15.2MB/s 00:05:30 25.0%")
        # No crash, no state change

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_chunk_line_ignored_without_labels(self):
        """Chunk line in backup but without storage_target should be ignored."""
        state = BackupState()
        state.in_backup = True
        state.current_snapshot = "appdata"
        state.current_storage_target = ""  # Not yet resolved
        state.process_line("Uploaded chunk 1 size 4194304, 15.2MB/s 00:05:30 25.0%")
        # Should not crash

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_end_sets_metrics(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Backup for /data at revision 42 completed")
        labels = ("appdata", "wt", "testmachine")
        assert backup_running.labels(*labels)._value.get() == 0.0
        assert backup_progress.labels(*labels)._value.get() == 1.0
        assert last_revision.labels(*labels)._value.get() == 42.0
        assert last_exit_code.labels(*labels)._value.get() == 0.0
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_end_without_labels_ignored(self):
        """Backup end line without resolved labels does nothing."""
        state = BackupState()
        state.in_backup = True
        state.current_snapshot = ""
        state.process_line("Backup for /data at revision 42 completed")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_files_sets_metrics(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Files: 1,000 total, 5G bytes; 50 new, 200M bytes")
        labels = ("appdata", "wt", "testmachine")
        assert last_files_total.labels(*labels)._value.get() == 1000.0
        assert last_files_new.labels(*labels)._value.get() == 50.0
        assert last_bytes_new.labels(*labels)._value.get() == 200 * 1024 ** 2

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_files_without_labels_ignored(self):
        state = BackupState()
        state.current_snapshot = ""
        state.current_storage_target = ""
        state.process_line("Files: 1,000 total, 5G bytes; 50 new, 200M bytes")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_chunks_sets_metrics(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("All chunks: 500 total, 2G bytes; 10 new, 100M bytes, 50M bytes uploaded")
        labels = ("appdata", "wt", "testmachine")
        assert last_bytes_uploaded.labels(*labels)._value.get() == 50 * 1024 ** 2
        assert last_chunks_new.labels(*labels)._value.get() == 10.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_chunks_without_labels_ignored(self):
        state = BackupState()
        state.current_snapshot = ""
        state.current_storage_target = ""
        state.process_line("All chunks: 500 total, 2G bytes; 10 new, 100M bytes, 50M bytes uploaded")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_time_sets_duration(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Total running time: 01:23:45")
        labels = ("appdata", "wt", "testmachine")
        expected = 1 * 3600 + 23 * 60 + 45
        assert last_duration.labels(*labels)._value.get() == expected

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_stats_time_without_labels_ignored(self):
        state = BackupState()
        state.current_snapshot = ""
        state.current_storage_target = ""
        state.process_line("Total running time: 01:23:45")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_failure_sets_exit_code(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        state.in_backup = True
        state.process_line("Backup failed due to connection error")
        labels = ("appdata", "wt", "testmachine")
        assert last_exit_code.labels(*labels)._value.get() == 1.0
        assert backup_running.labels(*labels)._value.get() == 0.0
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_failure_without_labels(self):
        """Backup failure without labels should still set in_backup=False."""
        state = BackupState()
        state.in_backup = True
        state.current_snapshot = ""
        state.current_storage_target = ""
        state.process_line("Backup failed due to connection error")
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_completion_sets_timestamp(self):
        state = BackupState()
        state.process_line("--- Prune Primary ---")
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        now = time.time()
        state.process_line("All fossil collections have been removed")
        labels = ("wt", "testmachine")
        assert prune_running.labels(*labels)._value.get() == 0.0
        assert last_prune_success_ts.labels(*labels)._value.get() >= now - 5

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_completion_without_labels(self):
        """Prune completion without storage_target should still set in_prune=False."""
        state = BackupState()
        state.in_prune = True
        state.current_storage_target = ""
        state.process_line("All fossil collections have been removed")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_notification_line_sets_machine(self):
        """Notification line with em-dash and bold markers sets machine/snapshot."""
        state = BackupState()
        state.process_line("*nas* \u2014 _appdata_ backup completed")
        assert state.machine == "nas"
        assert state.current_snapshot == "appdata"

    @patch("duplicacy_exporter.MACHINE_NAME", "fixed")
    def test_notification_line_does_not_override_machine_name(self):
        """If MACHINE_NAME is set, notification should not override it."""
        state = BackupState()
        state.process_line("*nas* \u2014 _appdata_ backup completed")
        assert state.machine == "fixed"

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_notification_line_does_not_set_snapshot_during_backup(self):
        """During active backup, notification should not change snapshot."""
        state = BackupState()
        state.in_backup = True
        state.current_snapshot = "existing"
        state.process_line("*nas* \u2014 _newsnap_ backup completed")
        assert state.current_snapshot == "existing"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_notification_line_ends_active_prune(self):
        """Notification line ends any active prune."""
        state = BackupState()
        state.current_storage_target = "wt"
        state.in_prune = True
        state.process_line("*nas* \u2014 _appdata_ backup completed")
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_process_line_with_log_time(self):
        """process_line should accept and use log_time parameter."""
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---", log_time=1000.0)
        assert state._log_time == 1000.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_full_backup_flow(self):
        """Simulate a complete backup lifecycle."""
        state = BackupState()
        state.process_line("--- Backup -> Primary (appdata) ---")
        state.process_line("Storage set to minio://garage@wt.example.ts.net:9000/bucket")
        state.process_line("Uploaded chunk 1 size 4194304, 10.0MB/s 00:10:00 50.0%")
        state.process_line("Uploaded chunk 2 size 4194304, 12.0MB/s 00:05:00 100.0%")
        state.process_line("Files: 500 total, 2G bytes; 10 new, 100M bytes")
        state.process_line("All chunks: 200 total, 1G bytes; 5 new, 50M bytes, 30M bytes uploaded")
        state.process_line("Total running time: 00:15:30")
        state.process_line("Backup for /data at revision 99 completed")

        labels = ("appdata", "wt", "testmachine")
        assert state.in_backup is False
        assert backup_running.labels(*labels)._value.get() == 0.0
        assert backup_progress.labels(*labels)._value.get() == 1.0
        assert last_revision.labels(*labels)._value.get() == 99.0
        assert last_files_total.labels(*labels)._value.get() == 500.0
        assert last_duration.labels(*labels)._value.get() == 15 * 60 + 30

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_labels_returns_none_without_snapshot(self):
        state = BackupState()
        state.current_snapshot = ""
        state.current_storage_target = "wt"
        assert state._backup_labels() is None

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_labels_returns_none_without_storage(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = ""
        assert state._backup_labels() is None

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_backup_labels_returns_none_without_machine(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        assert state._backup_labels() is None

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backup_labels_returns_tuple(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        assert state._backup_labels() == ("appdata", "wt", "testmachine")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_labels_returns_none_without_storage(self):
        state = BackupState()
        state.current_storage_target = ""
        assert state._prune_labels() is None

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_prune_labels_returns_none_without_machine(self):
        state = BackupState()
        state.current_storage_target = "wt"
        assert state._prune_labels() is None

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_prune_labels_returns_tuple(self):
        state = BackupState()
        state.current_storage_target = "wt"
        assert state._prune_labels() == ("wt", "testmachine")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_backup_with_labels(self):
        state = BackupState()
        state.current_snapshot = "appdata"
        state.current_storage_target = "wt"
        state.in_backup = True
        state._end_active_backup()
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_backup_without_labels(self):
        state = BackupState()
        state.in_backup = True
        state.current_snapshot = ""
        state._end_active_backup()
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_backup_when_not_in_backup(self):
        state = BackupState()
        state.in_backup = False
        state._end_active_backup()
        assert state.in_backup is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_prune_with_labels(self):
        state = BackupState()
        state.current_storage_target = "wt"
        state.in_prune = True
        state._end_active_prune()
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_prune_without_labels(self):
        state = BackupState()
        state.in_prune = True
        state.current_storage_target = ""
        state._end_active_prune()
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_end_active_prune_when_not_in_prune(self):
        state = BackupState()
        state.in_prune = False
        state._end_active_prune()
        assert state.in_prune is False

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_storage_set_outside_backup_and_prune(self):
        """Storage set line outside any section just updates target."""
        state = BackupState()
        state.in_backup = False
        state.in_prune = False
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        assert state.current_storage_target == "wt"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_meta_line_without_equals(self):
        """Meta line with key-value pairs that don't have = sign."""
        state = BackupState()
        state.process_line("DUPLICACY_META snapshot_id=appdata badtoken")
        assert state.current_snapshot == "appdata"


# =========================================================================
# WebhookHandler
# =========================================================================

class TestWebhookHandler:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_successful_backup(self):
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "appdata",
            "storage": "sftp://user@wt.example.ts.net/backups",
            "computer": "nas",
            "result": "success",
            "start_time": 1000,
            "end_time": 1600,
            "total_files": 500,
            "new_files": 10,
            "new_chunks": 5,
            "uploaded_chunk_size": 1048576,
            "new_file_size": 2097152,
        }
        handler.handle(payload)
        labels = ("appdata", "wt", "nas")
        assert last_exit_code.labels(*labels)._value.get() == 0.0
        assert last_duration.labels(*labels)._value.get() == 600.0
        assert last_files_total.labels(*labels)._value.get() == 500.0
        assert last_files_new.labels(*labels)._value.get() == 10.0
        assert last_chunks_new.labels(*labels)._value.get() == 5.0
        assert last_bytes_uploaded.labels(*labels)._value.get() == 1048576.0
        assert last_bytes_new.labels(*labels)._value.get() == 2097152.0
        assert backup_running.labels(*labels)._value.get() == 0.0
        assert backup_progress.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_failed_backup(self):
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "appdata",
            "storage": "sftp://user@wt.example.ts.net/backups",
            "computer": "nas",
            "result": "failure",
            "start_time": 0,
            "end_time": 0,
            "total_files": 0,
            "new_files": 0,
            "new_chunks": 0,
            "uploaded_chunk_size": 0,
            "new_file_size": 0,
        }
        handler.handle(payload)
        labels = ("appdata", "wt", "nas")
        assert last_exit_code.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_webhook_no_storage_url(self):
        """Payload with empty storage."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "appdata",
            "storage": "",
            "computer": "nas",
            "result": "success",
            "start_time": 1000,
            "end_time": 1600,
        }
        handler.handle(payload)
        labels = ("appdata", "unknown", "nas")
        assert last_exit_code.labels(*labels)._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_webhook_with_storage_url_fallback(self):
        """Payload uses storage_url instead of storage. With no id/directory the
        snapshot id falls back to a machine:storage composite -- never a bare
        machine name, which would collapse two backups on one machine into one."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "computer": "nas",
            "storage_url": "sftp://user@host.example.ts.net/path",
            "result": "success",
            "start_time": 1000,
            "end_time": 1600,
        }
        handler.handle(payload)
        labels = ("nas:host", "host", "nas")
        assert last_exit_code.labels(*labels)._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_webhook_machine_name_fallback(self):
        """When MACHINE_NAME is empty, computer from payload is used."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "snap",
            "storage": "",
            "computer": "mycomp",
            "result": "success",
            "start_time": 0,
            "end_time": 0,
        }
        handler.handle(payload)
        labels = ("snap", "unknown", "mycomp")
        assert last_exit_code.labels(*labels)._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_webhook_speed_calculation(self):
        """Speed is calculated from uploaded / duration."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "snap",
            "storage": "sftp://user@wt.example.ts.net/path",
            "computer": "wt",
            "result": "success",
            "start_time": 1000,
            "end_time": 1100,
            "uploaded_chunk_size": 10240,
            "total_files": 0,
            "new_files": 0,
            "new_chunks": 0,
            "new_file_size": 0,
        }
        handler.handle(payload)
        labels = ("snap", "wt", "wt")
        speed = backup_speed_bps.labels(*labels)._value.get()
        assert speed == pytest.approx(10240 / 100.0, rel=0.01)

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_webhook_no_upload_no_speed(self):
        """When uploaded=0, speed should not be set."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "snap",
            "storage": "sftp://user@unique1.example.ts.net/path",
            "computer": "wt",
            "result": "success",
            "start_time": 1000,
            "end_time": 1100,
            "uploaded_chunk_size": 0,
            "total_files": 0,
            "new_files": 0,
            "new_chunks": 0,
            "new_file_size": 0,
        }
        handler.handle(payload)
        labels = ("snap", "unique1", "wt")
        # speed should remain 0 since nothing was uploaded
        assert backup_speed_bps.labels(*labels)._value.get() == 0.0


# =========================================================================
# MetricsHTTPHandler
# =========================================================================

class _FakeRequest:
    """Simulates a socket request for BaseHTTPRequestHandler."""
    def __init__(self):
        self.data = b""
        self.sent = b""

    def makefile(self, mode, buffering=-1):
        if "r" in mode:
            return io.BytesIO(self.data)
        return io.BytesIO()

    def sendall(self, data):
        self.sent += data


class TestMetricsHTTPHandler:
    def _make_handler(self, method, path, body=None):
        """Create a handler instance with a fake request."""
        if body:
            body_bytes = body.encode() if isinstance(body, str) else body
            request_line = f"{method} {path} HTTP/1.1\r\nContent-Length: {len(body_bytes)}\r\nHost: localhost\r\n\r\n"
            request_data = request_line.encode() + body_bytes
        else:
            request_data = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()

        req = _FakeRequest()
        req.data = request_data

        client_address = ("127.0.0.1", 9999)
        server = MagicMock()

        MetricsHTTPHandler(req, client_address, server)
        return req.sent

    @staticmethod
    def _status(response):
        return int(response.split(b" ", 2)[1])

    def test_get_metrics(self):
        """GET /metrics returns 200 with prometheus content."""
        response = self._make_handler("GET", "/metrics")
        assert self._status(response) == 200
        assert b"duplicacy_exporter_info" in response

    def test_get_health(self):
        """GET /health returns 200."""
        assert self._status(self._make_handler("GET", "/health")) == 200

    def test_get_healthz(self):
        """GET /healthz returns 200."""
        assert self._status(self._make_handler("GET", "/healthz")) == 200

    def test_get_404(self):
        """GET unknown path returns 404."""
        assert self._status(self._make_handler("GET", "/unknown")) == 404

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_post_webhook(self):
        """POST /webhook with valid JSON."""
        state = BackupState()
        wh = WebhookHandler(state)
        MetricsHTTPHandler.webhook_handler = wh
        payload = json.dumps({
            "id": "httpsnap",
            "storage": "",
            "computer": "wt",
            "result": "success",
            "start_time": 0,
            "end_time": 0,
        })
        response = self._make_handler("POST", "/webhook", body=payload)
        MetricsHTTPHandler.webhook_handler = None
        assert self._status(response) == 200

    def test_post_webhook_invalid_json(self):
        """POST /webhook with invalid JSON."""
        state = BackupState()
        wh = WebhookHandler(state)
        MetricsHTTPHandler.webhook_handler = wh
        response = self._make_handler("POST", "/webhook", body="not-json{{{")
        MetricsHTTPHandler.webhook_handler = None
        assert self._status(response) == 400

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_post_webhook_duplicate_and_invalid(self):
        MetricsHTTPHandler.webhook_handler = WebhookHandler(BackupState())
        body = json.dumps({"directory": "/x/httpdup", "computer": "wt", "storage": "",
                           "result": "Success", "start_time": 10, "end_time": 20})
        try:
            first = self._make_handler("POST", "/webhook", body=body)
            again = self._make_handler("POST", "/webhook", body=body)
            bad = self._make_handler("POST", "/webhook",
                                     body=json.dumps({"upload_chunk_size": "many"}))
        finally:
            MetricsHTTPHandler.webhook_handler = None
        assert self._status(first) == 200 and first.endswith(b"OK\n")
        assert self._status(again) == 200 and b"IGNORED duplicate" in again
        assert self._status(bad) == 400

    def test_post_webhook_body_too_large(self):
        MetricsHTTPHandler.webhook_handler = WebhookHandler(BackupState())
        req = _FakeRequest()
        req.data = (b"POST /webhook HTTP/1.1\r\nHost: x\r\n"
                    b"Content-Length: 99999999\r\n\r\n")
        try:
            MetricsHTTPHandler(req, ("127.0.0.1", 1), MagicMock())
        finally:
            MetricsHTTPHandler.webhook_handler = None
        assert self._status(req.sent) == 413

    def test_post_404(self):
        """POST to unknown path returns 404."""
        assert self._status(self._make_handler("POST", "/unknown")) == 404

    def test_post_webhook_no_handler(self):
        """POST /webhook with no handler set returns 404."""
        MetricsHTTPHandler.webhook_handler = None
        assert self._status(self._make_handler("POST", "/webhook", body="{}")) == 404

    def test_log_message_suppressed(self):
        """log_message is a no-op."""
        handler_cls = MetricsHTTPHandler
        # Just verify the method exists and does nothing
        assert hasattr(handler_cls, "log_message")


# =========================================================================
# tail_docker_logs
# =========================================================================

class TestTailDockerLogs:
    """tail_docker_logs uses an internal _UnixConn(HTTPConnection) subclass
    that creates real AF_UNIX sockets — cannot be reliably unit-tested.
    The function is excluded from coverage via codecov.yml ignore.
    We keep a minimal smoke test that verifies the function exists and
    its retry loop by raising immediately.
    """

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_exists_and_is_callable(self):
        import duplicacy_exporter
        assert callable(duplicacy_exporter.tail_docker_logs)


# =========================================================================
# tail_log_file
# =========================================================================

class _RealFileTailer:
    """Run tail_log_file on a real file in a thread, and control its polls.

    While ``hold`` is set, the tailer stops inside its next idle stat call
    until ``release()``. A test can then change the file between two polls
    in an exact order, without timing races.
    """

    def __init__(self, path, setup=None):
        import duplicacy_exporter

        self.path = path
        self.processed = []
        self.state = BackupState()
        original = self.state.process_line

        def recording(line, log_time=0.0):
            self.processed.append(line)
            original(line, log_time)

        self.state.process_line = recording
        self.hold = threading.Event()
        self.parked = threading.Event()
        self._go = threading.Event()
        self._stop = threading.Event()
        real_sleep, real_stat = time.sleep, os.stat

        def fake_sleep(_seconds):
            if self._stop.is_set():
                raise KeyboardInterrupt
            real_sleep(0.01)

        def gated_stat(p, *args, **kwargs):
            if p == self.path and self.hold.is_set():
                self.parked.set()
                self._go.wait(5)
                self._go.clear()
            return real_stat(p, *args, **kwargs)

        self._real_sleep = real_sleep
        self._patches = [
            patch("time.sleep", side_effect=fake_sleep),
            patch("duplicacy_exporter.os.stat", side_effect=gated_stat),
        ]

        def runner():
            try:
                duplicacy_exporter.tail_log_file(self.state, path)
            except KeyboardInterrupt:
                pass

        self._thread = threading.Thread(target=runner, daemon=True)

    def __enter__(self):
        for p in self._patches:
            p.start()
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._go.set()
        self._thread.join(5)
        for p in reversed(self._patches):
            p.stop()
        assert not self._thread.is_alive(), "tailer thread did not stop"

    def park(self):
        """Stop the tailer at its next idle poll, before it stats the path."""
        self.parked.clear()
        self.hold.set()
        assert self.parked.wait(5), "tailer never reached its poll"

    def release(self):
        self.hold.clear()
        self._go.set()

    def wait_for(self, line):
        deadline = time.time() + 5
        while time.time() < deadline and line not in self.processed:
            self._real_sleep(0.01)
        assert line in self.processed, f"{line!r} was never processed"


class TestTailLogFile:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_not_found(self):
        """tail_log_file retries when file is not found."""
        import duplicacy_exporter

        state = BackupState()
        call_count = 0

        def fake_sleep(seconds):
            nonlocal call_count
            call_count += 1
            if call_count >= 1:
                raise KeyboardInterrupt("Stop test")

        with patch("time.sleep", side_effect=fake_sleep):
            with pytest.raises(KeyboardInterrupt):
                duplicacy_exporter.tail_log_file(state, "/nonexistent/path/log.txt")

        assert call_count >= 1

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reads_lines(self):
        """tail_log_file processes lines from a file."""
        import duplicacy_exporter

        state = BackupState()
        read_count = 0

        fake_lines = [
            "--- Backup -> Primary (appdata) ---\n",
            "Storage set to sftp://user@wt.example.ts.net/backups\n",
            "",  # readline returns empty string to trigger sleep
        ]
        line_idx = 0

        class FakeFile:
            def __init__(self, *args, **kwargs):
                pass

            def seek(self, *args):
                pass

            def readline(self):
                nonlocal line_idx, read_count
                if line_idx < len(fake_lines):
                    line = fake_lines[line_idx]
                    line_idx += 1
                    return line
                read_count += 1
                if read_count > 1:
                    raise KeyboardInterrupt("Stop test")
                return ""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        with patch("builtins.open", return_value=FakeFile()):
            with patch("time.sleep", side_effect=lambda s: None):
                with pytest.raises(KeyboardInterrupt):
                    duplicacy_exporter.tail_log_file(state, "/fake/log.txt")

        assert state.current_storage_target == "wt"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reopens_after_truncate(self, caplog):
        """tail_log_file detects copytruncate-style truncation and keeps tailing."""
        import duplicacy_exporter

        state = BackupState()
        processed = []
        original_process_line = state.process_line

        def counting_process_line(line):
            processed.append(line)
            original_process_line(line)

        state.process_line = counting_process_line

        real_sleep = time.sleep
        stat_polled = threading.Event()
        real_stat = os.stat

        def marking_stat(p, *args, **kwargs):
            stat_polled.set()
            return real_stat(p, *args, **kwargs)

        stop = threading.Event()

        def fake_sleep(seconds):
            if stop.is_set():
                raise KeyboardInterrupt
            real_sleep(0.01)

        def runner():
            try:
                duplicacy_exporter.tail_log_file(state, path)
            except KeyboardInterrupt:
                pass

        def reopened():
            return any("reopening" in r.getMessage() for r in caplog.records)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()

            with caplog.at_level(logging.INFO, logger="duplicacy-exporter"), \
                    patch("time.sleep", side_effect=fake_sleep), \
                    patch("duplicacy_exporter.os.stat", side_effect=marking_stat):
                tailer = threading.Thread(
                    target=runner,
                    daemon=True,
                )
                tailer.start()

                # Wait until the tailer is parked at EOF (its first stat
                # happens only after open + seek-to-end).
                assert stat_polled.wait(5), "tailer never reached its poll loop"

                with open(path, "a") as fh:
                    fh.write("first line\n")
                deadline = time.time() + 5
                while time.time() < deadline and "first line\n" not in processed:
                    real_sleep(0.01)
                assert "first line\n" in processed

                # copytruncate: truncate in place; append only after the
                # reopen so the assert pins the reopen, not a timing race.
                with open(path, "w") as fh:
                    fh.truncate(0)
                deadline = time.time() + 5
                while time.time() < deadline and not reopened():
                    real_sleep(0.01)
                assert reopened(), "truncation was not detected"

                with open(path, "a") as fh:
                    fh.write("second line\n")

                deadline = time.time() + 5
                while time.time() < deadline and "second line\n" not in processed:
                    real_sleep(0.01)
                assert "second line\n" in processed, (
                    "tailer went deaf after log truncation"
                )

                stop.set()
                tailer.join(5)
                assert not tailer.is_alive(), "tailer thread did not stop"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reopens_after_rotate(self):
        """tail_log_file detects create-mode rotation (inode change) and keeps tailing."""
        import duplicacy_exporter

        state = BackupState()
        processed = []
        original_process_line = state.process_line

        def counting_process_line(line):
            processed.append(line)
            original_process_line(line)

        state.process_line = counting_process_line

        real_sleep = time.sleep
        stat_polled = threading.Event()
        real_stat = os.stat

        def marking_stat(p, *args, **kwargs):
            stat_polled.set()
            return real_stat(p, *args, **kwargs)

        stop = threading.Event()

        def fake_sleep(seconds):
            if stop.is_set():
                raise KeyboardInterrupt
            real_sleep(0.01)

        def runner():
            try:
                duplicacy_exporter.tail_log_file(state, path)
            except KeyboardInterrupt:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()

            with patch("time.sleep", side_effect=fake_sleep), \
                    patch("duplicacy_exporter.os.stat", side_effect=marking_stat):
                tailer = threading.Thread(
                    target=runner,
                    daemon=True,
                )
                tailer.start()

                # Wait until the tailer is parked at EOF (its first stat
                # happens only after open + seek-to-end).
                assert stat_polled.wait(5), "tailer never reached its poll loop"

                with open(path, "a") as fh:
                    fh.write("first line\n")
                deadline = time.time() + 5
                while time.time() < deadline and "first line\n" not in processed:
                    real_sleep(0.01)
                assert "first line\n" in processed

                # create-mode rotation: rename away, create an empty
                # replacement (different inode). Either recovery path ends
                # parked at the start of the new file; a tailer pinned to the
                # old inode never sees what follows.
                os.rename(path, path + ".1")
                open(path, "w").close()
                with open(path, "a") as fh:
                    fh.write("second line\n")

                deadline = time.time() + 5
                while time.time() < deadline and "second line\n" not in processed:
                    real_sleep(0.01)
                assert "second line\n" in processed, (
                    "tailer stayed pinned to the rotated-away inode"
                )

                stop.set()
                tailer.join(5)
                assert not tailer.is_alive(), "tailer thread did not stop"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reopens_from_start_after_path_vanishes(self):
        """Content written into a recreated log file is not skipped."""
        import duplicacy_exporter

        state = BackupState()
        processed = []
        original_process_line = state.process_line

        def counting_process_line(line):
            processed.append(line)
            original_process_line(line)

        state.process_line = counting_process_line

        real_sleep = time.sleep
        real_stat = os.stat
        parked = threading.Event()

        def marking_stat(p, *args, **kwargs):
            parked.set()
            return real_stat(p, *args, **kwargs)

        stop = threading.Event()

        def fake_sleep(seconds):
            if stop.is_set():
                raise KeyboardInterrupt
            real_sleep(0.01)

        def runner():
            try:
                duplicacy_exporter.tail_log_file(state, path)
            except KeyboardInterrupt:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()

            with patch("time.sleep", side_effect=fake_sleep), \
                    patch("duplicacy_exporter.os.stat", side_effect=marking_stat):
                tailer = threading.Thread(target=runner, daemon=True)
                tailer.start()
                assert parked.wait(5), "tailer never reached its poll loop"

                with open(path, "a") as fh:
                    fh.write("first line\n")
                deadline = time.time() + 5
                while time.time() < deadline and "first line\n" not in processed:
                    real_sleep(0.01)
                assert "first line\n" in processed

                # Keep the path gone for several polls, then recreate it
                # already containing a line: the tailer must read it, not skip
                # it at the new file's end.
                os.rename(path, path + ".old")
                real_sleep(0.15)
                with open(path, "w") as fh:
                    fh.write("after gap\n")

                deadline = time.time() + 5
                while time.time() < deadline and "after gap\n" not in processed:
                    real_sleep(0.01)
                assert "after gap\n" in processed, (
                    "content of the recreated log file was skipped"
                )

                stop.set()
                tailer.join(5)
                assert not tailer.is_alive(), "tailer thread did not stop"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_stat_error_keeps_tailing_without_replay(self, caplog):
        """A transient stat error keeps tailing; no reopen, no replay, no loss."""
        import duplicacy_exporter

        state = BackupState()
        processed = []
        original_process_line = state.process_line

        def counting_process_line(line):
            processed.append(line)
            original_process_line(line)

        state.process_line = counting_process_line

        real_sleep = time.sleep
        real_stat = os.stat
        parked = threading.Event()
        stat_failed = threading.Event()
        fail_next_stat = threading.Event()

        def marking_stat(p, *args, **kwargs):
            parked.set()
            if fail_next_stat.is_set():
                fail_next_stat.clear()
                stat_failed.set()
                raise PermissionError(13, "transient stat error")
            return real_stat(p, *args, **kwargs)

        stop = threading.Event()

        def fake_sleep(seconds):
            if stop.is_set():
                raise KeyboardInterrupt
            real_sleep(0.01)

        def runner():
            try:
                duplicacy_exporter.tail_log_file(state, path)
            except KeyboardInterrupt:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()

            with caplog.at_level(logging.INFO, logger="duplicacy-exporter"), \
                    patch("time.sleep", side_effect=fake_sleep), \
                    patch("duplicacy_exporter.os.stat", side_effect=marking_stat):
                tailer = threading.Thread(
                    target=runner,
                    daemon=True,
                )
                tailer.start()
                assert parked.wait(5), "tailer never reached its poll loop"

                with open(path, "a") as fh:
                    fh.write("first line\n")
                deadline = time.time() + 5
                while time.time() < deadline and "first line\n" not in processed:
                    real_sleep(0.01)
                assert "first line\n" in processed

                fail_next_stat.set()
                assert stat_failed.wait(5), "stat error was never injected"

                with open(path, "a") as fh:
                    fh.write("second line\n")
                deadline = time.time() + 5
                while time.time() < deadline and "second line\n" not in processed:
                    real_sleep(0.01)
                assert "second line\n" in processed, "tailer stopped after a stat error"
                assert processed.count("first line\n") == 1, "stat error caused a replay"
                assert not any(
                    "reopening" in r.getMessage() for r in caplog.records
                ), "stat error caused a reopen"

                stop.set()
                tailer.join(5)
                assert not tailer.is_alive(), "tailer thread did not stop"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_keeps_lines_written_right_after_copytruncate(self):
        """A backup that starts in the same second as copytruncate keeps its header."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()
            with _RealFileTailer(path) as t:
                t.park()  # parked at EOF of the empty file
                t.release()
                with open(path, "a") as fh:
                    fh.write("x" * 200 + "\n")
                t.wait_for("x" * 200 + "\n")

                # copytruncate, then the next run writes its first lines
                # before the tailer polls again.
                t.park()
                with open(path, "r+") as fh:
                    fh.truncate(0)
                with open(path, "a") as fh:
                    fh.write("--- Backup -> Primary (appdata) ---\n")
                    fh.write("Storage set to s3://bucket\n")
                t.release()

                t.wait_for("Storage set to s3://bucket\n")
                assert "--- Backup -> Primary (appdata) ---\n" in t.processed
                assert t.state.in_backup
                assert t.state.current_snapshot == "appdata"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reads_old_file_to_the_end_after_rename(self):
        """Lines written to the renamed file before the switch are not lost."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()
            with _RealFileTailer(path) as t:
                t.park()
                with open(path, "a") as writer:
                    t.release()
                    writer.write("first line\n")
                    writer.flush()
                    t.wait_for("first line\n")

                    # Rename rotation while the writer still holds the old
                    # file and finishes its run there.
                    t.park()
                    os.rename(path, path + ".1")
                    open(path, "w").close()
                    writer.write("Backup for /data at revision 7 completed\n")
                    writer.flush()
                    t.release()

                t.wait_for("Backup for /data at revision 7 completed\n")
                with open(path, "a") as fh:
                    fh.write("new file line\n")
                t.wait_for("new file line\n")
                assert t.processed.count("first line\n") == 1

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_partial_truncate_rereads_from_start(self, caplog):
        """A same-inode shrink restarts at byte 0, as `tail -F` does.

        stat cannot tell a kept prefix from new writes after a truncate to 0.
        logrotate always truncates to 0, so the tailer treats every byte left
        in the file as new. A manual partial truncate re-reads its kept prefix.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()
            with caplog.at_level(logging.INFO, logger="duplicacy-exporter"), \
                    _RealFileTailer(path) as t:
                t.park()
                t.release()
                with open(path, "a") as fh:
                    fh.write("first line\nsecond line\n")
                t.wait_for("second line\n")

                t.park()
                with open(path, "r+") as fh:
                    fh.truncate(len("first line\n"))
                t.release()

                with open(path, "a") as fh:
                    fh.write("third line\n")
                t.wait_for("third line\n")
                assert t.processed == [
                    "first line\n", "second line\n", "first line\n", "third line\n",
                ]
                assert any("truncated, reopening from the start" in r.getMessage()
                           for r in caplog.records)

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_joins_a_line_written_in_two_parts(self):
        """A line the writer flushes in two parts is processed once, whole."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            open(path, "w").close()
            with _RealFileTailer(path) as t:
                t.park()
                with open(path, "a") as fh:
                    fh.write("Backup for /data at ")
                t.release()
                # Let the tailer read the fragment and go idle at EOF.
                t.park()
                with open(path, "a") as fh:
                    fh.write("revision 7 completed\n")
                t.release()

                t.wait_for("Backup for /data at revision 7 completed\n")
                assert "Backup for /data at " not in t.processed

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_reads_a_late_file_from_the_start(self):
        """A log file created after the exporter started is read from byte 0."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "duplicacy.log")
            with _RealFileTailer(path) as t:
                t._real_sleep(0.05)  # the tailer is waiting for the file
                with open(path, "w") as fh:
                    fh.write("--- Backup -> Primary (appdata) ---\n")
                t.wait_for("--- Backup -> Primary (appdata) ---\n")

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_tail_log_file_generic_exception(self):
        """tail_log_file retries on generic exceptions."""
        import duplicacy_exporter

        state = BackupState()
        call_count = 0

        def fake_open(*args, **kwargs):
            raise PermissionError("denied")

        def fake_sleep(seconds):
            nonlocal call_count
            call_count += 1
            if call_count >= 1:
                raise KeyboardInterrupt("Stop test")

        with patch("builtins.open", side_effect=fake_open):
            with patch("time.sleep", side_effect=fake_sleep):
                with pytest.raises(KeyboardInterrupt):
                    duplicacy_exporter.tail_log_file(state, "/fake/log.txt")

        assert call_count >= 1


# =========================================================================
# main()
# =========================================================================

class TestMain:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "log_tail")
    @patch("duplicacy_exporter.LOG_FILE", "")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    @patch("duplicacy_exporter.PERSIST_ENABLED", False)  # count only the tailer/poller threads
    def test_main_log_tail_docker_mode(self):
        """main() in log_tail mode starts docker tailer thread."""
        import duplicacy_exporter

        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()

        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch.object(duplicacy_exporter, "tail_docker_logs"):
                with patch("threading.Thread") as thread_mock:
                    thread_instance = MagicMock()
                    thread_mock.return_value = thread_instance
                    duplicacy_exporter.main()
                    thread_instance.start.assert_called_once()

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "log_tail")
    @patch("duplicacy_exporter.LOG_FILE", "/some/file.log")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    @patch("duplicacy_exporter.PERSIST_ENABLED", False)  # count only the tailer/poller threads
    def test_main_log_tail_file_mode(self):
        """main() in log_tail mode with LOG_FILE starts file tailer."""
        import duplicacy_exporter

        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()

        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch("threading.Thread") as thread_mock:
                thread_instance = MagicMock()
                thread_mock.return_value = thread_instance
                duplicacy_exporter.main()
                thread_instance.start.assert_called_once()

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "webhook")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    def test_main_webhook_mode(self):
        """main() in webhook mode does not start tailer thread."""
        import duplicacy_exporter

        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()

        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            duplicacy_exporter.main()
            server_mock.serve_forever.assert_called_once()


# =========================================================================
# _load_last_timestamp (legacy cursor migration)
# =========================================================================

class TestTimestampPersistence:
    def test_load_returns_value_from_file(self, tmp_path):
        ts_file = tmp_path / "ts"
        ts_file.write_text("1234567890.123456\n")
        with patch("duplicacy_exporter.TIMESTAMP_FILE", str(ts_file)):
            assert _load_last_timestamp() == pytest.approx(1234567890.123456)

    def test_load_returns_zero_when_file_missing(self, tmp_path):
        with patch("duplicacy_exporter.TIMESTAMP_FILE", str(tmp_path / "nonexistent")):
            assert _load_last_timestamp() == 0.0

    def test_load_returns_zero_on_invalid_content(self, tmp_path):
        ts_file = tmp_path / "ts"
        ts_file.write_text("not-a-number\n")
        with patch("duplicacy_exporter.TIMESTAMP_FILE", str(ts_file)):
            assert _load_last_timestamp() == 0.0

    def test_load_ignores_non_finite(self, tmp_path):
        ts_file = tmp_path / "ts"
        ts_file.write_text("nan\n")
        with patch("duplicacy_exporter.TIMESTAMP_FILE", str(ts_file)):
            assert _load_last_timestamp() == 0.0


# =========================================================================
# tail_docker_logs (mocked)
# =========================================================================

def _make_docker_frame(stream_type: int, payload: bytes) -> bytes:
    """Build a Docker multiplexed stream frame.

    Format: [stream_type(1)] [0(3)] [size(4 big-endian)] [payload]
    """
    header = bytes([stream_type, 0, 0, 0]) + len(payload).to_bytes(4, "big")
    return header + payload


class _FakeDockerResponse:
    """Simulate a Docker Engine API streamed response with multiplexed frames."""

    def __init__(self, frames_bytes, status=200):
        self.status = status
        self._buf = frames_bytes
        self._pos = 0

    def read1(self, sz):
        chunk = self._buf[self._pos:self._pos + sz]
        self._pos += len(chunk)
        return chunk

    def read(self):
        return self._buf


class _FakeConn:
    """Fake HTTP connection that returns a preset response, then raises."""

    def __init__(self, resp):
        self._resp = resp
        self._called = False

    def request(self, *args, **kwargs):
        pass

    def getresponse(self):
        if self._called:
            raise ConnectionError("stop-after-one-iteration")
        self._called = True
        return self._resp


class TestTailDockerLogsMocked:
    """Test tail_docker_logs by replacing its internal _UnixConn class."""

    def _run_tail(self, state, container, frames_bytes, last_ts=0.0,
                  max_buf=None, resp_status=200):
        """Helper: run tail_docker_logs with a fake connection.

        Replaces the _UnixConn class inside tail_docker_logs by
        monkey-patching the function's code: we wrap it so that the
        locally-defined _UnixConn is replaced before the while-loop runs.
        Instead we use a simpler approach: patch http.client.HTTPConnection
        methods and socket.socket, and make request() raise on the 2nd call
        so the outer while-loop breaks into the except branch where
        time.sleep raises KeyboardInterrupt.
        """
        resp = _FakeDockerResponse(frames_bytes, status=resp_status)
        call_count = 0

        def fake_request(self_conn, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise ConnectionError("stop-after-one-iteration")

        def fake_getresponse(self_conn):
            return resp

        patches = [
            patch("duplicacy_exporter._load_last_timestamp", return_value=last_ts),
            patch("socket.socket"),
            patch("http.client.HTTPConnection.request", fake_request),
            patch("http.client.HTTPConnection.getresponse", fake_getresponse),
            patch("time.sleep", side_effect=KeyboardInterrupt("stop")),
        ]
        if max_buf is not None:
            patches.append(patch("duplicacy_exporter.MAX_LOG_BUFFER", max_buf))

        for p in patches:
            p.start()
        try:
            tail_docker_logs(state, container)
        except KeyboardInterrupt:
            pass
        finally:
            for p in patches:
                p.stop()

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_processes_docker_frames(self):
        """Frames with valid log lines are parsed and processed."""
        state = BackupState()

        line1 = b"2024-03-15T10:30:00.100000000Z --- Backup -> Primary (appdata) ---\n"
        line2 = b"2024-03-15T10:30:01.200000000Z Storage set to sftp://user@wt.example.ts.net/backups\n"
        frames = _make_docker_frame(1, line1) + _make_docker_frame(1, line2)

        self._run_tail(state, "test-container", frames)

        assert state.current_storage_target == "wt"
        assert state.in_backup is True

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_non_200_response_triggers_retry(self):
        """Non-200 Docker API response triggers the retry path."""
        state = BackupState()
        self._run_tail(state, "missing-container", b"no such container",
                       resp_status=404)

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_skips_already_seen_timestamps(self):
        """Lines with timestamps <= last_ts are skipped."""
        state = BackupState()

        old_line = b"2024-03-15T10:00:00.000000000Z Old line should be skipped\n"
        new_line = b"2024-03-15T12:00:00.000000000Z --- Backup -> Primary (freshdata) ---\n"
        frames = _make_docker_frame(1, old_line) + _make_docker_frame(1, new_line)

        # last_ts between old and new line timestamps
        self._run_tail(state, "test-container", frames, last_ts=1710500400.0)

        assert state.current_snapshot == "freshdata"

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_buffer_overflow_discards_data(self):
        """Buffer exceeding MAX_LOG_BUFFER is discarded."""
        state = BackupState()

        big_payload = b"2024-03-15T10:30:00.000000000Z " + b"X" * 100 + b"\n"
        frames = _make_docker_frame(1, big_payload)

        self._run_tail(state, "test-container", frames, max_buf=16)

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_connection_error_retries(self):
        """Socket connection failure triggers retry loop."""
        state = BackupState()

        with patch("duplicacy_exporter._load_last_timestamp", return_value=0.0), \
             patch("socket.socket"), \
             patch("http.client.HTTPConnection.request",
                   side_effect=ConnectionRefusedError("refused")), \
             patch("time.sleep", side_effect=KeyboardInterrupt("stop")):
            try:
                tail_docker_logs(state, "test-container")
            except KeyboardInterrupt:
                pass

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_resumes_from_persisted_timestamp(self):
        """When last_ts > 0, the resume log path is taken."""
        state = BackupState()
        # Empty response, just verifying the resume-from-timestamp path
        self._run_tail(state, "test-container", b"", last_ts=999999.0)

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.REPLAY_HOURS", 1)
    def test_advances_cursor_on_new_lines(self):
        """New timestamped lines advance the in-memory cursor (saved with the
        metrics in one checkpoint, never in a file of its own)."""
        state = BackupState()

        line = b"2024-03-15T10:30:00.100000000Z some log line\n"
        self._run_tail(state, "test-container", _make_docker_frame(1, line))

        assert state.cursor_ns == 1710498600_100000000


# =========================================================================
# __main__ guard
# =========================================================================

class TestMainGuard:
    def test_main_guard(self):
        """Verify __name__ == '__main__' calls main()."""
        import duplicacy_exporter
        with patch.object(duplicacy_exporter, "main") as mock_main:
            exec(
                compile(
                    "if __name__ == '__main__': main()",
                    "<test>",
                    "exec",
                ),
                {"__name__": "__main__", "main": mock_main},
            )
            mock_main.assert_called_once()


# =========================================================================
# Issue duplicacy-ha#9: backup differentiation (new in v0.4.0)
# =========================================================================

class TestBasename:
    def test_empty(self):
        assert _basename("") == ""

    def test_simple_posix(self):
        assert _basename("/mnt/photos") == "photos"

    def test_trailing_slash(self):
        assert _basename("/mnt/photos/") == "photos"

    def test_windows_separator(self):
        assert _basename("C:\\Users\\gchen\\repo") == "repo"

    def test_single_component(self):
        assert _basename("repo") == "repo"


class TestWebhookDifferentiation:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_directory_used_when_no_id(self):
        """With no id field, the source directory differentiates the backup."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "computer": "mac-mini",
            "directory": "/Users/gchen/photos",
            "storage": "sftp://user@wt.example.ts.net/path",
            "result": "success",
            "start_time": 1000,
            "end_time": 1600,
        }
        handler.handle(payload)
        labels = ("photos", "wt", "mac-mini")
        assert last_exit_code.labels(*labels)._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_two_backups_one_machine_stay_distinct(self):
        """Two Web UI backups on one machine (no id) must not collapse (issue #9)."""
        state = BackupState()
        handler = WebhookHandler(state)
        base = {
            "computer": "mac-mini",
            "storage": "sftp://user@wt.example.ts.net/path",
            "result": "success",
            "start_time": 1000,
            "end_time": 1600,
        }
        handler.handle({**base, "directory": "/srv/docs"})
        handler.handle({**base, "directory": "/srv/photos"})
        assert last_exit_code.labels("docs", "wt", "mac-mini")._value.get() == 0.0
        assert last_exit_code.labels("photos", "wt", "mac-mini")._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_explicit_id_takes_precedence(self):
        """An explicit id field wins over directory."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "id": "explicit",
            "directory": "/srv/ignored",
            "storage": "sftp://user@wt.example.ts.net/path",
            "computer": "mac-mini",
            "result": "success",
            "start_time": 0,
            "end_time": 0,
        }
        handler.handle(payload)
        assert last_exit_code.labels("explicit", "wt", "mac-mini")._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_name_field_used(self):
        """The 'name' field is honoured when present (no id)."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = {
            "name": "byname",
            "storage": "sftp://user@wt.example.ts.net/path",
            "computer": "mac-mini",
            "result": "success",
            "start_time": 0,
            "end_time": 0,
        }
        handler.handle(payload)
        assert last_exit_code.labels("byname", "wt", "mac-mini")._value.get() == 0.0


class TestSnapshotIdEnv:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.SNAPSHOT_ID", "envsnap")
    def test_env_seeds_snapshot(self):
        """SNAPSHOT_ID env seeds current_snapshot so stock-CLI summaries resolve."""
        state = BackupState()
        assert state.current_snapshot == "envsnap"
        state.process_line("Storage set to sftp://user@wt.example.ts.net/backups")
        state.process_line("Backup for /data at revision 7 completed")
        labels = ("envsnap", "wt", "testmachine")
        assert last_revision.labels(*labels)._value.get() == 7.0


class TestDiagnostics:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_backups_seen_increments_even_when_unlabelled(self):
        """A completed backup bumps the counter even if it can't be labelled."""
        before = backups_seen._value.get()
        state = BackupState()
        state.current_snapshot = ""  # unresolved -> labels drop, but still "seen"
        state.process_line("Backup for /data at revision 1 completed")
        assert backups_seen._value.get() == before + 1

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    def test_last_activity_updated(self):
        state = BackupState()
        state.process_line("some idle line", log_time=12345.0)
        assert exporter_last_activity_ts._value.get() == 12345.0


class TestMainMachineWarning:
    @patch("duplicacy_exporter.MACHINE_NAME", "")
    @patch("duplicacy_exporter.MODE", "log_tail")
    @patch("duplicacy_exporter.LOG_FILE", "")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    def test_main_warns_when_machine_name_unset(self):
        """log_tail with no MACHINE_NAME emits a startup warning."""
        import duplicacy_exporter
        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch.object(duplicacy_exporter, "tail_docker_logs"):
                with patch("threading.Thread"):
                    with patch.object(duplicacy_exporter.logger, "warning") as warn:
                        duplicacy_exporter.main()
                        assert any(
                            "MACHINE_NAME is not set" in str(c.args[0])
                            for c in warn.call_args_list
                        )


# =========================================================================
# _get_first (v0.5.0)
# =========================================================================

class TestGetFirst:
    def test_returns_first_present(self):
        assert _get_first({"a": 5, "b": 9}, "a", "b") == 5

    def test_skips_missing_key(self):
        assert _get_first({"b": 9}, "a", "b") == 9

    def test_skips_none_value(self):
        """A present-but-None value is treated as absent."""
        assert _get_first({"a": None, "b": 9}, "a", "b") == 9

    def test_default_when_all_absent(self):
        assert _get_first({}, "a", "b") == 0

    def test_custom_default(self):
        assert _get_first({}, "a", default=-1) == -1

    def test_zero_is_returned_not_skipped(self):
        """0 is a real value and must be returned (not treated like None)."""
        assert _get_first({"a": 0}, "a", default=99) == 0

    def test_upload_chunk_size_preferred_over_legacy(self):
        """The real `upload_chunk_size` wins over the buggy `uploaded_chunk_size`."""
        payload = {"upload_chunk_size": 123, "uploaded_chunk_size": 999}
        assert _get_first(payload, "upload_chunk_size", "uploaded_chunk_size") == 123


# =========================================================================
# Webhook with the real Duplicacy Web UI report payload (v0.5.0)
# =========================================================================

class TestWebhookRealPayload:
    """Drive the handler with the canonical 26-field report_url payload."""

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_real_payload_sets_nonzero_byte_metrics(self):
        state = BackupState()
        handler = WebhookHandler(state)
        payload = _load_webui_report()
        handler.handle(payload)

        # snapshot_id falls back to the directory basename ("photos").
        labels = ("photos", "nas", "mac-mini")
        # The real field is upload_chunk_size (no "d"); the old code read
        # uploaded_chunk_size and always recorded 0. Assert it is non-zero now.
        assert last_bytes_uploaded.labels(*labels)._value.get() == 104857600.0
        assert last_files_size.labels(*labels)._value.get() == 10737418240.0
        assert last_chunks_size.labels(*labels)._value.get() == 5368709120.0
        assert last_exit_code.labels(*labels)._value.get() == 0.0
        assert last_files_total.labels(*labels)._value.get() == 8500.0
        assert last_duration.labels(*labels)._value.get() == 600.0

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_real_payload_result_capitalized_success(self):
        """Duplicacy reports `result: "Success"` (capitalized) -> exit_code 0."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = _load_webui_report()
        assert payload["result"] == "Success"
        handler.handle(payload)
        labels = ("photos", "nas", "mac-mini")
        assert last_exit_code.labels(*labels)._value.get() == 0.0

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_real_payload_result_capitalized_error(self):
        """`result: "Error"` (capitalized) -> exit_code 1."""
        state = BackupState()
        handler = WebhookHandler(state)
        payload = _load_webui_report()
        payload["result"] = "Error"
        payload["directory"] = "/Users/gchen/errored"
        handler.handle(payload)
        labels = ("errored", "nas", "mac-mini")
        assert last_exit_code.labels(*labels)._value.get() == 1.0

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_two_directories_distinct_series(self):
        """Two backups differing only by `directory` produce distinct series."""
        state = BackupState()
        handler = WebhookHandler(state)
        base = _load_webui_report()

        a = dict(base, directory="/srv/alpha")
        b = dict(base, directory="/srv/beta")
        handler.handle(a)
        handler.handle(b)

        assert last_chunks_size.labels(
            "alpha", "nas", "mac-mini")._value.get() == 5368709120.0
        assert last_chunks_size.labels(
            "beta", "nas", "mac-mini")._value.get() == 5368709120.0

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    def test_missing_directory_warns(self):
        """A payload without `directory` warns that backups can't be told apart."""
        import duplicacy_exporter
        state = BackupState()
        handler = WebhookHandler(state)
        payload = _load_webui_report()
        del payload["directory"]
        with patch.object(duplicacy_exporter.logger, "warning") as warn:
            handler.handle(payload)
        assert any("no 'directory'" in str(c.args[0]) for c in warn.call_args_list)


# =========================================================================
# Poller parsers (v0.5.0) -- grounded in real duplicacy CLI output
# =========================================================================
#
# Sample output captured from the duplicacy source format strings
# (src/duplicacy_snapshotmanager.go + duplicacy_log.go). With `-log`, every
# line is prefixed by "<ts> <LEVEL> <LOGID> ".

LIST_SAMPLE = (
    "2025-10-15 12:49:01.234 INFO SNAPSHOT_INFO Snapshot photos revision 1 created at 2024-09-01 03:00\n"
    "2025-10-15 12:49:01.240 INFO SNAPSHOT_INFO Snapshot photos revision 2 created at 2024-09-02 03:00\n"
    "2025-10-15 12:49:01.250 INFO SNAPSHOT_INFO Snapshot photos revision 5 created at 2024-09-05 03:00 tag1 -threads 4\n"
    "2025-10-15 12:49:01.260 INFO SNAPSHOT_INFO Snapshot docs revision 3 created at 2024-09-05 04:00\n"
)

CHECK_SAMPLE = (
    "2025-10-15 13:00:00.000 INFO SNAPSHOT_CHECK Listing all chunks\n"
    "2025-10-15 13:00:05.000 INFO SNAPSHOT_CHECK 2 snapshots and 8 revisions\n"
    "2025-10-15 13:00:05.100 INFO SNAPSHOT_CHECK Total chunk size is 5,120M in 1280 chunks\n"
    "2025-10-15 13:00:05.200 INFO SNAPSHOT_CHECK All chunks referenced by snapshot photos at revision 5 exist\n"
)


class TestParsePrettySize:
    def test_plain_bytes(self):
        assert _parse_pretty_size("500") == 500

    def test_kilobytes(self):
        assert _parse_pretty_size("512K") == 512 * 1024

    def test_comma_grouped_kilobytes(self):
        # PrettyNumber "204,800K" == 200 MiB
        assert _parse_pretty_size("204,800K") == 200 * 1024 ** 2

    def test_comma_grouped_megabytes(self):
        # PrettyNumber "5,120M" == 5 GiB exactly
        assert _parse_pretty_size("5,120M") == 5 * 1024 ** 3

    def test_gigabytes(self):
        assert _parse_pretty_size("1500G") == 1500 * 1024 ** 3

    def test_decimal_form_tolerated(self):
        assert _parse_pretty_size("5.6G") == pytest.approx(5.6 * 1024 ** 3)

    def test_strips_whitespace(self):
        assert _parse_pretty_size("  4K ") == 4096


class TestParseListOutput:
    def test_counts_and_last_revision(self):
        parsed = _parse_list_output(LIST_SAMPLE)
        assert parsed["photos"] == (3, 5)
        assert parsed["docs"] == (1, 3)

    def test_ignores_unrelated_lines(self):
        text = "random log line\n" + LIST_SAMPLE + "another line\n"
        parsed = _parse_list_output(text)
        assert set(parsed) == {"photos", "docs"}

    def test_empty_output(self):
        assert _parse_list_output("") == {}

    def test_without_log_prefix(self):
        """Bare lines (no `-log` timestamp prefix) also parse."""
        text = "Snapshot home revision 7 created at 2024-01-01 00:00\n"
        assert _parse_list_output(text) == {"home": (1, 7)}


class TestParseCheckStats:
    def test_total_chunks_and_bytes(self):
        chunks, total_bytes = _parse_check_stats(CHECK_SAMPLE)
        assert chunks == 1280
        assert total_bytes == 5 * 1024 ** 3

    def test_plain_bytes_summary(self):
        text = "INFO SNAPSHOT_CHECK Total chunk size is 900 in 3 chunks\n"
        chunks, total_bytes = _parse_check_stats(text)
        assert chunks == 3
        assert total_bytes == 900

    def test_missing_summary_raises(self):
        with pytest.raises(ValueError):
            _parse_check_stats("nothing useful here\n")


# =========================================================================
# StoragePoller cycle (v0.5.0)
# =========================================================================

class TestStoragePoller:
    @patch("duplicacy_exporter.MACHINE_NAME", "pollhost")
    def test_successful_cycle_sets_metrics(self):
        repo = {"path": "/repo/photos", "storage": "nas"}
        poller = StoragePoller([repo], interval=1)

        def fake_run(cmd, **kwargs):
            result = MagicMock()
            if "list" in cmd:
                result.stdout = LIST_SAMPLE
            else:
                result.stdout = CHECK_SAMPLE
            result.returncode = 0
            return result

        before_errors = poller_errors_total._value.get()
        with patch("duplicacy_exporter.subprocess.run", side_effect=fake_run):
            poller.run_once()

        assert storage_total_chunks.labels("nas", "pollhost")._value.get() == 1280.0
        assert storage_total_size.labels("nas", "pollhost")._value.get() == float(5 * 1024 ** 3)
        assert snapshot_revisions.labels("photos", "nas", "pollhost")._value.get() == 3.0
        assert snapshot_last_revision.labels("photos", "nas", "pollhost")._value.get() == 5.0
        assert poller_last_success_ts._value.get() > 0
        assert poller_errors_total._value.get() == before_errors  # no errors

    @patch("duplicacy_exporter.MACHINE_NAME", "pollhost")
    def test_cycle_with_explicit_snapshot_id(self):
        """A configured snapshot_id passes -id to both commands (no -all)."""
        repo = {"path": "/repo/x", "storage": "wt", "snapshot_id": "photos"}
        poller = StoragePoller([repo], interval=1)
        seen_cmds = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            result = MagicMock()
            result.stdout = LIST_SAMPLE if "list" in cmd else CHECK_SAMPLE
            result.returncode = 0
            return result

        with patch("duplicacy_exporter.subprocess.run", side_effect=fake_run):
            poller.run_once()

        list_cmd = next(c for c in seen_cmds if "list" in c)
        assert "-id" in list_cmd and "photos" in list_cmd
        assert "-all" not in list_cmd

    @patch("duplicacy_exporter.MACHINE_NAME", "pollhost")
    def test_error_cycle_increments_error_counter(self):
        """A subprocess failure increments the error counter and does not raise."""
        repo = {"path": "/repo/broken", "storage": "wt"}
        poller = StoragePoller([repo], interval=1)
        before_errors = poller_errors_total._value.get()
        before_success = poller_last_success_ts._value.get()

        with patch("duplicacy_exporter.subprocess.run",
                   side_effect=FileNotFoundError("duplicacy: not found")):
            poller.run_once()  # must not raise

        assert poller_errors_total._value.get() == before_errors + 1
        # success timestamp must NOT advance on a failed cycle
        assert poller_last_success_ts._value.get() == before_success

    @patch("duplicacy_exporter.MACHINE_NAME", "pollhost")
    def test_parse_error_increments_error_counter(self):
        """Garbled check output (no summary line) is counted as an error."""
        repo = {"path": "/repo/x", "storage": "wt"}
        poller = StoragePoller([repo], interval=1)
        before_errors = poller_errors_total._value.get()

        def fake_run(cmd, **kwargs):
            result = MagicMock()
            result.stdout = LIST_SAMPLE if "list" in cmd else "garbage\n"
            result.returncode = 0
            return result

        with patch("duplicacy_exporter.subprocess.run", side_effect=fake_run):
            poller.run_once()

        assert poller_errors_total._value.get() == before_errors + 1

    @patch("duplicacy_exporter.MACHINE_NAME", "")
    @patch("duplicacy_exporter.socket.gethostname", return_value="resolved-host")
    def test_machine_falls_back_to_hostname(self, _gethostname):
        """With no MACHINE_NAME, the poller uses socket.gethostname()."""
        poller = StoragePoller([], interval=1)
        assert poller.machine == "resolved-host"

    @patch("duplicacy_exporter.MACHINE_NAME", "pollhost")
    def test_run_forever_single_cycle_then_stop(self):
        """run_forever runs a cycle then sleeps; stop via the sleep call."""
        repo = {"path": "/repo/x", "storage": "wt"}
        poller = StoragePoller([repo], interval=1)

        def fake_run(cmd, **kwargs):
            result = MagicMock()
            result.stdout = LIST_SAMPLE if "list" in cmd else CHECK_SAMPLE
            result.returncode = 0
            return result

        with patch("duplicacy_exporter.subprocess.run", side_effect=fake_run):
            with patch("duplicacy_exporter.time.sleep",
                       side_effect=KeyboardInterrupt("stop")):
                with pytest.raises(KeyboardInterrupt):
                    poller.run_forever()


# =========================================================================
# _load_poller_repositories (v0.5.0)
# =========================================================================

class TestLoadPollerRepositories:
    def test_empty_env(self):
        with patch.dict("os.environ", {}, clear=True):
            assert _load_poller_repositories() == []

    def test_valid_json_list(self):
        env = {"POLLER_REPOSITORIES": '[{"path": "/repo", "storage": "wt"}]'}
        with patch.dict("os.environ", env, clear=False):
            assert _load_poller_repositories() == [{"path": "/repo", "storage": "wt"}]

    def test_invalid_json(self):
        env = {"POLLER_REPOSITORIES": "not-json{"}
        with patch.dict("os.environ", env, clear=False):
            assert _load_poller_repositories() == []

    def test_non_list_json(self):
        env = {"POLLER_REPOSITORIES": '{"path": "/repo"}'}
        with patch.dict("os.environ", env, clear=False):
            assert _load_poller_repositories() == []


# =========================================================================
# main() wires the poller only when enabled (v0.5.0)
# =========================================================================

class TestMainPoller:
    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "webhook")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    @patch("duplicacy_exporter.POLLER_ENABLED", True)
    @patch("duplicacy_exporter.PERSIST_ENABLED", False)  # count only the tailer/poller threads
    def test_main_starts_poller_when_enabled(self):
        import duplicacy_exporter
        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch.object(duplicacy_exporter, "_load_poller_repositories",
                              return_value=[{"path": "/repo", "storage": "wt"}]):
                with patch("threading.Thread") as thread_mock:
                    thread_instance = MagicMock()
                    thread_mock.return_value = thread_instance
                    duplicacy_exporter.main()
                    thread_instance.start.assert_called_once()

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "webhook")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    @patch("duplicacy_exporter.POLLER_ENABLED", True)
    def test_main_warns_when_poller_enabled_but_no_repos(self):
        import duplicacy_exporter
        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch.object(duplicacy_exporter, "_load_poller_repositories",
                              return_value=[]):
                with patch.object(duplicacy_exporter.logger, "warning") as warn:
                    duplicacy_exporter.main()
                    assert any(
                        "POLLER_ENABLED is set but" in str(c.args[0])
                        for c in warn.call_args_list
                    )

    @patch("duplicacy_exporter.MACHINE_NAME", "testmachine")
    @patch("duplicacy_exporter.MODE", "webhook")
    @patch("duplicacy_exporter.LISTEN_PORT", 0)
    @patch("duplicacy_exporter.POLLER_ENABLED", False)
    def test_main_does_not_start_poller_when_disabled(self):
        """Default (disabled): the poller loader is never even consulted."""
        import duplicacy_exporter
        server_mock = MagicMock()
        server_mock.serve_forever.side_effect = KeyboardInterrupt()
        with patch.object(duplicacy_exporter, "HTTPServer", return_value=server_mock):
            with patch.object(duplicacy_exporter, "_load_poller_repositories") as loader:
                duplicacy_exporter.main()
                loader.assert_not_called()


class TestBackupSkipped:
    """A backup that leaves files out still exits 0; the summary line is the only signal."""

    @pytest.mark.parametrize("line,dirs,files", [
        ("238 files were not included due to access errors", None, "238"),
        ("1 file was not included due to access errors", None, "1"),
        ("1 directory and 1240 files were not included due to access errors", "1", "1240"),
        ("2 directories were not included due to access errors", "2", None),
        ("2026-11-10 00:47:16.859 WARN BACKUP_SKIPPED 3 files were not included due to access errors",
         None, "3"),
    ])
    def test_regex_variants(self, line, dirs, files):
        m = RE_BACKUP_SKIPPED.search(line)
        assert m is not None
        assert m.group("dirs") == dirs
        assert m.group("files") == files

    @pytest.mark.parametrize("line", [
        "Skipped chunk 3 size 1024, 1.0KB/s 00:00:01 1.0%",
        "Skipped non-regular file app/docker.sock",
        "File app/cache/f1 cannot be opened",
        "were not included due to access errors",
    ])
    def test_regex_ignores_other_lines(self, line):
        m = RE_BACKUP_SKIPPED.search(line)
        assert m is None or not (m.group("files") or m.group("dirs"))

    def test_real_log_sets_count_and_next_backup_reads_zero(self):
        state = BackupState()
        for line in (FIXTURES / "backup_with_skips.log").read_text().splitlines():
            state.process_line(line)
        appdata = ("appdata", "s3", "host1")
        system = ("system", "s3", "host1")
        assert last_files_skipped.labels(*appdata)._value.get() == 238.0
        assert last_directories_skipped.labels(*appdata)._value.get() == 0.0
        assert last_exit_code.labels(*appdata)._value.get() == 0.0
        assert last_files_skipped.labels(*system)._value.get() == 0.0
        assert last_directories_skipped.labels(*system)._value.get() == 0.0

    def test_clean_backup_resets_previous_count(self):
        state = BackupState()
        lines = [
            "--- Backup -> Primary (home) ---",
            "DUPLICACY_META snapshot_id=home machine=host2",
            "Storage set to minio://garage@s3.example.net:9000/b/host2/home",
            "Backup for /local_home at revision 194 completed",
            "1 directory and 2 files were not included due to access errors",
        ]
        for line in lines:
            state.process_line(line)
        labels = ("home", "s3", "host2")
        assert last_files_skipped.labels(*labels)._value.get() == 2.0
        assert last_directories_skipped.labels(*labels)._value.get() == 1.0
        for line in lines[:4]:
            state.process_line(line.replace("194", "195"))
        assert last_files_skipped.labels(*labels)._value.get() == 0.0
        assert last_directories_skipped.labels(*labels)._value.get() == 0.0

    def test_skipped_line_without_labels_ignored(self):
        state = BackupState()
        state.current_snapshot = ""
        state.current_storage_target = ""
        state.process_line("238 files were not included due to access errors")

    def test_skipped_metrics_are_persisted(self):
        from duplicacy_exporter import PERSISTED_METRICS
        assert PERSISTED_METRICS["duplicacy_backup_last_files_skipped"] is last_files_skipped
        assert PERSISTED_METRICS["duplicacy_backup_last_directories_skipped"] is last_directories_skipped
