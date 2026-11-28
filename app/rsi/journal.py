# 文件说明：追加式 JSONL 运行日志，负责序号连续性、截断恢复与状态回放。
"""Append-only run journal.

The journal is the only durable record of what a run actually did, so it is
written one event per line and flushed immediately. Two properties matter.

*Contiguity.* ``seq`` increases by exactly one. A gap means the file was edited
or two processes wrote to it, and the run must not be resumed from a state that
never existed.

*Truncation tolerance.* A killed process can leave half a line. That last partial
line is dropped, recorded as ``journal_truncated``, and everything before it is
trusted.

Case-level recovery is deliberately *not* replayed here: the scenario runner
already skips cases whose ``report.json`` matches the current ``scenario_digest``
under ``--resume``. Duplicating that logic in the journal would give two
independent opinions about what "already done" means.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

EVENTS = (
    "run_start",
    "journal_truncated",
    "split_loaded",
    "guard_snapshot",
    "baseline_start",
    "baseline_reused",
    "case_start",
    "case_finish",
    "case_fail",
    "baseline_finish",
    "evidence_built",
    "tuner_start",
    "tuner_finish",
    "tuner_awaiting_response",
    "tuner_schema_failed",
    "round_skipped",
    "validation_failed",
    "candidate_start",
    "static_eval",
    "static_eval_failed",
    "candidate_finish",
    "decision",
    "test_start",
    "test_finish",
    "run_finish",
    "run_abort",
)
MAX_LINE_BYTES = 2048


class JournalError(ValueError):
    """A journal that cannot be trusted as a resume point."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _now():
    return datetime.now(timezone.utc).isoformat()


def _encode(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True)


def read(path):
    """Return ``(events, truncated)``; a trailing partial line is discarded."""
    path = Path(path)
    if not path.is_file():
        return [], False
    raw = path.read_bytes()
    if not raw:
        return [], False
    lines = raw.split(b"\n")
    # A complete file ends with "\n", so the final element is an empty string.
    trailing = lines.pop()
    events, truncated = [], False
    for line in lines:
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError as error:
            raise JournalError("journal_invalid_line") from error
    if trailing.strip():
        truncated = True
    return events, truncated


def validate(events, *, run_id=None):
    """Reject a journal whose sequence numbers are not contiguous."""
    previous = 0
    for event in events:
        if not isinstance(event, dict):
            raise JournalError("journal_invalid_line")
        seq = event.get("seq")
        if type(seq) is not int or seq != previous + 1:
            raise JournalError("journal_seq_gap")
        if event.get("event") not in EVENTS:
            raise JournalError("journal_event_unknown")
        if run_id is not None and event.get("run_id") != run_id:
            raise JournalError("journal_run_mismatch")
        previous = seq
    return events


class Journal:
    """Writer bound to one run directory."""

    def __init__(self, path, run_id):
        self.path = Path(path)
        self.run_id = run_id
        self.events = []
        self._handle = None

    @property
    def seq(self):
        return self.events[-1]["seq"] if self.events else 0

    def open(self, resume=False):
        """Open for append, optionally recovering an existing file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if resume:
            events, truncated = read(self.path)
            validate(events, run_id=self.run_id)
            self.events = events
            if truncated:
                # Rewrite the prefix so a later append cannot land after garbage.
                kept = "".join(_encode(event) + "\n" for event in events)
                self.path.write_text(kept, encoding="utf-8")
        elif self.path.exists():
            raise JournalError("journal_exists")
        self._handle = self.path.open("a", encoding="utf-8")
        if resume and truncated:
            self.append("journal_truncated", {"kept_events": len(self.events)})
        return self

    def append(self, event, data=None):
        if event not in EVENTS:
            raise JournalError("journal_event_unknown")
        if self._handle is None:
            raise JournalError("journal_not_open")
        row = {"seq": self.seq + 1, "at": _now(), "event": event, "run_id": self.run_id, "data": data or {}}
        line = _encode(row)
        if len(line.encode("utf-8")) > MAX_LINE_BYTES:
            raise JournalError("journal_line_too_long")
        self._handle.write(line + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self.events.append(row)
        return row

    def close(self):
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def replay(events):
    """Summarise a journal into the state a resumed run starts from."""
    state = {
        "finished": False,
        "abort": None,
        "round": 0,
        "phase": None,
        "pending": False,
        "baseline_digest": None,
        "candidate_digest": None,
        "baseline_round": None,
        "completed_rounds": [],
        "decisions": [],
        "truncated": False,
    }
    for event in events:
        name, data = event.get("event"), event.get("data") or {}
        if name == "journal_truncated":
            state["truncated"] = True
        elif name == "run_start":
            state["baseline_digest"] = data.get("baseline_digest")
        elif name in {"baseline_start", "candidate_start", "test_start"}:
            state["phase"] = name
            state["pending"] = True
            if name == "candidate_start":
                state["candidate_digest"] = data.get("package_digest")
        elif name in {"baseline_finish", "candidate_finish", "test_finish"}:
            state["phase"] = None
            state["pending"] = False
        elif name in {"decision", "round_skipped"}:
            number = data.get("round")
            if number is not None:
                state["round"] = number
                state["completed_rounds"].append(data)
            if name == "decision" and not data.get("static_only"):
                state["decisions"].append(data)
                if data.get("accepted") and data.get("package_digest"):
                    state["baseline_digest"] = data["package_digest"]
                    state["baseline_round"] = number
        elif name == "run_finish":
            state["finished"] = True
            state["phase"] = None
            state["pending"] = False
        elif name == "run_abort":
            state["abort"] = data.get("reason")
            state["phase"] = None
            state["pending"] = False
    return state
