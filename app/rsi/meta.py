# 文件说明：记录每轮元评估指标，未测项一律写 null 而不写 0。
"""Per-round meta-evaluation record.

The point of this file is to make RSI's own behaviour measurable: does it ever
get accepted, does it regress, does it recover after a rejection. Two rules keep
it honest.

*Unmeasured is null.* ``dev_test_gap`` and ``attribution_accuracy`` are ``None``
until a test run or a human label actually exists. Writing 0 would read as
"measured, and the answer was zero", which is a different and false claim.

*Ratios are over rounds, not over cases.* ``accept_rate`` answers "how often does
a proposed change survive", which is a property of the loop, not of the corpus.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path


def _accepted(decision):
    return decision.get("accepted") is True


def _metric(decision, name, default=0):
    return ((decision.get("metrics") or {}).get(name) if decision.get("metrics") else default) or default


def row(decisions, *, round_number, test_pass_rate=None, dev_pass_rate=None, attribution_accuracy=None):
    """Build one :ref:`5.8` row from the decisions taken so far."""
    history = list(decisions)
    accepted = sum(1 for decision in history if _accepted(decision))
    regressed = sum(1 for decision in history if _metric(decision, "regressed_count") > 0)
    improvements = [_metric(decision, "improved_count") for decision in history]

    earlier_rejected = any(not _accepted(decision) for decision in history[:-1])
    current = history[-1] if history else None
    recovery = None
    if earlier_rejected and current is not None:
        recovery = 1.0 if _accepted(current) else 0.0

    gap = None
    if test_pass_rate is not None and dev_pass_rate is not None:
        gap = round(dev_pass_rate - test_pass_rate, 4)

    return {
        "round": round_number,
        "accept_rate": round(accepted / len(history), 4) if history else None,
        "improvement_median": statistics.median(improvements) if improvements else None,
        "regression_rate": round(regressed / len(history), 4) if history else None,
        "dev_test_gap": gap,
        "recovery_after_reject": recovery,
        "attribution_accuracy": attribution_accuracy,
    }


def append(path, record):
    """Append one row to ``meta.jsonl`` and return it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def read(path):
    path = Path(path)
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def summary(rows):
    """Aggregate meta rows into the run-level view used by the final report."""
    items = list(rows)
    if not items:
        return {"rounds": 0}
    values = [item["accept_rate"] for item in items if item.get("accept_rate") is not None]
    return {
        "rounds": len(items),
        "accept_rate_final": values[-1] if values else None,
        "regression_rate_final": items[-1].get("regression_rate"),
        "improvement_median_final": items[-1].get("improvement_median"),
        "dev_test_gap_final": items[-1].get("dev_test_gap"),
    }
