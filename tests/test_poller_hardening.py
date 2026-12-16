"""Storage poller: -storage selection and nonzero exit codes."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from duplicacy_exporter import (  # noqa: E402
    StoragePoller,
    poller_errors_total,
    poller_last_success_ts,
    registry,
)

LIST_OK = "INFO SNAPSHOT_INFO Snapshot pics revision 4 created at 2024-09-01 03:00\n"
CHECK_OK = "INFO SNAPSHOT_CHECK Total chunk size is 7G in 70 chunks\n"


def _fake(seen, list_rc=0, check_rc=0, check_out=CHECK_OK):
    def run(cmd, **kwargs):
        seen.append(cmd)
        r = MagicMock()
        if "list" in cmd:
            r.stdout, r.returncode = LIST_OK, list_rc
        else:
            r.stdout, r.returncode = check_out, check_rc
        r.stderr = "ERROR STORAGE_NOT_FOUND no such storage" if r.returncode else ""
        return r
    return run


@pytest.mark.parametrize("repo,label,flag", [
    ({"path": "/r"}, "default", None),
    ({"path": "/r", "storage": "default"}, "default", None),
    ({"path": "/r", "storage": "offsite"}, "offsite", "offsite"),
    ({"path": "/r", "storage": "Offsite NAS", "storage_name": "b2"}, "Offsite NAS", "b2"),
    ({"path": "/r", "storage_name": "b2"}, "b2", "b2"),
    ({"path": "/r", "storage": "nas", "storage_name": ""}, "nas", None),
])
def test_storage_preference(repo, label, flag):
    assert StoragePoller._storage_preference(repo) == (label, flag)


@patch("duplicacy_exporter.MACHINE_NAME", "poll2")
def test_storage_flag_passed_to_list_and_check():
    seen = []
    poller = StoragePoller([{"path": "/r", "storage": "offsite"}], interval=1)
    with patch("duplicacy_exporter.subprocess.run", side_effect=_fake(seen)):
        poller.run_once()
    assert len(seen) == 2
    for cmd in seen:
        i = cmd.index("-storage")
        assert cmd[i + 1] == "offsite"


@patch("duplicacy_exporter.MACHINE_NAME", "poll2")
def test_no_storage_flag_for_default():
    seen = []
    poller = StoragePoller([{"path": "/r"}], interval=1)
    with patch("duplicacy_exporter.subprocess.run", side_effect=_fake(seen)):
        poller.run_once()
    assert all("-storage" not in cmd for cmd in seen)


@pytest.mark.parametrize("list_rc,check_rc", [(0, 1), (2, 0)])
@patch("duplicacy_exporter.MACHINE_NAME", "poll-rc")
def test_nonzero_exit_never_counts_as_success(list_rc, check_rc):
    """A failed command must not advance the success time or publish values,
    even when its output still has a parseable size line."""
    poller = StoragePoller([{"path": "/r", "storage": f"rc{list_rc}{check_rc}"}], interval=1)
    poller_last_success_ts.set(123.0)
    before_errors = poller_errors_total._value.get()
    with patch("duplicacy_exporter.subprocess.run",
               side_effect=_fake([], list_rc=list_rc, check_rc=check_rc)):
        poller.run_once()
    assert poller_last_success_ts._value.get() == 123.0
    assert poller_errors_total._value.get() == before_errors + 1
    storage = f"rc{list_rc}{check_rc}"
    assert registry.get_sample_value(
        "duplicacy_storage_total_size_bytes",
        {"storage_target": storage, "machine": "poll-rc"}) is None
    assert registry.get_sample_value(
        "duplicacy_snapshot_revisions",
        {"snapshot_id": "pics", "storage_target": storage, "machine": "poll-rc"}) is None


@patch("duplicacy_exporter.MACHINE_NAME", "poll-rc")
def test_error_message_names_the_exit_code(caplog):
    poller = StoragePoller([{"path": "/r", "storage": "x"}], interval=1)
    with patch("duplicacy_exporter.subprocess.run", side_effect=_fake([], check_rc=3)):
        with caplog.at_level("WARNING"):
            poller.run_once()
    assert any("exited 3" in r.message and "STORAGE_NOT_FOUND" in r.message
               for r in caplog.records)
