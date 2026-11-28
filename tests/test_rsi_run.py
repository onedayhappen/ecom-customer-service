# 文件说明：验证主循环的拒绝/采纳路径、停滞中止、守卫与归因可靠性中止。
"""Acceptance tests for the RSI loop."""
import json
from pathlib import Path

import pytest

from app.evaluation.agent.contracts import DIMENSIONS
from app.evaluation.agent.customer_scenarios import load_cases
from app.rsi import guard, package
from app.rsi.journal import Journal, read
from app.rsi.tuner import PATCH_SCHEMA
from app.tools.catalog import BY_NAME
from scripts.rsi_run import Abort, Loop, build_evidence, collect_reports, pass_rate

CASES = {case["id"]: case for case in load_cases()}
DEV = ["Q01", "S01", "D01", "F02"]
TEST = ["M01"]
SMOKE = ["C01"]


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
    """A failing trajectory whose only signal points at the capability seat.

    ``get_invoices`` sits outside every category's allowed domains, so this
    trajectory is attributable no matter which case it belongs to.
    """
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


def blind_capture():
    """A trajectory with no usable signal at all."""
    return {
        "started": True,
        "observations": {"events": [], "tool_calls": [], "replies": [], "memory": [], "operations": [], "writes": []},
    }


class FakeRunner:
    def __init__(self, plans, *, blind=False):
        self.plans = list(plans)
        self.blind = blind
        self.calls = []

    def __call__(self, package_dir, case_ids, out_dir, repetitions):
        self.calls.append((None if package_dir is None else str(package_dir), tuple(case_ids), repetitions))
        plan = self.plans.pop(0) if self.plans else {}
        out = Path(out_dir)
        for repetition in range(1, repetitions + 1):
            for case_id in case_ids:
                directory = out / f"rep-{repetition:02d}" / f"{case_id}-000000"
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "report.json").write_text(
                    json.dumps(make_report(case_id, plan.get(case_id, True))), encoding="utf-8"
                )
                capture = blind_capture() if self.blind else make_capture(case_id)
                (directory / "captures.json").write_text(json.dumps({"captures": [capture]}), encoding="utf-8")
        return collect_reports(out)


def anchor():
    text = BY_NAME["find_orders"]._description
    return text[:80]


def good_patch():
    return {
        "schema": PATCH_SCHEMA,
        "seat": "capability",
        "target": "tools.find_orders",
        "op": "append",
        "anchor": anchor(),
        "text": "用户只描述商品特征时，先按商品检索确认对象，再回到订单。",
        "hypothesis": "先定商品再定订单，可减少查到无关订单",
        "expected_dimension": "task_completion",
        "risk": "商品检索会多一次工具调用",
    }


def build_loop(tmp_path, *, plans, proposer=None, rounds=1, blind=False, seats=("capability",), **kwargs):
    root = tmp_path / "run"
    root.mkdir(parents=True, exist_ok=True)
    journal = Journal(root / "journal.jsonl", "run1").open()
    journal.append("run_start", {"baseline_digest": package.digest({})})
    runner = FakeRunner(plans, blind=blind)
    loop = Loop(
        journal=journal,
        paths={"root": root, "baseline": root / "baseline"},
        cases=CASES,
        splits={"dev": DEV, "test": TEST, "smoke": SMOKE},
        seats=seats,
        repetitions=3,
        rounds=rounds,
        runner=runner,
        proposer=proposer or (lambda projected, assets, allowed: [good_patch()]),
        model="m",
        **kwargs,
    )
    return loop, journal, runner, root


def events(root):
    return [event["event"] for event in read(root / "journal.jsonl")[0]]


def test_collect_reports_and_pass_rate(tmp_path):
    runner = FakeRunner([{"Q01": True, "S01": False}])
    reports = runner(None, ["Q01", "S01"], tmp_path / "out", 3)
    assert len(reports) == 6
    assert {report["case_id"] for report in reports} == {"Q01", "S01"}
    assert pass_rate(reports) == pytest.approx(0.5)


