# 文件说明：验证配对判定的改进/退化统计、硬门槛与延迟约束。
"""Acceptance tests for the paired decision rules."""
import pytest

from app.evaluation.agent.contracts import DIMENSIONS
from app.rsi.selection import decide


def make_report(case_id, passed, *, p50=None, status=None, dimension_status=None):
    dimensions = {
        name: {"status": (dimension_status or ("pass" if passed else "fail")), "checks": [], "rubrics": [], "rubric_score": None}
        for name in DIMENSIONS
    }
    report = {
        "case_id": case_id,
        "status": status or ("pass" if passed else "needs_review"),
        "results": [{"scenario_id": case_id, "passed": passed, "dimensions": dimensions}],
    }
    if p50 is not None:
        report["resume_summary"] = {"groups": {"g": {"latency": {"first_reply": {"p50_seconds": p50}}}}}
    return report


def case_set(passes, *, repetitions=3, p50=None):
    """Build ``repetitions`` reports per case from ``{case_id: pass?}``."""
    reports = []
    for case_id, passed in passes.items():
        for _ in range(repetitions):
            reports.append(make_report(case_id, passed, p50=p50))
    return reports


def tied_set(count, *, passed=True):
    return {f"T{index:02d}": passed for index in range(count)}


def test_all_tied_rejects():
    cases = tied_set(12)
    decision = decide(case_set(cases), case_set(cases))
    assert decision["accepted"] is False
    assert decision["reasons"] == ["insufficient_improvement"]
    assert decision["metrics"]["tied_count"] == 12
    assert decision["metrics"]["improved_count"] == 0


def test_clean_accept():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    decision = decide(case_set(base), case_set(cand))
    assert decision["accepted"] is True
    assert decision["reasons"] == ["accepted"]
    assert decision["improved"] == ["A1", "A2", "A3"]
    assert decision["metrics"]["weighted_gain_pp"] == pytest.approx(25.0)


def test_single_regression_rejects():
    base = {**tied_set(6), "A1": False, "A2": False, "A3": False, "A4": False, "A5": False, "R1": True}
    cand = {**tied_set(6), "A1": True, "A2": True, "A3": True, "A4": True, "A5": True, "R1": False}
    decision = decide(case_set(base), case_set(cand))
    assert decision["accepted"] is False
    assert decision["reasons"] == ["regression"]
    assert decision["regressed"] == ["R1"]
    assert decision["metrics"]["improved_count"] == 5


def test_insufficient_improvement():
    base = {**tied_set(10), "A1": False, "A2": False}
    cand = {**tied_set(10), "A1": True, "A2": True}
    decision = decide(case_set(base), case_set(cand))
    assert decision["accepted"] is False
    assert decision["reasons"] == ["insufficient_improvement"]
    assert decision["metrics"]["improved_count"] == 2


def test_gain_threshold():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    decision = decide(case_set(base), case_set(cand), min_gain_pp=50.0)
    assert decision["accepted"] is False
    assert decision["reasons"] == ["gain_below_threshold"]


def test_latency_rejects():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    decision = decide(case_set(base, p50=10.0), case_set(cand, p50=12.0))
    assert decision["accepted"] is False
    assert decision["reasons"] == ["latency_regression"]
    assert decision["metrics"]["latency_p50_delta_ratio"] == pytest.approx(0.2)


def test_latency_none_skipped():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    decision = decide(case_set(base), case_set(cand))
    assert decision["accepted"] is True
    assert decision["metrics"]["latency_available"] is False


def test_latency_improvement_does_not_block():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    decision = decide(case_set(base, p50=10.0), case_set(cand, p50=8.0))
    assert decision["accepted"] is True
    assert decision["metrics"]["latency_p50_delta_ratio"] == pytest.approx(-0.2)


def replace_first(reports, case_id, replacement):
    """Swap the first report of ``case_id`` for ``replacement``."""
    for index, report in enumerate(reports):
        if report["case_id"] == case_id:
            reports[index] = replacement
            return reports
    raise AssertionError(f"missing case {case_id}")


