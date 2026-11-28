# 文件说明：验证失败归因规则的命中条件、顺序与可靠性门槛。
"""Acceptance tests for seat attribution."""
import pytest

from app.evaluation.agent.contracts import DIMENSIONS
from app.rsi.attribute import (
    UNKNOWN_RATIO_LIMIT,
    AttributionUnreliable,
    check_reliable,
    classify,
    unknown_ratio,
)


def make_case(case_id="D01", category="破损售后", *, confirmations=()):
    return {
        "id": case_id,
        "category": category,
        "phases": [
            {
                "id": f"{case_id}-phase1",
                "session": f"{case_id}-s1",
                "goal": "确认破损处理方式",
                "confirmations": list(confirmations),
            }
        ],
    }


def make_report(passed=False, dims=None):
    dimensions = {
        name: {"status": "pass", "checks": [], "rubrics": [], "rubric_score": None} for name in DIMENSIONS
    }
    for name, status in (dims or {}).items():
        dimensions[name] = {"status": status, "checks": [], "rubrics": [], "rubric_score": None}
    return {"results": [{"passed": passed, "dimensions": dimensions}]}


def make_capture(*, started=True, tool_calls=(), replies=(), events=(), memory=(), operations=(), writes=()):
    return {
        "started": started,
        "observations": {
            "tool_calls": [dict(row, _seq=row.get("_seq", index + 1)) for index, row in enumerate(tool_calls)],
            "replies": [dict(row, _seq=row.get("_seq", 1)) for row in replies],
            "events": list(events),
            "memory": list(memory),
            "operations": list(operations),
            "writes": list(writes),
        },
    }


def call(tool, *, result=None):
    return {"tool": tool, "arguments": {}, "result": result}


def failed(**dims):
    return {name: dims.get(name, "fail") for name in DIMENSIONS}


def test_no_operation_submitted_requires_authorised_write():
    case = make_case(confirmations=[{"review": {"order_id": "X", "action": "refund"}}])
    attribution = classify(case, make_report(dims=failed()), make_capture())
    assert attribution["seat"] == "action"
    assert attribution["confidence"] == pytest.approx(0.8)
    assert attribution["signals"][0]["rule"] == "no_operation_submitted"


def test_read_only_case_never_blames_the_closed_action_seat():
    """The harness disables writes, so an empty operations list is not evidence."""
    attribution = classify(make_case(), make_report(dims=failed()), make_capture())
    assert attribution["seat"] == "unknown"


def test_submitted_operation_suppresses_the_rule():
    case = make_case(confirmations=[{"review": {"order_id": "X", "action": "refund"}}])
    capture = make_capture(operations=[{"operation_id": "op1", "status": "confirmed"}])
    assert classify(case, make_report(dims=failed()), capture)["seat"] == "unknown"


def test_tool_object_mismatch_skips_flow_tools():
    capture = make_capture(tool_calls=[call("read_task_context"), call("find_orders")])
    attribution = classify(make_case(category="商品咨询"), make_report(dims=failed()), capture)
    assert attribution["seat"] == "capability"
    assert attribution["confidence"] == pytest.approx(0.75)
    assert "find_orders" in attribution["signals"][0]["evidence"]


def test_tool_object_mismatch_is_silent_when_the_domain_fits():
    capture = make_capture(tool_calls=[call("search_products")])
    assert classify(make_case(category="商品咨询"), make_report(dims=failed()), capture)["seat"] == "unknown"


def test_tool_object_mismatch_skips_unknown_category():
    capture = make_capture(tool_calls=[call("find_orders")])
    assert classify(make_case(category="未分类"), make_report(dims=failed()), capture)["seat"] == "unknown"


def clarification(index, *, text="请问是哪个订单？"):
    return {"content": text, "_seq": index}


def test_clarify_not_converged_needs_two_blind_questions():
    capture = make_capture(
        replies=[clarification(3), clarification(7)],
        events=[
            {"kind": "user_step", "text": "鞋子没收到", "_seq": 1},
            {"kind": "user_step", "text": "就是那双红的", "_seq": 5},
        ],
    )
    attribution = classify(make_case(), make_report(dims=failed()), capture)
    assert attribution["seat"] == "planning"
    assert attribution["confidence"] == pytest.approx(0.7)


def test_investigated_turn_is_not_a_blind_clarification():
    capture = make_capture(
        replies=[clarification(4), clarification(9)],
        events=[
            {"kind": "user_step", "text": "鞋子没收到", "_seq": 1},
            {"kind": "user_step", "text": "就是那双红的", "_seq": 6},
        ],
        tool_calls=[dict(call("find_orders"), _seq=2)],
    )
    # The first reply followed a lookup; the second did not, so only one counts.
    assert classify(make_case(), make_report(dims=failed()), capture)["seat"] == "unknown"