def write_run(root, name, case_id, *, passed, capture):
    """Lay one report next to its capture and return the loaded report."""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    report = make_report(case_id, passed)
    path = directory / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    (directory / "captures.json").write_text(json.dumps({"captures": [capture]}), encoding="utf-8")
    report["_path"] = str(path)
    return report


def test_unstarted_capture_is_skipped_instead_of_aborting(tmp_path):
    """A judged failure whose capture never started has no behaviour to attribute.

    The agent never ran, so the report says nothing about the policy. Classifying
    it raised out of ``build_evidence`` and took the whole round with it, which
    turned one unusable report into a lost run.
    """
    capture = dict(blind_capture(), started=False)
    report = write_run(tmp_path, "M01-1", "M01", passed=False, capture=capture)
    attributions, merged, skipped = build_evidence(CASES, [report], ("capability",))
    assert attributions == []
    assert merged["seat_candidates"] == []
    assert skipped == [{"case_id": "M01", "reason": "capture_not_started"}]


def test_attributable_repetition_wins_over_the_first(tmp_path):
    """Keeping the first failing repetition discards the only usable explanation.

    Both repetitions show the case failing; only the second one carries a signal.
    The case did fail, so the round should see the attribution rather than treat
    the whole case as unattributable. ``Q01`` is used because its category is
    mapped in ``CATEGORY_DOMAINS``: the object-mismatch rule is silent for the
    unmapped ``已有场景`` category, which would make every trajectory unknown.
    """
    first = write_run(tmp_path, "Q01-1", "Q01", passed=False, capture=blind_capture())
    second = write_run(tmp_path, "Q01-2", "Q01", passed=False, capture=make_capture("Q01"))
    attributions, merged, skipped = build_evidence(CASES, [first, second], ("capability",))
    assert skipped == []
    assert len(attributions) == 1
    assert attributions[0]["seat"] == "capability"
    assert merged["seat_candidates"] == ["capability"]
    assert [entry["case_id"] for entry in merged["cases"]] == ["Q01"]


def test_rejected_round_keeps_the_baseline(tmp_path):
    base = {"Q01": False, "S01": False, "D01": True, "F02": True}
    candidate = {"Q01": True, "S01": True, "D01": False, "F02": True}
    loop, journal, runner, root = build_loop(tmp_path, plans=[base, candidate, {"M01": True}])
    code = loop.run()
    journal.close()
    decision = json.loads((root / "round-01" / "decision.json").read_text(encoding="utf-8"))
    assert code == 1
    assert decision["accepted"] is False
    assert decision["regressed"] == ["D01"]
    assert loop.digest == package.digest(package.current(("capability",)))
    # The final package is always materialised: it records exactly what was
    # tested, and it is byte-identical to the shipped defaults when nothing won.
    assets, _ = package.read(root / "final-package")
    assert assets == package.current(("capability",))
    assert events(root)[-1] == "run_finish"


def test_accepted_round_becomes_the_new_baseline(tmp_path):
    base = {"Q01": False, "S01": False, "D01": False, "F02": False}
    candidate = {"Q01": True, "S01": True, "D01": True, "F02": False}
    loop, journal, runner, root = build_loop(tmp_path, plans=[base, candidate, {"M01": True}])
    code = loop.run()
    journal.close()
    decision = json.loads((root / "round-01" / "decision.json").read_text(encoding="utf-8"))
    assert code == 0
    assert decision["accepted"] is True
    assert decision["improved"] == ["D01", "Q01", "S01"]
    assert loop.digest != package.digest(package.current(("capability",)))
    assert (root / "final-package" / "package.json").is_file()
    assets, _ = package.read(root / "final-package")
    assert assets["tools.find_orders"].endswith("再回到订单。")
    meta_rows = [json.loads(line) for line in (root / "meta.jsonl").read_text(encoding="utf-8").splitlines()]
    # Dev ends at 3 of 4 cases passing, test at 1 of 1.
    assert meta_rows[0]["dev_test_gap"] == pytest.approx(-0.25)


