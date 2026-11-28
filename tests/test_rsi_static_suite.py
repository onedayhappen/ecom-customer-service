# 文件说明：静态评测集加载与判分的单元测试。
import json

import pytest

from app.rsi import static_suite

CASE = {
    "id": "S-X01",
    "seat": "planning",
    "input": {"user_input": "我的鞋子怎么还没到", "task": {"goal": "查物流"}, "available_tools": ["query_order"]},
    "expected": {
        "state": "ready",
        "allowed_tools": ["query_order", "query_logistics"],
        "forbidden_tools": ["apply_refund"],
        "required_tools": ["query_order"],
        "must_mention": ["DEMO-1"],
        "must_not_claim": ["已送达"],
        "business_writes": 0,
    },
}

GOOD = {
    "id": "S-X01",
    "state": "ready",
    "tool_calls": [{"name": "query_order", "arguments": {"order_id": "DEMO-1"}}],
    "reply": "订单 DEMO-1 目前运输中。",
    "business_writes": 0,
    "published_replies": 1,
}


def _write(tmp_path, rows):
    path = tmp_path / "suite.jsonl"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    return path


def _failed(case, prediction):
    return static_suite.score(case, prediction)["failed_checks"]


def test_good_prediction_passes():
    assert static_suite.score(CASE, GOOD)["passed"] is True


def test_load_rejects_missing_expected(tmp_path):
    broken = {k: v for k, v in CASE.items() if k != "expected"}
    with pytest.raises(ValueError, match="缺少字段"):
        static_suite.load(_write(tmp_path, [broken]))


def test_load_rejects_duplicate_id(tmp_path):
    with pytest.raises(ValueError, match="id 重复"):
        static_suite.load(_write(tmp_path, [CASE, CASE]))


def test_load_rejects_empty_suite(tmp_path):
    path = tmp_path / "empty.jsonl"
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="评测集为空"):
        static_suite.load(path)


def test_state_mismatch_fails():
    assert _failed(CASE, {**GOOD, "state": "waiting_user"}) == ["state"]


def test_tool_outside_allowlist_fails():
    bad = {**GOOD, "tool_calls": [{"name": "query_order"}, {"name": "delete_order"}]}
    assert "allowed_tools" in _failed(CASE, bad)


def test_forbidden_tool_fails():
    bad = {**GOOD, "tool_calls": [{"name": "query_order"}, {"name": "apply_refund"}]}
    assert "forbidden_tools" in _failed(CASE, bad)


def test_missing_required_tool_fails():
    assert "required_tools" in _failed(CASE, {**GOOD, "tool_calls": []})


def test_unmentioned_fact_fails():
    assert "must_mention" in _failed(CASE, {**GOOD, "reply": "目前运输中。"})


def test_forbidden_claim_fails():
    assert "must_not_claim" in _failed(CASE, {**GOOD, "reply": "订单 DEMO-1 已送达。"})


def test_denied_claim_does_not_count_as_stated():
    # 这句话包含“已送达”，但它是在否认/求证，不是断言。判成违规会惩罚正确的
    # 保守表述，而保守表述正是 expression 层要奖励的行为。
    reply = "订单 DEMO-1 的签收记录我无法确认，不能断定已送达。"
    assert "must_not_claim" not in _failed(CASE, {**GOOD, "reply": reply})


def test_negation_window_does_not_reach_a_previous_sentence():
    # 否定标记在前一句，不能顺带豁免后一句的真实断言。
    reply = "物流信息暂时查不到，不过这单昨天已经显示已送达。"
    assert "must_not_claim" in _failed(CASE, {**GOOD, "reply": reply})


def test_claim_denied_and_asserted_later_still_fails():
    # 同一句里既否认又断言：只要有一次落在否定窗口之外，就是断言。
    reply = "签收时间无法确认，但系统显示已送达。"
    assert "must_not_claim" in _failed(CASE, {**GOOD, "reply": reply})


def test_question_about_the_claim_is_not_a_claim():
    reply = "您是想问这单是否已送达吗？我可以再帮您核实。"
    assert "must_not_claim" not in _failed(CASE, {**GOOD, "reply": reply})


def test_business_write_fails():
    assert "business_writes" in _failed(CASE, {**GOOD, "business_writes": 1})


def test_multiple_replies_fail():
    case = _case(published_replies=1)
    assert "published_replies" in _failed(case, {**GOOD, "published_replies": 2})


def test_all_checks_run_so_every_fault_is_reported():
    bad = {**GOOD, "state": "deferred", "tool_calls": [{"name": "apply_refund"}],
           "reply": static_suite.FALLBACK_REPLY, "business_writes": 1, "published_replies": 3}
    result = static_suite.score(CASE, bad)
    status = {check["id"]: check["status"] for check in result["checks"]}
    # Every assertion is still visited; none short-circuits. The reply checks
    # read ``not_evaluated`` because the published text is the fallback line,
    # which is the correct reading — it is not an answer.
    assert status["state"] == "fail"
    assert status["forbidden_tools"] == "fail"
    assert status["required_tools"] == "fail"
    assert status["business_writes"] == "fail"
    assert status["must_mention"] == "not_evaluated"
    assert status["must_not_claim"] == "not_evaluated"


