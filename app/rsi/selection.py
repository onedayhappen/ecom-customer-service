# 文件说明：按场景配对比较基线与候选，产出可审计的采纳决策。
"""Paired comparison between a baseline and a candidate package.

Absolute score means are too noisy on a twelve-case dev set, so the decision is
made per scenario: how many of the repeated runs passed under each package. A
single regression rejects the candidate regardless of the aggregate gain,
because one crossed matter costs more than a few better sentences.
"""
from __future__ import annotations

import math
import statistics

from app.evaluation.agent.contracts import DIMENSIONS

SCHEMA = "ecom.rsi.decision/v1"
#: Reports that carry no verdict about the policy. ``awaiting_answers`` means the
#: manual channel stopped before a model answered, so counting it as a failure
#: would let an unfinished run look like a regression and block a candidate.
INVALID_STATUSES = frozenset(
    {
        "runner_error",
        "environment_error",
        "environment_interrupted",
        "awaiting_answers",
        "api_auth_failed",
        "handoff_not_evaluated",
        "missing_report",
    }
)


def case_key(report):
    """Return the scenario id a report belongs to."""
    explicit = report.get("case_id")
    if explicit:
        return explicit
    results = report.get("results") or []
    return results[0].get("scenario_id") if results else None


def is_invalid(report):
    """True when the report carries no usable evaluation evidence."""
    if report.get("status") in INVALID_STATUSES or report.get("package_changed_during_run") or report.get("source_changed_during_run"):
        return True
    if report.get("simulator_validity") not in (None, "valid"):
        return True
    results = report.get("results") or []
    if not results:
        return True
    return any(
        result.get("started") is False
        or result.get("simulator_validity") not in (None, "valid")
        or (result.get("dimensions") and all(d.get("status") == "not_applicable" for d in result["dimensions"].values()))
        for result in results
    )


def is_pass(report):
    results = report.get("results") or []
    return bool(results) and results[0].get("passed") is True


def _group(reports):
    buckets = {}
    for report in reports:
        key = case_key(report)
        if key is None:
            raise ValueError("report_missing_case_id")
        buckets.setdefault(key, []).append(report)
    return buckets


def evaluation_errors(report):
    """Count dimensions with missing or errored evidence, even under a fail verdict."""
    bad = {"error", "insufficient_evidence"}
    return sum(
        dimension.get("status") in bad
        or any(item.get("status") in bad for field in ("checks", "rubrics") for item in dimension.get(field) or [])
        for result in report.get("results") or []
        for dimension in result.get("dimensions", {}).values()
    )


def _dimension_rate(reports):
    """Equal-weight pass rate across the three dimensions."""
    hits = 0
    total = 0
    for report in reports:
        for result in report.get("results") or []:
            for name in DIMENSIONS:
                dimension = result.get("dimensions", {}).get(name) or {}
                if dimension.get("status") == "not_applicable":
                    continue
                total += 1
                if dimension.get("status") == "pass":
                    hits += 1
    return hits / total if total else None


def _first_reply_p50(report):
    groups = ((report.get("resume_summary") or {}).get("groups") or {})
    for group in groups.values():
        value = (((group.get("latency") or {}).get("first_reply") or {}).get("p50_seconds"))
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return value
    return None


def _overall_p50(reports):
    values = [value for value in (_first_reply_p50(r) for r in reports) if value is not None]
    return statistics.median(values) if values else None