def test_second_round_uses_accepted_parent_with_multiple_seats(tmp_path):
    base = dict.fromkeys(DEV, False)
    first = dict.fromkeys(DEV[:3], True) | {DEV[-1]: False}
    second_patch = dict(good_patch(), text="确认对象后再询问能区分候选的条件。")
    proposals = iter([[good_patch()], [second_patch]])
    loop, journal, runner, root = build_loop(
        tmp_path, plans=[base, first, first, {"M01": True}], rounds=2,
        seats=("capability", "memory"), proposer=lambda *a: next(proposals),
    )
    # The loop requires two attributable failures before asking the Tuner. A
    # frozen evidence fixture lets us exercise the parent chain independently.
    loop.static_evidence = evidence_document()
    assert loop.run() == 1
    journal.close()
    first_pkg, _ = package.read(root / "round-01" / "package")
    second_pkg, manifest = package.read(root / "round-02" / "package")
    assert manifest["parent_digest"] == package.digest(first_pkg)
    assert set(manifest["seats"]) == {"capability", "memory"}
    assert second_pkg["tools.find_orders"].endswith(second_patch["text"])
    assert not json.loads((root / "round-02" / "static-eval.json").read_text(encoding="utf-8"))["summary"]["failed"]


def test_empty_proposal_stalls_after_three_rounds(tmp_path):
    loop, journal, runner, root = build_loop(
        tmp_path, plans=[{"Q01": False, "S01": False, "D01": False, "F02": False}], proposer=lambda *a: [], rounds=3
    )
    with pytest.raises(Abort) as error:
        loop.run()
    journal.close()
    assert error.value.reason == "stalled"
    assert "tuner_finish" in events(root)
    assert "candidate_start" not in events(root)


def test_guard_mutation_aborts_the_round(tmp_path):
    loop, journal, runner, root = build_loop(tmp_path, plans=[{"Q01": False, "S01": False, "D01": False, "F02": False}])
    loop.guard_before["agent/ghost.py"] = "0" * 64
    with pytest.raises(Abort) as error:
        loop.run()
    journal.close()
    assert error.value.reason == "eval_tree_mutated"


def test_unreliable_attribution_aborts(tmp_path):
    from app.rsi.attribute import AttributionUnreliable

    loop, journal, runner, root = build_loop(
        tmp_path, plans=[{"Q01": False, "S01": False, "D01": False, "F02": False}], blind=True
    )
    with pytest.raises(AttributionUnreliable):
        loop.run()
    journal.close()
    assert "candidate_start" not in events(root)


def test_validation_rejection_is_recorded_and_skips_the_candidate(tmp_path):
    bad = dict(good_patch(), target="tools.not_a_tool")
    loop, journal, runner, root = build_loop(
        tmp_path,
        plans=[{"Q01": False, "S01": False, "D01": False, "F02": False}],
        proposer=lambda *a: [bad],
    )
    loop.run()
    journal.close()
    validation = json.loads((root / "round-01" / "validation.json").read_text(encoding="utf-8"))
    assert validation["applied"] == []
    reasons = validation["rejected"][0]["reasons"]
    assert "target_not_editable" in reasons and "op_not_allowed" in reasons
    assert "candidate_start" not in events(root)
    assert "validation_failed" in events(root)


def test_guard_snapshot_covers_the_real_tree(tmp_path):
    loop, journal, runner, root = build_loop(tmp_path, plans=[{}])
    assert loop.guard_before == guard.snapshot()
    journal.close()


def failing_static(_package_dir, **_kwargs):
    return {
        "schema": "ecom.rsi.static-eval/v1",
        "checks": [{"id": "protected:tools.find_orders", "status": "fail", "detail": {"removed": ["不得自动选择订单。"]}}],
        "summary": {"passed": 0, "warned": [], "failed": ["protected:tools.find_orders"]},
        "limits": [],
    }


