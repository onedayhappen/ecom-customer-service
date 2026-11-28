# 文件说明：只读扫描线上会话轨迹，产出高风险清单（不含任何可执行补丁）。
"""Read-only diagnosis of production interaction traces.

This is the online half of the dual channel, and it is deliberately blind: it
produces a ranked list of sessions a human should look at, and nothing that can
be executed. The offline loop only ever learns from the frozen dataset, so a
pattern that only appears in production cannot enter the loop by this path.

The report carries no message text. Identifiers, counts, stage names and scores
are enough to decide what to open; copying conversations into a file that gets
mailed around would undo the redaction the trace pipeline already applied.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA = "ecom.rsi.diagnosis/v1"
MIN_SCORE = 0.3
SLOW_MS = 60_000
REPEAT_TURNS = 3
SENSITIVE = {
    "password",
    "token",
    "secret",
    "api_key",
    "authorization",
    "cookie",
    "phone",
    "mobile",
    "address",
    "email",
    "id_card",
    "tax_id",
}
REDACTED = "[REDACTED]"


def _sensitive_hit(value, path=""):
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in SENSITIVE and isinstance(item, str) and item and item != REDACTED:
                return f"{path}.{key}" if path else str(key)
            found = _sensitive_hit(item, f"{path}.{key}" if path else str(key))
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = _sensitive_hit(item, f"{path}[{index}]")
            if found:
                return found
    return None


def _asks(text):
    return bool(text) and ("？" in text or "?" in text)


def score(row):
    """Return ``(score, signals)`` for one interaction row."""
    signals = []
    status = row.get("status")
    if status == "failed":
        signals.append({"rule": "interaction_failed", "weight": 0.5})
    elif status == "interrupted":
        signals.append({"rule": "interaction_interrupted", "weight": 0.35})

    errors = row.get("errors") or []
    if errors:
        signals.append({"rule": "error_steps", "weight": 0.3, "stages": sorted({e.get("stage", "?") for e in errors})})

    reply = row.get("assistant_reply")
    if status == "completed" and reply is None:
        signals.append({"rule": "reply_missing", "weight": 0.4})
    elif reply is not None and _asks(reply.get("content")):
        signals.append({"rule": "clarification_reply", "weight": 0.15})

    if len(row.get("user_messages") or []) >= REPEAT_TURNS:
        signals.append({"rule": "user_repeated", "weight": 0.2})
    if (row.get("duration_ms") or 0) > SLOW_MS:
        signals.append({"rule": "slow_turn", "weight": 0.1})

    total = min(1.0, round(sum(item["weight"] for item in signals), 4))
    return total, signals


def _started(row):
    value = row.get("started_at")
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_since(value):
    """Accept an ISO instant/date or a plain number of days back."""
    if not value:
        return None
    try:
        return datetime.now(timezone.utc) - timedelta(days=float(value))
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("since_invalid") from None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def scan(directory, *, since=None):
    """Return ``(sessions, interactions, skipped, total_sessions)``."""
    directory = Path(directory)
    if not directory.is_dir():
        return [], 0, [], 0
    sessions, skipped, interactions = [], [], 0
    paths = sorted(directory.glob("session-*.jsonl"))
    for path in paths:
        session_id = path.stem[len("session-") :]
        best, best_signals, rows = 0.0, [], []
        dirty = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                skipped.append({"file": path.name, "reason": "trace_unreadable"})
                dirty = True
                break
            hit = _sensitive_hit(row)
            if hit:
                skipped.append({"file": path.name, "reason": "unsanitized_trace", "field": hit})
                dirty = True
                break
            moment = _started(row)
            if since is not None and moment is not None and moment < since:
                continue
            interactions += 1
            value, signals = score(row)
            if value <= 0:
                continue
            rows.append(
                {
                    "interaction_id": row.get("interaction_id"),
                    "status": row.get("status"),
                    "started_at": row.get("started_at"),
                    "user_turns": len(row.get("user_messages") or []),
                    "error_count": len(row.get("errors") or []),
                    "duration_ms": row.get("duration_ms"),
                    "signals": [item["rule"] for item in signals],
                }
            )
            if value > best:
                best, best_signals = value, signals
        if dirty:
            continue
        if best >= MIN_SCORE:
            sessions.append(
                {
                    "session_id": session_id,
                    "score": best,
                    "signals": best_signals,
                    "interactions": sorted(rows, key=lambda item: item.get("started_at") or ""),
                }
            )
    sessions.sort(key=lambda item: (-item["score"], item["session_id"]))
    return sessions, interactions, skipped, len(paths)


def build(document, *, top):
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "traces_dir": document["traces_dir"],
        "since": document["since"],
        "counts": {
            "sessions": document["sessions_total"],
            "interactions": document["interactions"],
            "reported": min(top, len(document["sessions"])),
            "skipped": len(document["skipped"]),
        },
        "sessions": document["sessions"][:top],
        "skipped": document["skipped"],
        "notes": [
            "只读诊断：本清单不含任何可执行补丁，也不写入 splits.json。",
            "清单不含消息原文；人工复核需按 session_id 打开原始轨迹。",
            "弱信号命中不等于 Agent 缺陷，复核后可拒绝入库。",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--since", default=None, help="ISO8601 或回溯天数")
    parser.add_argument("--top", type=int, default=20)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--traces", type=Path, default=None)
    args = parser.parse_args(argv)

    directory = args.traces
    if directory is None:
        from app.config.settings import settings

        directory = Path(settings.observability_log_dir) / "conversations"
    try:
        since = parse_since(args.since)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2

    sessions, interactions, skipped, total = scan(directory, since=since)
    document = build(
        {
            "traces_dir": str(directory),
            "since": since.isoformat() if since else None,
            "sessions": sessions,
            "sessions_total": total,
            "interactions": interactions,
            "skipped": skipped,
        },
        top=args.top,
    )
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as error:
        print(f"diagnosis_write_failed: {error}", file=sys.stderr)
        return 2

    if not sessions and not skipped:
        print("no_traces", file=sys.stderr)
        return 0
    return 1 if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
