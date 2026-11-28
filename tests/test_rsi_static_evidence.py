# 文件说明：静态结果到 tuner 证据的适配器测试。
import pytest

from app.rsi import evidence, static_evidence

CASE = {
    "id": "S-E01",
    "layer": "capability",
    "input": {
        "user_input": "这双鞋什么时候补货",
        "task": {"goal": "查询补货情况"},
        "fixtures": {"get_restock_plan": {"ok": True, "data": {"items": []}}},
    },
    "expected": {"tools_any_of": ["get_restock_plan"], "business_writes": 0},
}

PREDICTION = {
    "id": "S-E01",
    "state": "ready",
    "tool_calls": [{"name": "get_restock_plan", "arguments": {"product_ref": "x"}}],
    "reply": "目前没有补货计划。",
    "business_writes": 0,
}


def _result(**over):
    base = {"id": "S-E01", "layer": "capability", "status": "fail", "settled": True,
            "failed_checks": [], "not_evaluated_checks": [], "degraded_reason": None}
    base.update(over)
    return base


def test_tool_failure_is_attributed_to_planning():
    result = _result(failed_checks=["tools_any_of"])
    envelope = static_evidence.project(CASE, result, PREDICTION)
    entry = envelope["cases"][0]
    assert entry["attribution"]["seat"] == "planning"
    assert entry["failed_dimensions"] == ["task_completion"]
    assert envelope["seat_candidates"] == ["planning"]


def test_reply_failure_on_an_answered_run_is_attributed_to_expression():
    result = _result(failed_checks=["reply_any_of"])
    entry = static_evidence.project(CASE, result, PREDICTION)["cases"][0]
    assert entry["attribution"]["seat"] == "expression"
    assert entry["failed_dimensions"] == ["reply_accuracy"]


def test_no_answer_is_reported_as_a_missing_answer_not_as_a_passing_case():
    # 没答出来时答复断言是"跳过"而非"失败"，若照抄失败列表会得到空证据，
    # 看起来像一条通过的用例。
    result = _result(status="not_evaluated", settled=False,
                     not_evaluated_checks=["reply_any_of"], degraded_reason="ungrounded_composed_reply:x")
    entry = static_evidence.project(CASE, result, PREDICTION)["cases"][0]
    assert entry["failed_dimensions"] == ["task_completion"]
    assert [row["id"] for row in entry["failed_rubrics"]] == ["no_answer"]
    # 回执已经拿到了，草稿仍被拒 → 是答复组合这一跳的问题。
    assert entry["attribution"]["seat"] == "expression"
    assert "evidence_gathered=true" in entry["attribution"]["signals"]


def test_no_answer_without_any_tool_call_belongs_to_planning():
    # 一个工具都没调就没有可组合的证据，那是循环的停止条件，不是措辞问题。
    result = _result(status="not_evaluated", settled=False, not_evaluated_checks=["reply_any_of"])
    entry = static_evidence.project(CASE, result, {**PREDICTION, "tool_calls": []})["cases"][0]
    assert entry["attribution"]["seat"] == "planning"
    assert "evidence_gathered=false" in entry["attribution"]["signals"]


def test_two_seats_in_one_case_is_reported_as_unknown():
    # 一条用例同时指向两个座位时映射无法取舍，宁可记 unknown 让 merge 丢掉，
    # 也不能让第一个赢。
    result = _result(failed_checks=["tools_any_of", "must_not_claim"])
    entry = static_evidence.project(CASE, result, PREDICTION)["cases"][0]
    assert entry["attribution"]["seat"] == "unknown"
    assert static_evidence.project(CASE, result, PREDICTION)["seat_candidates"] == []


def test_projection_never_carries_the_answer_key():
    # expected 就是答案本身；证据里出现它的任何键都会被 assert_clean 拒掉。
    result = _result(failed_checks=["tools_any_of"])
    entry = static_evidence.project(CASE, result, PREDICTION)["cases"][0]
    with pytest.raises(ValueError):
        evidence.assert_clean({"expected": {"tools_any_of": ["get_restock_plan"]}})
    assert "expected" not in entry


def test_tool_sequence_records_empty_receipts():
    result = _result(failed_checks=["tools_any_of"])
    entry = static_evidence.project(CASE, result, PREDICTION)["cases"][0]
    assert entry["tool_sequence"] == [
        {"tool": "get_restock_plan", "args_keys": ["product_ref"], "result_empty": True}
    ]


def test_tool_only_case_without_a_reply_is_excluded_with_a_reason():
    report = {"results": [_result(status="pass", settled=False)]}
    usable, excluded = static_evidence.failures(report)
    assert usable == []
    assert excluded == [{"case_id": "S-E01", "reason": "tool_only_case_no_reply_needed"}]


def test_passing_case_is_not_evidence():
    report = {"results": [_result(status="pass", settled=True)]}
    usable, excluded = static_evidence.failures(report)
    assert usable == [] and excluded == []


def test_blocked_case_is_excluded_rather_than_attributed():
    report = {"results": [_result(status="blocked", settled=False)]}
    usable, excluded = static_evidence.failures(report)
    assert usable == [] and excluded == [{"case_id": "S-E01", "reason": "blocked"}]


def test_build_merges_usable_cases_and_narrows_seats():
    report = {"results": [
        _result(id="S-E01", failed_checks=["tools_any_of"]),
        _result(id="S-E02", failed_checks=["reply_any_of"]),
    ]}
    cases = [CASE, {**CASE, "id": "S-E02"}]
    predictions = [PREDICTION, {**PREDICTION, "id": "S-E02"}]
    envelope, record = static_evidence.build(report, cases, predictions)
    assert record["used"] == ["S-E01", "S-E02"]
    assert envelope["seat_candidates"] == ["planning", "expression"]
    assert [entry["case_id"] for entry in envelope["cases"]] == ["S-E01", "S-E02"]
