# 文件说明：验证运行日志的连续性、截断恢复与状态回放。
"""Acceptance tests for the run journal."""
import json

import pytest

from app.rsi import journal
from app.rsi.journal import Journal, JournalError, read, replay, validate

RUN = "abc123"


def make(tmp_path, resume=False, run_id=RUN):
    return Journal(tmp_path / "journal.jsonl", run_id).open(resume=resume)


def test_sequence_is_contiguous_from_one(tmp_path):
    with make(tmp_path) as log:
        log.append("run_start", {"baseline_digest": "d0"})
        log.append("split_loaded", {"dev": 12})
        log.append("run_finish")
    events, truncated = read(tmp_path / "journal.jsonl")
    assert truncated is False
    assert [event["seq"] for event in events] == [1, 2, 3]
    assert events[0]["run_id"] == RUN
    assert events[0]["data"] == {"baseline_digest": "d0"}
    validate(events, run_id=RUN)


def test_unknown_event_is_refused(tmp_path):
    with make(tmp_path) as log:
        with pytest.raises(JournalError, match="journal_event_unknown"):
            log.append("made_up")


def test_existing_journal_is_not_overwritten(tmp_path):
    with make(tmp_path) as log:
        log.append("run_start")
    with pytest.raises(JournalError, match="journal_exists"):
        make(tmp_path)


def test_truncated_tail_is_dropped_and_recorded(tmp_path):
    path = tmp_path / "journal.jsonl"
    with make(tmp_path) as log:
        log.append("run_start")
        log.append("baseline_start")
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"seq": 3, "at": "2026-01-01T00:00:00", "even')
    with make(tmp_path, resume=True) as log:
        log.append("baseline_finish")
    events, truncated = read(path)
    assert truncated is False
    assert [event["event"] for event in events] == [
        "run_start",
        "baseline_start",
        "journal_truncated",
        "baseline_finish",
    ]
    assert [event["seq"] for event in events] == [1, 2, 3, 4]
    assert events[2]["data"] == {"kept_events": 2}


def test_sequence_gap_is_rejected(tmp_path):
    path = tmp_path / "journal.jsonl"
    path.write_text(
        json.dumps({"seq": 1, "at": "t", "event": "run_start", "run_id": RUN, "data": {}}) + "\n"
        + json.dumps({"seq": 3, "at": "t", "event": "run_finish", "run_id": RUN, "data": {}}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(JournalError, match="journal_seq_gap"):
        Journal(path, RUN).open(resume=True)


def test_foreign_run_id_is_rejected(tmp_path):
    with make(tmp_path) as log:
        log.append("run_start")
    with pytest.raises(JournalError, match="journal_run_mismatch"):
        Journal(tmp_path / "journal.jsonl", "other").open(resume=True)


def test_oversized_event_is_refused(tmp_path):
    with make(tmp_path) as log:
        with pytest.raises(JournalError, match="journal_line_too_long"):
            log.append("run_start", {"blob": "x" * journal.MAX_LINE_BYTES})


def test_replay_reports_the_last_stable_phase(tmp_path):
    with make(tmp_path) as log:
        log.append("run_start", {"baseline_digest": "base"})
        log.append("baseline_start")
        log.append("baseline_finish")
        log.append("decision", {"round": 1, "accepted": False})
        log.append("candidate_start", {"package_digest": "cand"})
    events, _ = read(tmp_path / "journal.jsonl")
    state = replay(events)
    assert state["baseline_digest"] == "base"
    assert state["candidate_digest"] == "cand"
    assert state["phase"] == "candidate_start"
    assert state["pending"] is True
    assert state["round"] == 1
    assert state["finished"] is False and state["abort"] is None


def test_replay_marks_finished_and_aborted_runs():
    finished = replay([{"event": "run_finish", "data": {}}])
    assert finished["finished"] is True and finished["pending"] is False
    aborted = replay([{"event": "run_abort", "data": {"reason": "eval_tree_mutated"}}])
    assert aborted["abort"] == "eval_tree_mutated"


def test_replay_flags_a_truncated_recovery():
    assert replay([{"event": "journal_truncated", "data": {}}])["truncated"] is True


def test_missing_file_reads_as_empty(tmp_path):
    assert read(tmp_path / "absent.jsonl") == ([], False)