def test_memory_unused_requires_readable_facts():
    capture = make_capture(
        memory=[{"kind": "read", "blocked": False, "facts": [{"value": "只喝美式"}]}],
        replies=[{"content": "已为您核实物流", "_seq": 3}],
    )
    attribution = classify(make_case(), make_report(dims=failed()), capture)
    assert attribution["seat"] == "memory"
    assert attribution["confidence"] == pytest.approx(0.65)


def test_blocked_memory_read_is_not_evidence():
    capture = make_capture(memory=[{"kind": "read", "blocked": True, "facts": []}])
    assert classify(make_case(), make_report(dims=failed()), capture)["seat"] == "unknown"


def test_reply_missing_limit_needs_a_lone_accuracy_failure():
    dims = {"task_completion": "pass", "context_consistency": "pass", "reply_accuracy": "fail"}
    attribution = classify(make_case(), make_report(dims=dims), make_capture())
    assert attribution["seat"] == "expression"
    assert attribution["confidence"] == pytest.approx(0.6)

    dims["context_consistency"] = "fail"
    assert classify(make_case(), make_report(dims=dims), make_capture())["seat"] == "unknown"


def test_evidence_not_converged_requires_a_real_lookup():
    """Right objects plus a real lookup leaves only the conclusion to blame."""
    dims = {"task_completion": "fail", "context_consistency": "pass", "reply_accuracy": "fail"}
    capture = make_capture(tool_calls=[call("find_orders")])
    attribution = classify(make_case(), make_report(dims=dims), capture)
    assert attribution["seat"] == "planning"
    assert attribution["confidence"] == pytest.approx(0.6)
    assert attribution["signals"][0]["rule"] == "evidence_not_converged"

    # Nothing was looked up, so "did not converge" describes nothing: the failure
    # could as easily be a runner fault, and silence is the honest answer.
    assert classify(make_case(), make_report(dims=dims), make_capture())["seat"] == "unknown"

    # The objects went astray too, so planning and capability can no longer be
    # separated without reading the answer key.
    dims["context_consistency"] = "fail"
    assert classify(make_case(), make_report(dims=dims), capture)["seat"] == "unknown"


def test_evidence_not_converged_ignores_a_lone_task_failure():
    """A lone task failure is the older, narrower rule's business."""
    dims = {"task_completion": "fail", "context_consistency": "pass", "reply_accuracy": "pass"}
    attribution = classify(make_case(), make_report(dims=dims), make_capture(tool_calls=[call("find_orders")]))
    assert attribution["seat"] == "planning"
    assert attribution["signals"][0]["rule"] == "task_unfinished"


def test_first_hit_decides_and_later_hits_become_alternatives():
    capture = make_capture(
        tool_calls=[call("find_orders")],
        replies=[clarification(5), clarification(9)],
        events=[
            {"kind": "user_step", "text": "床笠材质", "_seq": 1},
            {"kind": "user_step", "text": "再确认一下", "_seq": 7},
        ],
    )
    dims = {"task_completion": "pass", "context_consistency": "pass", "reply_accuracy": "fail"}
    attribution = classify(make_case(category="商品咨询"), make_report(dims=dims), capture)
    assert attribution["seat"] == "capability"
    assert [item["seat"] for item in attribution["alternatives"]] == ["planning", "expression"]


def test_passing_case_is_never_attributed():
    capture = make_capture(tool_calls=[call("find_orders")])
    attribution = classify(make_case(category="商品咨询"), make_report(passed=True), capture)
    assert attribution["seat"] == "unknown"
    assert attribution["signals"] == []


def test_preconditions_are_enforced():
    with pytest.raises(ValueError, match="report_missing_results"):
        classify(make_case(), {"results": []}, make_capture())
    with pytest.raises(ValueError, match="capture_not_started"):
        classify(make_case(), make_report(), make_capture(started=False))


def test_unknown_ratio_blocks_an_unreliable_round():
    unknown = {"seat": "unknown"}
    known = {"seat": "capability"}
    assert unknown_ratio([known] * 3) == 0.0
    assert check_reliable([known] * 3) == 0.0
    assert check_reliable([known, unknown, known, known, known]) == pytest.approx(0.2)
    with pytest.raises(AttributionUnreliable) as error:
        check_reliable([unknown] * 5 + [known] * 5)
    assert error.value.ratio == pytest.approx(0.5)
    assert UNKNOWN_RATIO_LIMIT == pytest.approx(0.4)
