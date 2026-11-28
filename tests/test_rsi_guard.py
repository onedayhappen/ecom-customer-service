# 文件说明：验证评测标准目录的哈希快照与差异检测。
"""Acceptance tests for the immutable-evaluation guard."""
import pytest

from app.rsi import guard


def test_snapshot_covers_sources_and_dataset_but_not_bytecode():
    taken = guard.snapshot()
    assert "agent/grading.py" in taken
    assert "agent/judge.py" in taken
    assert "agent/customer_scenarios.json" in taken
    assert all("__pycache__" not in path for path in taken)
    assert all(path.endswith((".py", ".json")) for path in taken)
    assert len(set(taken.values())) == len(taken)


def test_unchanged_tree_verifies():
    before = guard.snapshot()
    assert guard.verify(before) == {"ok": True, "changed": [], "added": [], "removed": []}


def test_changed_file_is_reported():
    before = guard.snapshot()
    before["agent/grading.py"] = "0" * 64
    result = guard.verify(before)
    assert result["ok"] is False
    assert result["changed"] == ["agent/grading.py"]
    assert result["added"] == [] and result["removed"] == []


def test_deleted_and_added_files_are_reported_separately():
    before = guard.snapshot()
    # A file present now but absent from the snapshot was created during the run.
    created = sorted(before)[0]
    before.pop(created)
    # A snapshot entry that no longer exists on disk was deleted during the run.
    before["agent/deleted.py"] = "0" * 64
    result = guard.verify(before)
    assert result["ok"] is False
    assert result["added"] == [created]
    assert result["removed"] == ["agent/deleted.py"]
    assert result["changed"] == []


def test_invalid_snapshot_is_rejected():
    with pytest.raises(ValueError, match="guard_snapshot_invalid"):
        guard.verify(None)
