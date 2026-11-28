# 文件说明：验证补丁提案的输入隔离、结构校验、重试与空结果语义。
"""Acceptance tests for the Tuner."""
import json
from types import SimpleNamespace

import pytest

from app.rsi import tuner
from app.rsi.tuner import PATCH_SCHEMA, TunerSchemaError, parse, propose

EVIDENCE = {
    "schema": "ecom.rsi.evidence/v1",
    "seat_candidates": ["capability"],
    "cases": [
        {
            "case_id": "M01",
            "goal": "查清未收到的鞋目前物流记录",
            "user_utterances": ["红色耐克鞋一直没到"],
            "failed_dimensions": ["task_completion"],
            "failed_rubrics": [{"id": "task_completion", "fail_when": "查错对象"}],
            "tool_sequence": [{"tool": "search_products", "args_keys": ["keyword"], "result_empty": False}],
            "reply_excerpts": ["已为您查到"],
        }
    ],
}

PACKAGE = {
    "tools.find_orders": "按关键字查找当前用户自己的订单。\n不得自动选择订单或取得办理授权。",
    "reply_style.CUSTOMER_REPLY_STYLE": "用短句回复，先给结论。",
}

GOOD = {
    "seat": "capability",
    "target": "tools.find_orders",
    "op": "append",
    "anchor": "不得自动选择订单或取得办理授权。",
    "text": "用户只描述商品特征时，先按商品检索确认对象，再回到订单。",
    "hypothesis": "先定商品再定订单，可减少查到无关订单",
    "expected_dimension": "task_completion",
    "risk": "商品检索会多一次工具调用",
}


class FakeClient:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return {"choices": [{"message": {"content": self.replies.pop(0)}}]}


def body(call):
    return json.loads(call["messages"][1]["content"])


def test_proposal_is_returned_with_the_patch_schema():
    client = FakeClient(json.dumps({"patches": [GOOD]}))
    patches = propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    assert len(patches) == 1
    assert patches[0]["schema"] == PATCH_SCHEMA
    assert patches[0]["target"] == "tools.find_orders"


def test_request_is_deterministic_and_json_typed():
    client = FakeClient(json.dumps({"patches": []}))
    propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    call = client.calls[0]
    assert call["temperature"] == 0
    assert call["response_format"] == {"type": "json_object"}
    assert call["model"] == "m"


def test_only_assets_of_the_open_seats_are_exposed():
    client = FakeClient(json.dumps({"patches": []}))
    propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    payload = body(client.calls[0])
    assert set(payload["assets"]) == {"tools.find_orders"}
    assert payload["allowed_targets"] == ["tools.find_orders"]
    assert payload["allowed_ops"] == {"tools.find_orders": ["append"]}
    assert payload["seats"] == ["capability"]
    assert "reply_style.CUSTOMER_REPLY_STYLE" not in json.dumps(payload, ensure_ascii=False)


def test_system_prompt_carries_no_case_facts():
    client = FakeClient(json.dumps({"patches": []}))
    propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    system = client.calls[0]["messages"][0]["content"]
    for fact in ("M01", "耐克", "物流", "DEMO-"):
        assert fact not in system


def test_empty_evidence_short_circuits_without_a_model_call():
    client = FakeClient()
    empty = dict(EVIDENCE, cases=[])
    assert propose(empty, PACKAGE, client=client, model="m", allowed_seats=("capability",)) == []
    assert client.calls == []


def test_no_open_seat_short_circuits():
    client = FakeClient()
    assert propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=()) == []
    assert client.calls == []


def test_schema_failure_retries_twice_then_gives_up():
    client = FakeClient("not json", '{"patches": "nope"}', '{"items": []}')
    events = []
    patches = propose(
        EVIDENCE,
        PACKAGE,
        client=client,
        model="m",
        allowed_seats=("capability",),
        on_event=lambda name, data: events.append((name, data)),
    )
    assert patches == []
    assert len(client.calls) == tuner.MAX_ATTEMPTS == 3
    assert events == [("tuner_schema_failed", {"attempts": 3, "error": "patches_missing"})]


def test_retry_recovers_from_a_malformed_first_answer():
    client = FakeClient("oops", json.dumps({"patches": [GOOD]}))
    patches = propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    assert len(patches) == 1
    assert len(client.calls) == 2


def test_patch_list_is_capped():
    document = json.dumps({"patches": [GOOD] * 5})
    assert len(parse(document)) == tuner.MAX_PATCHES == 3


def test_missing_fields_are_rejected():
    with pytest.raises(TunerSchemaError, match="patch_missing:risk"):
        parse(json.dumps({"patches": [{k: v for k, v in GOOD.items() if k != "risk"}]}))
    with pytest.raises(TunerSchemaError, match="patch_missing:target"):
        parse(json.dumps({"patches": [dict(GOOD, target="")]}))


def test_non_json_and_wrong_root_are_rejected():
    with pytest.raises(TunerSchemaError, match="not_json"):
        parse("{")
    with pytest.raises(TunerSchemaError, match="patches_missing"):
        parse(json.dumps([GOOD]))
    with pytest.raises(TunerSchemaError, match="patch_not_object"):
        parse(json.dumps({"patches": ["x"]}))


def test_evidence_with_forbidden_fields_is_refused():
    dirty = json.loads(json.dumps(EVIDENCE))
    dirty["cases"][0]["ground_truth"] = "订单 pending_receipt"
    with pytest.raises(ValueError, match="forbidden_field"):
        propose(dirty, PACKAGE, client=FakeClient(), model="m", allowed_seats=("capability",))


def test_foreign_evidence_schema_is_refused():
    with pytest.raises(ValueError, match="evidence_schema_mismatch"):
        propose({"schema": "other", "cases": []}, PACKAGE, client=FakeClient(), model="m", allowed_seats=("capability",))