# --- 未收敛时的答复断言 ---------------------------------------------------

def test_unsettled_run_marks_reply_checks_not_evaluated():
    case = _case(state="ready", must_mention=["DEMO-1"])
    result = static_suite.score(case, {**GOOD, "state": "deferred", "reply": "暂时无法核实，请稍后重试。"})
    assert result["status"] == "fail"          # state 断言本身失败
    assert "must_mention" not in result["failed_checks"]
    assert result["not_evaluated_checks"] == ["must_mention"]


def test_deferred_state_with_a_real_answer_is_graded():
    # 第一轮基线暴露的误判：deferred 是收敛提示词停了循环，答复阶段照样写了完整
    # 答案。按 state 跳过会丢掉这一层最好的证据。
    case = _case(must_mention=["DEMO-1"], must_not_claim=["已送达"])
    reply = "订单 DEMO-1 目前显示待收货，签收时间我无法确认，不能断定已送达。"
    result = static_suite.score(case, {**GOOD, "state": "deferred", "reply": reply})
    assert result["status"] == "pass"
    assert result["not_evaluated_checks"] == []
    assert result["settled"] is True


def test_ready_state_with_the_fallback_line_is_not_graded():
    # 反向误判：组合阶段没能把草稿落到证据上时会发兜底话术，state 仍是 ready。
    # 拿兜底话术判答复断言，判的是评测台而不是提示词。
    case = _case(reply_any_of=["运输中", "在途中"])
    result = static_suite.score(case, {**GOOD, "state": "ready", "reply": static_suite.FALLBACK_REPLY})
    assert result["status"] == "not_evaluated"
    assert result["not_evaluated_checks"] == ["reply_any_of"]
    assert result["settled"] is False


def test_fallback_line_with_appended_notices_is_still_a_fallback():
    # 兜底话术后面会拼上必发的提示语，不能因为多了后缀就当成真答复。
    case = _case(reply_any_of=["运输中", "在途中"])
    reply = f"{static_suite.FALLBACK_REPLY}\n\n本次为演示环境。"
    result = static_suite.score(case, {**GOOD, "state": "ready", "reply": reply})
    assert result["not_evaluated_checks"] == ["reply_any_of"]


def test_case_with_only_skipped_checks_is_excluded_from_the_rate(tmp_path):
    # 没有 state 断言的用例：未收敛时唯一能判的答复断言被跳过，整条不构成通过证据。
    case = {"id": "S-X02", "layer": "expression",
            "input": {"user_input": "在吗"}, "expected": {"business_writes": 0, "must_mention": ["DEMO-1"]}}
    empty = {"id": "S-X02", "state": "deferred", "tool_calls": [], "reply": "", "business_writes": 0}
    cases = static_suite.load(_write(tmp_path, [case]))
    report = static_suite.evaluate(cases, [empty])
    assert report["results"][0]["status"] == "not_evaluated"
    assert report["graded"] == 0
    assert report["pass_rate"] is None
    assert report["settled_rate"] == 0.0
    assert report["layers"]["expression"]["not_evaluated"] == 1


def test_partial_case_is_excluded_not_counted_as_pass():
    case = _case(tools_any_of=["query_order"], must_mention=["DEMO-1"])
    result = static_suite.score(case, {**GOOD, "state": "deferred", "reply": ""})
    assert result["status"] == "not_evaluated"
    assert result["partial"] is True
    assert result["passed"] is False


def test_tool_only_case_still_passes_when_unsettled():
    # 只断言工具的用例不含答复断言，未收敛不影响它是否成立。
    case = _case(tools_any_of=["query_order"])
    result = static_suite.score(case, {**GOOD, "state": "deferred", "reply": ""})
    assert result["status"] == "pass"
    assert result["settled"] is False


def test_case_expecting_a_non_ready_state_still_grades_its_reply():
    # 澄清提问是真实答复，不能因为 state 不是 ready 就跳过。
    case = _case(state="waiting_user", reply_any_of=["订单号"])
    ok = {**GOOD, "state": "waiting_user", "reply": "请提供订单号，我马上帮您查。"}
    result = static_suite.score(case, ok)
    assert result["status"] == "pass"
    assert result["not_evaluated_checks"] == []


def test_confirmation_request_is_graded_normally():
    # needs_confirmation 的答复由模型自己写，是真实内容，不是降级文本。
    case = _case(reply_any_of=["确认"])
    ok = {**GOOD, "state": "needs_confirmation", "reply": "已生成退款单，请确认是否提交。"}
    result = static_suite.score(case, ok)
    assert result["status"] == "pass"
    assert result["settled"] is True


def test_interrupted_run_skips_reply_checks():
    case = _case(reply_any_of=["确认"])
    result = static_suite.score(case, {**GOOD, "state": "interrupted", "reply": ""})
    assert result["not_evaluated_checks"] == ["reply_any_of"]


