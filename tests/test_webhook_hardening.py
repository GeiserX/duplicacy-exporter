"""Webhook: validation before mutation, ordering, retries and failures."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from duplicacy_exporter import (  # noqa: E402
    BackupState,
    MetricsPersistence,
    WebhookHandler,
    WebhookRejected,
    backup_progress,
    backup_speed_bps,
    last_exit_code,
    last_files_total,
    last_success_ts,
    registry,
)


def _report(directory, **over):
    payload = {
        "computer": "wh-host",
        "directory": f"/srv/{directory}",
        "storage": "sftp://u@wh-nas.example.com/b",
        "result": "Success",
        "start_time": 1_700_000_000,
        "end_time": 1_700_000_100,
        "total_files": 10,
        "upload_chunk_size": 1000,
    }
    payload.update(over)
    return payload


def _labels(directory):
    return (directory, "wh-nas", "wh-host")


def _uploaded(directory):
    return registry.get_sample_value(
        "duplicacy_backup_bytes_uploaded_total",
        {"snapshot_id": directory, "storage_target": "wh-nas", "machine": "wh-host"}) or 0.0


def test_retry_does_not_double_count_uploaded_bytes():
    handler = WebhookHandler(BackupState())
    assert handler.handle(_report("retry")) == "ok"
    assert handler.handle(_report("retry")) == "duplicate"
    assert _uploaded("retry") == 1000


def test_freshness_uses_end_time_not_arrival():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("fresh"))
    assert last_success_ts.labels(*_labels("fresh"))._value.get() == 1_700_000_100


def test_end_time_far_in_the_future_falls_back_to_arrival():
    handler = WebhookHandler(BackupState())
    with patch("duplicacy_exporter.time.time", return_value=1_000.0):
        handler.handle(_report("future", start_time=1_000, end_time=10 ** 9))
    assert last_success_ts.labels(*_labels("future"))._value.get() == 1_000.0


def test_out_of_order_report_is_rejected_as_stale():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("order", start_time=2_000, end_time=2_100, total_files=2))
    assert handler.handle(_report("order", start_time=1_000, end_time=1_100,
                                  total_files=1, upload_chunk_size=5)) == "stale"
    assert last_files_total.labels(*_labels("order"))._value.get() == 2
    assert last_success_ts.labels(*_labels("order"))._value.get() == 2_100
    assert _uploaded("order") == 1000


def test_newer_report_after_older_is_applied():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("newer", start_time=1_000, end_time=1_100))
    assert handler.handle(_report("newer", start_time=2_000, end_time=2_100)) == "ok"
    assert _uploaded("newer") == 2000


@pytest.mark.parametrize("bad", [
    {"upload_chunk_size": "1000"},
    {"upload_chunk_size": -1},
    {"total_files": True},
    {"start_time": float("nan")},
    {"end_time": float("inf")},
    {"result": 1},
    {"computer": ["x"]},
    {"start_time": 2_000, "end_time": 1_000},
])
def test_invalid_payload_changes_nothing(bad):
    handler = WebhookHandler(BackupState())
    name = "invalid-" + "-".join(sorted(bad))
    with pytest.raises(WebhookRejected):
        handler.handle(_report(name, **bad))
    assert registry.get_sample_value(
        "duplicacy_backup_last_exit_code",
        {"snapshot_id": name, "storage_target": "wh-nas", "machine": "wh-host"}) is None
    assert _uploaded(name) == 0


def test_non_object_payload_rejected():
    with pytest.raises(WebhookRejected):
        WebhookHandler(BackupState()).handle([1, 2])


def test_failed_backup_is_not_100_percent_and_has_no_success_time():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("failed", result="Failed"))
    labels = _labels("failed")
    assert last_exit_code.labels(*labels)._value.get() == 1
    assert backup_progress.labels(*labels)._value.get() == 0.0
    assert backup_speed_bps.labels(*labels)._value.get() == 0.0
    assert registry.get_sample_value(
        "duplicacy_backup_last_success_timestamp_seconds",
        dict(zip(("snapshot_id", "storage_target", "machine"), labels))) is None


def test_zero_upload_sets_speed_to_zero_not_stale():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("speed0", start_time=1_000, end_time=1_100, upload_chunk_size=5000))
    assert backup_speed_bps.labels(*_labels("speed0"))._value.get() == 50
    handler.handle(_report("speed0", start_time=2_000, end_time=2_100, upload_chunk_size=0))
    assert backup_speed_bps.labels(*_labels("speed0"))._value.get() == 0


def test_zero_duration_sets_speed_to_zero():
    handler = WebhookHandler(BackupState())
    handler.handle(_report("dur0", start_time=1_000, end_time=1_000))
    assert backup_speed_bps.labels(*_labels("dur0"))._value.get() == 0


def test_report_without_end_time_dedups_by_content():
    handler = WebhookHandler(BackupState())
    report = _report("noend", start_time=0, end_time=0)
    assert handler.handle(report) == "ok"
    assert handler.handle(dict(report)) == "duplicate"
    assert handler.handle(_report("noend", start_time=0, end_time=0,
                                  upload_chunk_size=7)) == "ok"


def test_dedup_history_survives_a_restart(tmp_path):
    path = str(tmp_path / "state.json")
    state = BackupState()
    WebhookHandler(state).handle(_report("persisted"))
    MetricsPersistence(path, registry, {}, state=state).save()
    assert json.loads(Path(path).read_text())["webhook"]

    fresh = BackupState()
    MetricsPersistence(path, registry, {}, state=fresh).restore()
    assert WebhookHandler(fresh).handle(_report("persisted")) == "duplicate"
    assert WebhookHandler(fresh).handle(
        _report("persisted", start_time=1, end_time=2)) == "stale"


@patch("duplicacy_exporter.WEBHOOK_DEDUP_KEYS", 3)
@patch("duplicacy_exporter.MAX_WEBHOOK_SERIES", 2)
def test_history_is_bounded():
    state = BackupState()
    handler = WebhookHandler(state)
    for i in range(5):
        handler.handle(_report("bounded", start_time=i * 10 + 1, end_time=i * 10 + 5))
    assert len(next(iter(state.webhook_history.values()))["keys"]) == 3
    handler.handle(_report("b2"))
    handler.handle(_report("b3"))
    assert len(state.webhook_history) == 2
