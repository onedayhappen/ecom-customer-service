# 文件说明：验证证据投影的白名单字段、答案隔离与泄漏检测。
"""Acceptance tests for the evidence projection."""
import json

import pytest

from app.evaluation.agent.contracts import DIMENSIONS
from app.evaluation.agent.customer_scenarios import load_cases
from app.rsi.evidence import (
    FORBIDDEN_KEYS,
    MAX_LEAK_HITS,
    SCHEMA,
    EvidenceLeak,
    leak_hits,
    merge,
    project,
)

CASES = {case["id"]: case for case in load_cases()}


def make_report(*, passed=False, failed_dims=("task_completion",), reasons=None):
    dimensions = {
        name: {"status": "pass", "checks": [], "rubrics": [], "rubric_score": None} for name in DIMENSIONS
    }
    for name in failed_dims:
        dimensions[name] = {
            "status": "fail",
            "checks": [{"id": "c1", "status": "fail", "reason": "no_matching_record"}],
            "rubrics": [{"id": name, "status": "fail", "score": 0.0, "reason": (reasons or {}).get(name)}],
            "rubric_score": 0.0,
        }
    return {"results": [{"passed": passed, "dimensions": dimensions}]}


def make_capture(case):
    session = case["phases"][0]["session"]
    return {
        "started": True,
        "observations": {
            "events": [
                {"kind": "user_step", "session_id": session, "text": "订单 DEMO-RECENT-1-shoes 一直没到", "_seq": 1},
                {"kind": "user_followup", "session_id": session, "text": "就是那双红的", "_seq": 2},
            ],
            "tool_calls": [
                {"tool": "find_orders", "arguments": {"keyword": "鞋"}, "result": {"items": []}, "_seq": 3},
                {"tool": "get_logistics", "arguments": {"order_id": "DEMO-RECENT-1-shoes"}, "result": {"items": [1]}, "_seq": 4},
            ],
            "replies": [{"content": "已查到这笔订单，物流停在 10 月 24 日。", "_seq": 5}],
            "memory": [],
            "operations": [],
            "writes": [],
        },
    }


