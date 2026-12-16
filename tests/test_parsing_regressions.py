"""Regression tests for timestamp parsing and CLI log regexes."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from duplicacy_exporter import (  # noqa: E402
    RE_BACKUP_END,
    RE_SECTION_HEADER,
    RE_STATS_TIME,
    BackupState,
    _parse_docker_timestamp,
    _parse_docker_timestamp_ns,
    _parse_duration,
    last_duration,
    last_revision,
)


class TestDockerTimestamp:
    def test_nanoseconds_kept_exactly(self):
        ts, rest = _parse_docker_timestamp_ns(
            "2024-03-15T10:30:00.123456789Z hello world")
        assert ts == 1710498600_123456789
        assert rest == "hello world"

    def test_trimmed_fraction(self):
        # Docker trims trailing zeros: ".1Z" is 100 ms.
        ts, _ = _parse_docker_timestamp_ns("2024-03-15T10:30:00.1Z x")
        assert ts == 1710498600_100000000

    def test_no_fraction(self):
        ts, _ = _parse_docker_timestamp_ns("2024-03-15T10:30:00Z x")
        assert ts == 1710498600_000000000

    def test_numeric_offset(self):
        ts, _ = _parse_docker_timestamp_ns("2024-03-15T12:30:00.5+02:00 x")
        assert ts == 1710498600_500000000

    def test_same_microsecond_lines_differ(self):
        a, _ = _parse_docker_timestamp_ns("2024-03-15T10:30:00.123456001Z a")
        b, _ = _parse_docker_timestamp_ns("2024-03-15T10:30:00.123456002Z b")
        assert b - a == 1

    def test_float_variant(self):
        ts, rest = _parse_docker_timestamp("2024-03-15T10:30:00.250000000Z x")
        assert ts == pytest.approx(1710498600.25)
        assert rest == "x"

    @pytest.mark.parametrize("line", [
        "2024-03-15T10:30:00.1234567890Z too-many-digits",
        "2024-03-15 10:30:00Z not-rfc3339",
        "2024-13-15T10:30:00Z bad-month",
    ])
    def test_rejects_malformed(self, line):
        assert _parse_docker_timestamp_ns(line) == (0, line)


class TestCliRegexes:
    def test_backup_end_path_with_spaces(self):
        m = RE_BACKUP_END.search("Backup for /mnt/My Photos at revision 12 completed")
        assert m.group("path") == "/mnt/My Photos"
        assert m.group("revision") == "12"

    def test_section_header_hyphenated_storage(self):
        m = RE_SECTION_HEADER.match("--- Backup -> Primary (off-site_2) ---")
        assert m.group("storage") == "off-site_2"

    @pytest.mark.parametrize("text,seconds", [
        ("Total running time: 02:30:00", 9000),
        ("Total running time: 1 day 02:30:00", 86400 + 9000),
        ("Total running time: 3 days 00:00:05", 3 * 86400 + 5),
        ("Total running time: 1:02:30:00", 86400 + 9000),
    ])
    def test_running_time_forms(self, text, seconds):
        m = RE_STATS_TIME.search(text)
        assert _parse_duration(m.group("days"), m.group("hours"),
                               m.group("minutes"), m.group("seconds")) == seconds

    @patch("duplicacy_exporter.MACHINE_NAME", "regex-host")
    def test_full_run_with_spaces_hyphen_and_days(self):
        state = BackupState()
        state.process_line("--- Backup -> Primary (my-photos) ---")
        state.process_line("Storage set to sftp://u@nas-rx.example.com/b")
        state.process_line("Backup for /mnt/My Photos at revision 9 completed")
        state.process_line("Total running time: 1 day 00:00:10")
        labels = ("my-photos", "nas-rx", "regex-host")
        assert last_revision.labels(*labels)._value.get() == 9
        assert last_duration.labels(*labels)._value.get() == 86410