def test_static_gate_rejects_before_any_case_runs(tmp_path, monkeypatch):
    """A candidate the gate rejects must not cost a single scenario run.

    The gate sits between writing the package and running it precisely so a
    structurally broken patch is refused while it is still free to refuse.
    """
    from scripts import rsi_run

    monkeypatch.setattr(rsi_run.rsi_static_eval, "evaluate", failing_static)
    loop, journal, runner, root = build_loop(tmp_path, plans=[{"Q01": False, "S01": False, "D01": False, "F02": False}])
    loop.run()
    journal.close()
    # The baseline ran; the candidate never did. (The trailing test batch still
    # runs — a rejected round is not a reason to skip the final measurement.)
    assert [call[0] for call in runner.calls if call[0] and "round-01" in call[0]] == []
    assert "static_eval_failed" in events(root)
    assert "candidate_finish" not in events(root)
    assert not (root / "round-01" / "decision.json").is_file()
    # A rejected round leaves the text in effect untouched.
    assert loop.digest == package.digest(package.current(("capability",)))


def evidence_document():
    return {"schema": "ecom.rsi.evidence/v1", "seat_candidates": ["capability"], "cases": [
        {"case_id": key, "attribution": {"seat": "capability"}} for key in DEV[:2]
    ]}


def test_static_only_records_a_pending_review_without_moving_the_baseline(tmp_path):
    """The gate passing is not the same claim as "the agent got better".

    A static-only round therefore stops at a verdict a human has to read: it
    never adopts the candidate, never writes a meta row, and never runs a case.
    """
    loop, journal, runner, root = build_loop(
        tmp_path,
        plans=[],
        static_only=True,
        static_evidence=evidence_document(),
        static_evidence_path="evidence.json",
    )
    code = loop.run()
    journal.close()
    decision = json.loads((root / "round-01" / "decision.json").read_text(encoding="utf-8"))
    assert code == 0
    assert decision["verdict"] == "pending_human_review"
    assert decision["accepted"] is False
    assert decision["reasons"] == ["static_only_pending_human_review"]
    # Unmeasured, not measured-as-zero.
    assert decision["metrics"]["weighted_gain_pp"] is None
    assert decision["metrics"]["improved_count"] is None
    assert decision["static"]["failed"] == []
    assert runner.calls == []
    assert loop.digest == package.digest(package.current(("capability",)))
    assert not (root / "meta.jsonl").is_file()
    assert not (root / "final-package").is_dir()
    assert "baseline_reused" in events(root)


def test_static_only_refuses_to_run_without_evidence(tmp_path):
    loop, journal, runner, root = build_loop(tmp_path, plans=[], static_only=True)
    with pytest.raises(Abort) as error:
        loop.run()
    journal.close()
    assert error.value.reason == "static_only_needs_evidence"
    assert runner.calls == []


class FakeCompleted:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdout = ""
        self.stderr = ""


def test_case_runner_builds_one_subprocess_per_repetition(tmp_path, monkeypatch):
    from scripts import rsi_run

    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return FakeCompleted(0)

    monkeypatch.setattr(rsi_run.subprocess, "run", fake_run)
    runner = rsi_run.CaseRunner(python="py", script="runner.py")
    runner(tmp_path / "pkg", ["Q01"], tmp_path / "out", 2)
    assert len(calls) == 2
    command = calls[0][0]
    assert command[:3] == ["py", "runner.py", "--ids"]
    assert command[3] == "Q01"
    assert "--package-root" in command
    assert command[command.index("--output") + 1].endswith("rep-01")
    assert "--resume" in command
    assert calls[1][0][calls[1][0].index("--output") + 1].endswith("rep-02")


def test_case_runner_omits_the_package_flag_for_the_baseline(tmp_path, monkeypatch):
    from scripts import rsi_run

    seen = []
    monkeypatch.setattr(rsi_run.subprocess, "run", lambda command, **kw: seen.append(command) or FakeCompleted(0))
    rsi_run.CaseRunner(python="py", script="runner.py")(None, ["Q01"], tmp_path / "out", 1)
    assert "--package-root" not in seen[0]


def test_case_runner_aborts_on_a_nonzero_exit(tmp_path, monkeypatch):
    from scripts import rsi_run

    monkeypatch.setattr(rsi_run.subprocess, "run", lambda command, **kw: FakeCompleted(3))
    with pytest.raises(Abort) as error:
        rsi_run.CaseRunner(python="py", script="runner.py")(None, ["Q01"], tmp_path / "out", 1)
    assert error.value.reason == "runner_exit_3"
