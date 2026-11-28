# 文件说明：验证 --resume 的时间线延续、已采纳包恢复与指纹冲突拒绝。
"""Acceptance tests for resuming a run.

The fixtures are local on purpose: ``tests/`` is not a package, so importing a
sibling test module depends on pytest's import mode rather than on the code
under test.
"""
import json
from pathlib import Path

import pytest

from app.evaluation.agent.contracts import DIMENSIONS
from app.evaluation.agent.customer_scenarios import load_cases
from app.rsi import package
from app.rsi.journal import Journal, read, replay
from app.tools.catalog import BY_NAME
from scripts.rsi_run import Abort, Loop, collect_reports, main

CASES = {case["id"]: case for case in load_cases()}
DEV = ["Q01", "S01", "D01", "F02"]
TEST = ["M01"]
SMOKE = ["C01"]
BASE = {"Q01": False, "S01": False, "D01": False, "F02": False}
CANDIDATE = {"Q01": True, "S01": True, "D01": True, "F02": False}


def make_report(case_id, passed):
    dimensions = {
        name: {"status": "pass" if passed else "fail", "checks": [], "rubrics": [], "rubric_score": None}
        for name in DIMENSIONS
    }
    return {
        "case_id": case_id,
        "status": "pass" if passed else "needs_review",
        "results": [{"scenario_id": case_id, "passed": passed, "dimensions": dimensions}],
    }


def make_capture(case_id):
    session = CASES[case_id]["phases"][0]["session"]
    return {
        "started": True,
        "observations": {
            "events": [{"kind": "user_step", "session_id": session, "text": "帮我看看", "_seq": 1}],
            "tool_calls": [{"tool": "get_invoices", "arguments": {}, "result": {"items": []}, "_seq": 2}],
            "replies": [{"content": "已为您处理。", "_seq": 3}],
            "memory": [],
            "operations": [],
            "writes": [],
        },
    }


class FakeRunner:
    def __init__(self, plans):
        self.plans = list(plans)

    def __call__(self, package_dir, case_ids, out_dir, repetitions):
        plan = self.plans.pop(0) if self.plans else {}
        out = Path(out_dir)
        for repetition in range(1, repetitions + 1):
            for case_id in case_ids:
                directory = out / f"rep-{repetition:02d}" / f"{case_id}-000000"
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "report.json").write_text(
                    json.dumps(make_report(case_id, plan.get(case_id, True))), encoding="utf-8"
                )
                (directory / "captures.json").write_text(
                    json.dumps({"captures": [make_capture(case_id)]}), encoding="utf-8"
                )
        return collect_reports(out)


def good_patch():
    return {
        "schema": "ecom.rsi.patch/v1",
        "seat": "capability",
        "target": "tools.find_orders",
        "op": "append",
        "anchor": BY_NAME["find_orders"]._description[:80],
        "text": "用户只描述商品特征时，先按商品检索确认对象，再回到订单。",
        "hypothesis": "先定商品再定订单，可减少查到无关订单",
        "expected_dimension": "task_completion",
        "risk": "商品检索会多一次工具调用",
    }


def build(root, journal, plans, *, rounds=1, resume=None):
    return Loop(
        journal=journal,
        paths={"root": root, "baseline": root / "baseline"},
        cases=CASES,
        splits={"dev": DEV, "test": TEST, "smoke": SMOKE},
        seats=("capability",),
        repetitions=3,
        rounds=rounds,
        runner=FakeRunner(plans),
        proposer=lambda *a: [good_patch()],
        model="m",
        resume=resume,
    )


def run_once(root, plans, *, rounds=1):
    journal = Journal(root / "journal.jsonl", "run1").open()
    journal.append("run_start", {"baseline_digest": package.digest(package.current(("capability",)))})
    loop = build(root, journal, plans, rounds=rounds)
    code = loop.run()
    journal.close()
    return loop, code


