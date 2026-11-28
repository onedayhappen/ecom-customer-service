# 文件说明：验证在线诊断的只读清单、打分、脱敏拦截与时间过滤。
"""Acceptance tests for the read-only diagnosis."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from scripts.rsi_diagnose import build, main, parse_since, scan, score


def row(**overrides):
    base = {
        "interaction_id": "abc123",
        "status": "completed",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "user_messages": [{"sequence": 1, "content": "鞋子没收到"}],
        "assistant_reply": {"role": "assistant", "content": "已为您核实物流。"},
        "steps": [],
        "errors": [],
        "duration_ms": 1200,
    }
    base.update(overrides)
    return base


def write(tmp_path, session_id, rows):
    directory = tmp_path / "conversations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"session-{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n", encoding="utf-8")
    return directory


def test_healthy_interaction_scores_zero():
    assert score(row()) == (0.0, [])


def test_failure_and_errors_accumulate():
    value, signals = score(row(status="failed", errors=[{"stage": "execution.finished"}]))
    assert value == pytest.approx(0.8)
    assert [item["rule"] for item in signals] == ["interaction_failed", "error_steps"]


def test_score_is_capped_at_one():
    value, _ = score(
        row(status="failed", errors=[{"stage": "x"}], user_messages=[{}, {}, {}], duration_ms=90_000,
            assistant_reply={"content": "请问是哪个订单？"})
    )
    assert value == 1.0


def test_missing_reply_on_a_completed_row_is_a_signal():
    value, signals = score(row(assistant_reply=None))
    assert value == pytest.approx(0.4)
    assert signals[0]["rule"] == "reply_missing"


def test_scan_reports_only_sessions_above_the_threshold(tmp_path):
    directory = write(tmp_path, "s1", [row(status="failed")])
    write(tmp_path, "s2", [row()])
    sessions, interactions, skipped, total = scan(directory)
    assert total == 2
    assert interactions == 2
    assert skipped == []
    assert [item["session_id"] for item in sessions] == ["s1"]


def test_session_score_keeps_the_worst_interaction(tmp_path):
    directory = write(tmp_path, "s1", [row(), row(status="failed", interaction_id="second")])
    sessions, _, _, _ = scan(directory)
    assert sessions[0]["score"] == pytest.approx(0.5)
    assert sessions[0]["signals"][0]["rule"] == "interaction_failed"


def test_unsanitized_trace_is_skipped_not_reported(tmp_path):
    directory = write(tmp_path, "s1", [row(phone="13800000000")])
    sessions, _, skipped, total = scan(directory)
    assert sessions == []
    assert skipped == [{"file": "session-s1.jsonl", "reason": "unsanitized_trace", "field": "phone"}]
    assert total == 1


def test_redacted_fields_are_accepted(tmp_path):
    directory = write(tmp_path, "s1", [row(status="failed", phone="[REDACTED]")])
    sessions, _, skipped, _ = scan(directory)
    assert skipped == []
    assert sessions[0]["session_id"] == "s1"


def test_since_filters_older_interactions(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    directory = write(tmp_path, "s1", [row(status="failed", started_at=old)])
    sessions, interactions, _, _ = scan(directory, since=datetime.now(timezone.utc) - timedelta(days=7))
    assert sessions == []
    assert interactions == 0


def test_parse_since_accepts_days_and_instants():
    moment = parse_since("7")
    assert moment < datetime.now(timezone.utc)
    assert parse_since("2026-01-01").year == 2026
    assert parse_since(None) is None
    with pytest.raises(ValueError, match="since_invalid"):
        parse_since("not-a-date")


def test_build_truncates_to_top_and_carries_no_text(tmp_path):
    directory = write(tmp_path, "s1", [row(status="failed")])
    sessions, interactions, skipped, total = scan(directory)
    document = build(
        {
            "traces_dir": str(directory),
            "since": None,
            "sessions": sessions * 3,
            "sessions_total": total,
            "interactions": interactions,
            "skipped": skipped,
        },
        top=2,
    )
    assert document["schema"] == "ecom.rsi.diagnosis/v1"
    assert document["counts"] == {"sessions": 1, "interactions": 1, "reported": 2, "skipped": 0}
    payload = json.dumps(document, ensure_ascii=False)
    assert "鞋子没收到" not in payload
    assert "已为您核实物流" not in payload
    assert any("不含任何可执行补丁" in note for note in document["notes"])


def test_cli_writes_a_report_and_exits_zero(tmp_path):
    directory = write(tmp_path, "s1", [row(status="failed")])
    out = tmp_path / "diagnosis.json"
    code = main(["--traces", str(directory), "--out", str(out)])
    assert code == 0
    assert json.loads(out.read_text(encoding="utf-8"))["counts"]["reported"] == 1


def test_cli_reports_no_traces(tmp_path, capsys):
    out = tmp_path / "diagnosis.json"
    code = main(["--traces", str(tmp_path / "absent"), "--out", str(out)])
    assert code == 0
    assert "no_traces" in capsys.readouterr().err


def test_cli_flags_skipped_sessions_with_exit_one(tmp_path):
    directory = write(tmp_path, "s1", [row(status="failed", email="a@b.c")])
    out = tmp_path / "diagnosis.json"
    assert main(["--traces", str(directory), "--out", str(out)]) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["counts"]["skipped"] == 1


def test_cli_rejects_a_bad_since(tmp_path, capsys):
    assert main(["--traces", str(tmp_path), "--out", str(tmp_path / "d.json"), "--since", "x"]) == 2
    assert "since_invalid" in capsys.readouterr().err