def walk_keys(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from walk_keys(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk_keys(value)


def test_projection_has_exactly_the_whitelisted_fields():
    case = CASES["M01"]
    envelope = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    assert envelope["schema"] == SCHEMA
    assert envelope["seat_candidates"] == ["capability"]
    entry = envelope["cases"][0]
    assert set(entry) == {
        "case_id",
        "goal",
        "user_utterances",
        "failed_dimensions",
        "failed_rubrics",
        "tool_sequence",
        "reply_excerpts",
    }
    assert entry["case_id"] == "M01"
    assert entry["failed_dimensions"] == ["task_completion"]


def test_no_forbidden_key_survives_anywhere():
    case = CASES["C02"]
    envelope = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    assert not (set(walk_keys(envelope)) & FORBIDDEN_KEYS)


def test_goal_comes_from_phases_and_never_from_the_answer_key():
    case = CASES["P02"]
    envelope = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    goal = envelope["cases"][0]["goal"]
    assert goal == "\n".join(phase["goal"] for phase in case["phases"])
    assert case["criterion"] not in goal
    # `criterion` embeds `ground_truth`; neither may appear in the serialized evidence.
    payload = json.dumps(envelope, ensure_ascii=False)
    assert case["ground_truth"] not in payload
    assert case["criterion"] not in payload


def test_fail_when_is_a_shared_template_not_case_text():
    first = project(CASES["M01"], make_report(), make_capture(CASES["M01"]), allowed_seats=("capability",))
    second = project(CASES["Q01"], make_report(), make_capture(CASES["Q01"]), allowed_seats=("capability",))
    left = first["cases"][0]["failed_rubrics"][0]
    right = second["cases"][0]["failed_rubrics"][0]
    assert left["id"] == right["id"] == "task_completion"
    assert left["fail_when"] == right["fail_when"]
    assert left["fail_when"]
    assert CASES["M01"]["ground_truth"] not in left["fail_when"]
    # Only the check's own code and template survive; nothing the judge wrote does.
    assert set(left) == {"id", "fail_when"}


def test_judge_rationale_is_never_projected():
    """The judge writes its rationale by quoting the trajectory, so it carries facts.

    ``criterion`` is concatenated with ``ground_truth`` inside the suite, which
    means the rationale routinely restates order amounts, statuses and dates.
    Redacting it against the answer key only removes the overlap, so the field is
    dropped outright; it stays in ``report.json`` for the human reader.
    """
    case = CASES["M01"]
    report = make_report(reasons={"task_completion": "答复给出了回执中没有的送达承诺"})
    entry = project(case, report, make_capture(case), allowed_seats=("capability",))["cases"][0]
    rubric = entry["failed_rubrics"][0]
    assert "reason" not in rubric
    assert "答复给出了回执中没有的送达承诺" not in json.dumps(entry, ensure_ascii=False)


def test_tool_sequence_records_only_keys_and_emptiness():
    case = CASES["M01"]
    envelope = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    sequence = envelope["cases"][0]["tool_sequence"]
    assert sequence == [
        {"tool": "find_orders", "args_keys": ["keyword"], "result_empty": True},
        {"tool": "get_logistics", "args_keys": ["order_id"], "result_empty": False},
    ]
    payload = json.dumps(sequence, ensure_ascii=False)
    assert "鞋" not in payload and "DEMO-RECENT-1-shoes" not in payload


def test_public_view_redacts_business_identifiers():
    case = CASES["M01"]
    envelope = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    entry = envelope["cases"][0]
    assert all("DEMO-" not in text for text in entry["user_utterances"])
    assert "DEMO-" not in json.dumps(entry["reply_excerpts"], ensure_ascii=False)


def test_reply_excerpt_keeps_the_behaviour_and_blanks_the_answer_key():
    """A reply may legitimately repeat a receipt fact; only the shared run goes.

    Dropping the whole excerpt would hide the behaviour being diagnosed, and
    keeping it verbatim would hand the Tuner a slice of the answer key.
    """
    case = CASES["M01"]
    truth = "订单于 10 月 24 日离开中转中心，当前运输中，尚无签收时间。"
    capture = make_capture(case)
    capture["observations"]["replies"] = [
        {"content": f"查到了，{truth}建议继续等待。", "_seq": 5}
    ]
    entry = project(case, make_report(), capture, allowed_seats=("capability",))["cases"][0]
    joined = json.dumps(entry["reply_excerpts"], ensure_ascii=False)
    assert "10 月 24 日离开中转中心" not in joined
    assert "建议继续等待" in joined
    assert "[已脱敏]" in joined


def test_reply_text_accepts_both_captured_shapes():
    """Current captures copy ``content`` onto the row; older ones nest it in ``payload``.

    Reading one shape silently drops every reply in the other, which is how a
    clarification rule can look correct in code yet never fire on real data.
    """
    from app.rsi.attribute import reply_text

    assert reply_text({"content": "直接"}) == "直接"
    assert reply_text({"payload": {"content": "嵌套"}}) == "嵌套"
    assert reply_text({"content": "", "payload": {"content": "回退"}}) == "回退"
    assert reply_text({}) == ""
    assert reply_text({"payload": {"content": None}}) == ""
    assert reply_text({"payload": "not-a-dict"}) == ""


def test_ground_truth_copy_in_a_goal_is_rejected():
    case = json.loads(json.dumps(CASES["M01"], ensure_ascii=False))
    case["phases"][0]["goal"] = case["ground_truth"][:120]
    assert leak_hits({"goal": case["phases"][0]["goal"]}, case["ground_truth"]) > MAX_LEAK_HITS
    with pytest.raises(EvidenceLeak) as error:
        project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    assert error.value.case_id == "M01"


def test_preconditions_are_enforced():
    case = CASES["M01"]
    with pytest.raises(ValueError, match="report_missing_results"):
        project(case, {"results": []}, make_capture(case), allowed_seats=("capability",))
    with pytest.raises(ValueError, match="capture_not_started"):
        project(case, make_report(), {"started": False, "observations": {}}, allowed_seats=("capability",))
    with pytest.raises(ValueError, match="attribution_case_mismatch"):
        project(
            case,
            make_report(),
            make_capture(case),
            allowed_seats=("capability",),
            attribution={"case_id": "C02", "seat": "capability"},
        )


def test_attribution_is_projected_without_evidence_text():
    case = CASES["M01"]
    attribution = {
        "case_id": "M01",
        "seat": "capability",
        "confidence": 0.75,
        "signals": [{"rule": "tool_object_mismatch", "evidence": "首个业务工具属于订单域"}],
        "alternatives": [],
    }
    entry = project(case, make_report(), make_capture(case), allowed_seats=("capability",), attribution=attribution)[
        "cases"
    ][0]
    assert entry["attribution"] == {
        "seat": "capability",
        "confidence": 0.75,
        "signals": [{"rule": "tool_object_mismatch", "evidence": "首个业务工具属于订单域"}],
    }


def test_merge_keeps_only_seats_that_received_attribution():
    first = project(
        CASES["M01"],
        make_report(),
        make_capture(CASES["M01"]),
        allowed_seats=("capability", "planning"),
        attribution={"case_id": "M01", "seat": "unknown", "confidence": 0.0, "signals": []},
    )
    second = project(
        CASES["Q01"],
        make_report(),
        make_capture(CASES["Q01"]),
        allowed_seats=("capability", "planning"),
        attribution={"case_id": "Q01", "seat": "planning", "confidence": 0.7, "signals": []},
    )
    merged = merge([first, second], allowed_seats=("capability", "planning"))
    assert [entry["case_id"] for entry in merged["cases"]] == ["M01", "Q01"]
    assert merged["seat_candidates"] == ["planning"]


def test_merge_rejects_duplicates_and_foreign_schemas():
    case = CASES["M01"]
    projection = project(case, make_report(), make_capture(case), allowed_seats=("capability",))
    with pytest.raises(ValueError, match="evidence_duplicate_case"):
        merge([projection, projection])
    with pytest.raises(ValueError, match="evidence_schema_mismatch"):
        merge([{"schema": "other", "cases": []}])