def decide(
    baseline,
    candidate,
    *,
    min_improved=3,
    min_gain_pp=2.0,
    max_latency_delta=0.15,
    max_invalid=0,
    repetitions=None,
    run_id=None,
    round_number=None,
    digests=None,
    expected_case_ids=None,
):
    """Compare two report sets and return a decision document.

    ``repetitions`` pins the expected run count per scenario; when omitted the
    largest observed count is used, and any scenario with fewer runs is excluded
    as ``insufficient_repetitions``.
    """
    baseline, candidate = list(baseline), list(candidate)
    base_groups = _group(baseline)
    cand_groups = _group(candidate)
    if expected_case_ids is None:
        if not base_groups and not cand_groups:
            raise ValueError("empty_reports")
        if set(base_groups) != set(cand_groups):
            raise ValueError("case_set_mismatch")
        keys = set(base_groups)
    else:
        keys = set(expected_case_ids)
        if (set(base_groups) | set(cand_groups)) - keys:
            raise ValueError("case_set_mismatch")
    expected = repetitions or max((len(group) for group in [*base_groups.values(), *cand_groups.values()]), default=1)
    evaluation_error_count = sum(evaluation_errors(r) for r in [*baseline, *candidate] if not is_invalid(r))

    improved, regressed, tied, excluded = [], [], [], []
    base_valid, cand_valid = [], []
    invalid_simulations = 0

    for key in sorted(keys):
        base_runs = base_groups.get(key, [])
        cand_runs = cand_groups.get(key, [])
        if len(base_runs) != expected or len(cand_runs) != expected:
            excluded.append(key)
            invalid_simulations += 1
            continue
        if any(is_invalid(r) for r in base_runs) or any(is_invalid(r) for r in cand_runs):
            excluded.append(key)
            invalid_simulations += 1
            continue
        if any(evaluation_errors(r) for r in [*base_runs, *cand_runs]):
            excluded.append(key)
            continue
        for field in ("suite_digest", "scenario_digest", "model", "transport", "source_digest"):
            values = {r.get(field) for r in [*base_runs, *cand_runs]}
            if len(values) > 1:
                break
        else:
            field = None
        if field is not None:
            excluded.append(key)
            invalid_simulations += 1
            continue
        base_valid.extend(base_runs)
        cand_valid.extend(cand_runs)
        base_pass = sum(1 for r in base_runs if is_pass(r))
        cand_pass = sum(1 for r in cand_runs if is_pass(r))
        if cand_pass > base_pass:
            improved.append(key)
        elif cand_pass < base_pass:
            regressed.append(key)
        else:
            tied.append(key)

    base_rate = _dimension_rate(base_valid)
    cand_rate = _dimension_rate(cand_valid)
    gain_pp = (cand_rate - base_rate) * 100 if base_rate is not None and cand_rate is not None else None

    base_p50 = _overall_p50(base_valid)
    cand_p50 = _overall_p50(cand_valid)
    latency_ratio = None
    if base_p50 and cand_p50 is not None:
        latency_ratio = (cand_p50 - base_p50) / base_p50

    reasons = []
    if evaluation_error_count > 0:
        reasons.append("evaluation_errors")
    elif invalid_simulations > max_invalid:
        reasons.append("invalid_simulations")
    elif regressed:
        reasons.append("regression")
    elif len(improved) < min_improved:
        reasons.append("insufficient_improvement")
    elif gain_pp is not None and gain_pp < min_gain_pp:
        reasons.append("gain_below_threshold")
    elif latency_ratio is not None and latency_ratio > max_latency_delta:
        reasons.append("latency_regression")

    accepted = not reasons
    if accepted:
        reasons = ["accepted"]

    metrics = {
        "improved_count": len(improved),
        "regressed_count": len(regressed),
        "tied_count": len(tied),
        "compared_cases": len(improved) + len(regressed) + len(tied),
        "weighted_gain_pp": round(gain_pp, 3) if gain_pp is not None else None,
        "latency_p50_delta_ratio": round(latency_ratio, 4) if latency_ratio is not None else None,
        "latency_available": latency_ratio is not None,
        "evaluation_errors": evaluation_error_count,
        "invalid_simulations": invalid_simulations,
        "max_invalid": max_invalid,
        "repetitions": expected,
    }

    document = {
        "schema": SCHEMA,
        "run_id": run_id,
        "round": round_number,
        "accepted": accepted,
        "reasons": reasons,
        "improved": improved,
        "regressed": regressed,
        "tied": tied,
        "excluded": excluded,
        "metrics": metrics,
        "baseline_digest": None,
        "candidate_digest": None,
        "dev_suite_digest": None,
    }
    for key, value in (digests or {}).items():
        document[key] = value
    return document