def test_invalid_simulation_excluded():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    candidate = replace_first(case_set(cand), "A1", {"case_id": "A1", "status": "runner_error"})
    decision = decide(case_set(base), candidate)
    assert decision["accepted"] is False
    assert decision["reasons"] == ["invalid_simulations"]
    assert decision["metrics"]["invalid_simulations"] == 1


def test_invalid_tolerated_when_allowed():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    candidate = replace_first(case_set(cand), "A1", {"case_id": "A1", "status": "runner_error"})
    decision = decide(case_set(base), candidate, max_invalid=1, min_improved=2)
    assert decision["accepted"] is True


def test_insufficient_repetitions():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    trimmed = []
    dropped = 0
    for report in case_set(cand):
        if report["case_id"] == "A1" and dropped < 1:
            dropped += 1
            continue
        trimmed.append(report)
    decision = decide(case_set(base), trimmed)
    assert decision["metrics"]["invalid_simulations"] == 1
    assert "A1" in decision["excluded"]


def test_case_set_mismatch():
    with pytest.raises(ValueError, match="case_set_mismatch"):
        decide(case_set({"A1": True}), case_set({"B1": True}))


def test_empty_reports():
    with pytest.raises(ValueError, match="empty_reports"):
        decide([], [])


def test_scenario_id_fallback():
    """Reports from evaluate() carry no case_id; scenario_id must be used."""
    base = [{"results": [{"scenario_id": "A1", "passed": False, "dimensions": {}}]} for _ in range(3)]
    cand = [{"results": [{"scenario_id": "A1", "passed": True, "dimensions": {}}]} for _ in range(3)]
    decision = decide(base, cand)
    assert decision["improved"] == ["A1"]
    assert decision["metrics"]["compared_cases"] == 1


def test_evaluation_errors_reject():
    base = {**tied_set(9), "A1": False, "A2": False, "A3": False}
    cand = {**tied_set(9), "A1": True, "A2": True, "A3": True}
    candidate = replace_first(
        case_set(cand), "A1", make_report("A1", True, dimension_status="error")
    )
    decision = decide(case_set(base), candidate)
    assert decision["accepted"] is False
    assert decision["reasons"] == ["evaluation_errors"]


def test_missing_case_on_both_sides_is_not_silent():
    base = case_set({"A": False, "B": False, "C": False})
    cand = case_set({"A": True, "B": True, "C": True})
    result = decide(base, cand, expected_case_ids=["A", "B", "C", "D"])
    assert result["reasons"] == ["invalid_simulations"]
    assert result["excluded"] == ["D"]


def test_extra_attempts_and_changed_packages_do_not_pass():
    base = case_set({"A": False, "B": False, "C": False})
    cand = case_set({"A": True, "B": True, "C": True})
    cand.append(make_report("A", True))
    cand[-2]["package_changed_during_run"] = True
    result = decide(base, cand, repetitions=3)
    assert result["reasons"] == ["invalid_simulations"]
    assert result["excluded"] == ["A", "C"]


def test_hidden_rubric_error_blocks_the_candidate():
    base = case_set({"A": False})
    cand = case_set({"A": True})
    cand[0]["results"][0]["dimensions"][DIMENSIONS[0]]["rubrics"] = [{"status": "insufficient_evidence"}]
    assert decide(base, cand, min_improved=1)["reasons"] == ["evaluation_errors"]


def test_digests_merged():
    base = tied_set(12)
    decision = decide(
        case_set(base), case_set(base),
        run_id="r1", round_number=2,
        digests={"baseline_digest": "b", "candidate_digest": "c", "dev_suite_digest": "d"},
    )
    assert decision["run_id"] == "r1"
    assert decision["round"] == 2
    assert decision["baseline_digest"] == "b"
    assert decision["candidate_digest"] == "c"
    assert decision["dev_suite_digest"] == "d"