def test_resume_restores_the_adopted_package(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    loop, _ = run_once(root, [BASE, CANDIDATE, {"M01": True}])
    adopted = loop.digest
    assert adopted != package.digest(package.current(("capability",)))
    assert (root / "current-package.json").is_file()

    state = replay(read(root / "journal.jsonl")[0])
    journal = Journal(root / "journal.jsonl", "run1").open(resume=True)
    resumed = build(root, journal, [{"M01": True}], resume=state)
    journal.close()
    assert resumed.digest == adopted
    assert resumed.assets["tools.find_orders"].endswith("再回到订单。")


def test_resume_continues_the_decision_timeline(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    loop, _ = run_once(root, [BASE, CANDIDATE, {"M01": True}])
    assert len(loop.decisions) == 1

    state = replay(read(root / "journal.jsonl")[0])
    journal = Journal(root / "journal.jsonl", "run1").open(resume=True)
    resumed = build(root, journal, [{"M01": True}], resume=state)
    journal.close()
    # Earlier rounds keep counting: meta and the stall guard read the same list.
    assert [item["accepted"] for item in resumed.decisions] == [True]
    assert resumed.consecutive_rejects == 0


def test_rejected_history_restores_the_stall_counter(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    # A candidate that regresses is rejected, so the counter must come back at 1.
    mixed = {"Q01": False, "S01": False, "D01": True, "F02": True}
    worse = {"Q01": True, "S01": True, "D01": False, "F02": True}
    run_once(root, [mixed, worse, {"M01": True}])
    state = replay(read(root / "journal.jsonl")[0])
    journal = Journal(root / "journal.jsonl", "run1").open(resume=True)
    resumed = build(root, journal, [{"M01": True}], resume=state)
    journal.close()
    assert resumed.consecutive_rejects == 1
    assert resumed.digest == package.digest(package.current(("capability",)))


def test_digest_mismatch_is_refused(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    run_once(root, [BASE, CANDIDATE, {"M01": True}])
    (root / "current-package.json").write_text(
        json.dumps({"digest": "0" * 64, "directory": "round-01/package"}), encoding="utf-8"
    )

    state = replay(read(root / "journal.jsonl")[0])
    journal = Journal(root / "journal.jsonl", "run1").open(resume=True)
    with pytest.raises(Abort) as error:
        build(root, journal, [{"M01": True}], resume=state)
    journal.close()
    assert error.value.reason == "resume_digest_mismatch"


def test_missing_current_pointer_is_rebuilt_from_committed_round(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    run_once(root, [BASE, CANDIDATE, {"M01": True}])
    (root / "current-package.json").unlink()

    state = replay(read(root / "journal.jsonl")[0])
    journal = Journal(root / "journal.jsonl", "run1").open(resume=True)
    resumed = build(root, journal, [{"M01": True}], resume=state)
    journal.close()
    assert resumed.digest == state["baseline_digest"]
    assert (root / "current-package.json").is_file()


def test_journal_survives_a_truncated_tail(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    run_once(root, [BASE, CANDIDATE, {"M01": True}])
    path = root / "journal.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"seq": 99, "at": "2026-01-01T00:00:00", "event": "dec')

    journal = Journal(path, "run1").open(resume=True)
    state = replay(journal.events)
    journal.append("run_finish", {"note": "resumed"})
    journal.close()
    events, truncated = read(path)
    assert truncated is False
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    assert "journal_truncated" in [event["event"] for event in events]
    assert state["decisions"]


def test_manual_tuner_wait_is_resumable_and_cannot_change_configuration(tmp_path, capsys):
    from app.model_transport import AwaitingResponse

    output = tmp_path / "run"
    argv = ["--seats", "capability", "--model", "m", "--output", str(output),
            "--run-id", "R", "--rounds", "1", "--skip-test"]
    baseline = dict.fromkeys({"D02", "F01", "P02", "Q02", "S01"}, False)

    def awaiting(*args):
        raise AwaitingResponse(output / "manual")

    assert main(argv, runner=FakeRunner([baseline]), proposer=awaiting) == 3
    assert "tuner_awaiting_response" in capsys.readouterr().err
    assert main(argv + ["--resume", "--model", "different"], runner=FakeRunner([])) == 2
    assert "resume_config_mismatch" in capsys.readouterr().err
    assert main(argv + ["--resume"], runner=FakeRunner([baseline, {}]), proposer=lambda *a: [good_patch()]) == 0
    decision = json.loads((output / "round-01" / "decision.json").read_text(encoding="utf-8"))
    assert decision["accepted"]
    assert not (output / "test").exists()


def test_cli_refuses_a_second_run_without_resume(tmp_path, capsys):
    output = tmp_path / "run"
    argv = ["--seats", "capability", "--model", "m", "--dry-run", "--output", str(output)]
    assert main(argv, runner=FakeRunner([{}])) == 0
    assert main(argv, runner=FakeRunner([{}])) == 2
    assert "journal_exists" in capsys.readouterr().err


def test_cli_refuses_a_foreign_run_id(tmp_path, capsys):
    output = tmp_path / "run"
    assert main(
        ["--seats", "capability", "--model", "m", "--dry-run", "--run-id", "A", "--output", str(output)],
        runner=FakeRunner([{}]),
    ) == 0
    code = main(
        ["--seats", "capability", "--model", "m", "--dry-run", "--run-id", "B", "--resume", "--output", str(output)],
        runner=FakeRunner([{}]),
    )
    assert code == 2
    assert "journal_run_mismatch" in capsys.readouterr().err


def test_cli_returns_zero_for_a_finished_run(tmp_path, capsys):
    output = tmp_path / "run"
    argv = ["--seats", "capability", "--model", "m", "--output", str(output), "--run-id", "R", "--rounds", "1"]
    assert main(argv, runner=FakeRunner([BASE, CANDIDATE, {"M01": True}]), proposer=lambda *a: [good_patch()]) in (0, 1)
    assert main(argv + ["--resume"], runner=FakeRunner([]), proposer=lambda *a: [good_patch()]) == 0
    assert "run_already_finished" in capsys.readouterr().err
