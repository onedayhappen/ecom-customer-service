# 文件说明：验证运行摘要的指标汇总、缺文件容忍与中止标记。
"""Acceptance tests for the run summary."""
import json

import pytest

from scripts.rsi_report import collect, main, pass_rate, render_markdown


def write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def report(case_id, passed):
    return {
        "case_id": case_id,
        "status": "pass" if passed else "needs_review",
        "results": [{"passed": passed, "dimensions": {}}],
    }


def make_run(root, *, decisions, events=(), patches=0, rejected=0, baseline=None, test=None):
    for index, decision in enumerate(decisions, start=1):
        write(root / f"round-{index:02d}" / "decision.json", decision)
        write(root / f"round-{index:02d}" / "patches.json", {"patches": [{}] * patches})
        write(root / f"round-{index:02d}" / "validation.json", {"rejected": [{}] * rejected})
    lines = [json.dumps(event, ensure_ascii=False) for event in events]
    (root / "journal.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for index, item in enumerate(baseline or []):
        write(root / "baseline" / f"rep-01" / f"c{index}" / "report.json", item)
    for index, item in enumerate(test or []):
        write(root / "test" / f"rep-01" / f"t{index}" / "report.json", item)
    return root


def decision(accepted, improved=0, regressed=0, gain=None):
    return {"accepted": accepted, "metrics": {"improved_count": improved,
                                              "regressed_count": regressed,
                                              "weighted_gain_pp": gain}}


def test_empty_run_reports_nothing_rather_than_zero(tmp_path):
    metrics = collect(make_run(tmp_path, decisions=[]))
    assert metrics["rounds"] == 0
    assert metrics["accepted"] == 0
    assert metrics["accept_rate"] is None
    assert metrics["gain_pp_accepted"] is None
    assert metrics["dev_pass_rate"] is None
    assert metrics["aborted"] is None


def test_metrics_come_from_the_artifacts(tmp_path):
    run = make_run(
        tmp_path,
        decisions=[decision(False, improved=1, regressed=2, gain=1.5), decision(True, improved=4, gain=3.5)],
        patches=2,
        rejected=1,
        baseline=[report("A", False), report("B", True)],
        test=[report("T", True)],
    )
    metrics = collect(run)
    assert metrics["rounds"] == 2
    assert metrics["accepted"] == 1
    assert metrics["accept_rate"] == 0.5
    assert metrics["improved_total"] == 5
    assert metrics["regressed_total"] == 2
    assert metrics["gain_pp_accepted"] == 3.5
    assert metrics["patches_proposed"] == 4
    assert metrics["patches_rejected"] == 2
    assert metrics["dev_pass_rate"] == 0.5
    assert metrics["test_pass_rate"] == 1.0


def test_abort_is_surfaced_and_disqualifies_the_numbers(tmp_path):
    run = make_run(
        tmp_path,
        decisions=[decision(False, improved=0)],
        events=[{"event": "run_abort", "data": {"reason": "eval_tree_mutated"}}],
    )
    metrics = collect(run)
    assert metrics["aborted"] == "eval_tree_mutated"
    assert "不可用于结论" in render_markdown(metrics)


def test_markdown_carries_a_source_column_and_the_self_checks(tmp_path):
    metrics = collect(make_run(tmp_path, decisions=[decision(True, improved=3, gain=2.0)]))
    text = render_markdown(metrics)
    assert "| 指标 | 值 | 来源 |" in text
    assert "不是“准确率”" in text
    assert "指不回去的就别写" in text


def test_pass_rate_ignores_invalid_reports(tmp_path):
    reports = [report("A", True), report("A", True), {"case_id": "B", "status": "runner_error"}]
    rate, cases = pass_rate(reports)
    assert cases == 1
    assert rate == 1.0
    assert pass_rate([]) == (None, 0)


def test_cli_writes_the_requested_file(tmp_path, capsys):
    run = make_run(tmp_path / "run", decisions=[decision(True, improved=3, gain=2.0)])
    out = tmp_path / "report.md"
    assert main(["--run", str(run), "--out", str(out)]) == 0
    assert out.is_file()
    assert "运行摘要" in out.read_text(encoding="utf-8")


def test_cli_json_format(tmp_path):
    run = make_run(tmp_path / "run", decisions=[decision(False, improved=1)])
    out = tmp_path / "report.json"
    assert main(["--run", str(run), "--format", "json", "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["rounds"] == 1


def test_static_pending_review_is_not_a_dynamic_zero(tmp_path):
    pending = {"static_only": True, "accepted": False, "metrics": {"improved_count": None, "regressed_count": None}}
    result = collect(make_run(tmp_path, decisions=[pending]))
    assert result["rounds"] == 0
    assert result["static_rounds"] == 1
    assert result["accept_rate"] is None


def test_cli_rejects_a_missing_run(tmp_path, capsys):
    assert main(["--run", str(tmp_path / "absent")]) == 2
    assert "run_not_found" in capsys.readouterr().err