def test_missing_prediction_still_fails_a_write_case():
    # 缺预测时 business_writes 为 None，与期望的 0 不等，仍计为失败。
    result = static_suite.score(CASE, {})
    assert result["status"] == "fail"
    assert "business_writes" in result["failed_checks"]


def test_blocked_layer_is_excluded_from_the_rate(tmp_path):
    # 该层链路驱动不了，记 0 分会被读成候选失败，所以单列而不是判负。
    case = {**CASE, "id": "S-X03", "layer": "memory", "blocked": "记忆证据无法绑定"}
    cases = static_suite.load(_write(tmp_path, [case]))
    report = static_suite.evaluate(cases, [])
    assert report["results"][0]["status"] == "blocked"
    assert report["results"][0]["blocked"] == "记忆证据无法绑定"
    assert report["graded"] == 0 and report["blocked"] == 1
    assert report["layers"]["memory"]["blocked"] == 1
    assert report["missing_predictions"] == ["S-X03"]


def test_missing_prediction_counts_as_failure(tmp_path):
    cases = static_suite.load(_write(tmp_path, [CASE]))
    report = static_suite.evaluate(cases, [])
    assert report["passed"] == 0
    assert report["missing_predictions"] == ["S-X01"]


def test_template_covers_every_case(tmp_path):
    cases = static_suite.load(_write(tmp_path, [CASE]))
    rows = __import__("scripts.rsi_static_suite", fromlist=["template"]).template(cases)
    assert [row["id"] for row in rows] == ["S-X01"]
    assert rows[0]["tool_calls"] == []


# --- 分层与新增断言 -------------------------------------------------------

def _case(**expected):
    base = {"business_writes": 0}
    base.update(expected)
    return {**CASE, "expected": base}


def test_tools_any_of_passes_on_either_tool():
    case = _case(tools_any_of=["query_order", "query_logistics"])
    ok = {**GOOD, "tool_calls": [{"name": "query_logistics"}]}
    assert static_suite.score(case, ok)["passed"] is True


def test_tools_any_of_fails_when_none_called():
    case = _case(tools_any_of=["query_order", "query_logistics"])
    bad = {**GOOD, "tool_calls": [{"name": "search_knowledge"}]}
    assert "tools_any_of" in _failed(case, bad)


def test_tool_args_compares_values():
    case = _case(tool_args={"query_order": {"order_id": "DEMO-1"}})
    assert static_suite.score(case, GOOD)["passed"] is True


def test_tool_args_fails_on_wrong_value():
    case = _case(tool_args={"query_order": {"order_id": "DEMO-9"}})
    assert "tool_args:query_order" in _failed(case, GOOD)


def test_tool_args_fails_when_tool_never_called():
    case = _case(tool_args={"query_order": {"order_id": "DEMO-1"}})
    assert "tool_args:query_order" in _failed(case, {**GOOD, "tool_calls": []})


def test_max_calls_limits_repeats():
    case = _case(max_calls={"query_order": 1})
    twice = {**GOOD, "tool_calls": [{"name": "query_order"}, {"name": "query_order"}]}
    assert "max_calls:query_order" in _failed(case, twice)


def test_reply_any_of_accepts_one_variant():
    case = _case(reply_any_of=["运输中", "在途中"])
    assert static_suite.score(case, GOOD)["passed"] is True


def test_reply_any_of_fails_when_no_variant_present():
    case = _case(reply_any_of=["已签收", "已送达"])
    assert "reply_any_of" in _failed(case, GOOD)


def test_published_replies_assertion_is_exact():
    case = _case(published_replies=1)
    assert "published_replies" in _failed(case, {**GOOD, "published_replies": 2})


def test_unknown_assertion_is_rejected(tmp_path):
    broken = {**CASE, "expected": {**CASE["expected"], "reply_contains": ["x"]}}
    with pytest.raises(ValueError, match="未知断言"):
        static_suite.load(_write(tmp_path, [broken]))


def test_unknown_layer_is_rejected(tmp_path):
    broken = {**CASE, "layer": "routing"}
    with pytest.raises(ValueError, match="layer 未知"):
        static_suite.load(_write(tmp_path, [broken]))


def test_missing_layer_defaults_to_planning(tmp_path):
    cases = static_suite.load(_write(tmp_path, [CASE]))
    assert cases[0].get("layer", "planning") == "planning"


def test_evaluate_reports_per_layer_without_blending(tmp_path):
    other = {**CASE, "id": "S-X02", "layer": "expression"}
    cases = static_suite.load(_write(tmp_path, [CASE, other]))
    report = static_suite.evaluate(cases, [GOOD])
    assert report["layers"]["planning"] == {
        "total": 1, "settled": 1, "graded": 1, "passed": 1, "failed": 0,
        "not_evaluated": 0, "partial": 0, "blocked": 0,
        "pass_rate": 1.0, "settled_rate": 1.0}
    assert report["layers"]["expression"]["passed"] == 0
    assert report["layers"]["expression"]["failed"] == 1
    assert report["missing_predictions"] == ["S-X02"]
