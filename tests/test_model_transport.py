# 文件说明：验证模型通道的落盘协议、回放严格性、断点续跑与通道选择。
"""Acceptance tests for the file-mediated Tuner transport."""
import json

import pytest

from app.model_transport import (
    AwaitingResponse,
    ManualClient,
    RequestMismatch,
    answer,
)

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

PACKAGE = {"tools.find_orders": "按关键字查找当前用户自己的订单。\n不得自动选择订单或取得办理授权。"}

PATCHES = {
    "patches": [
        {
            "seat": "capability",
            "target": "tools.find_orders",
            "op": "append",
            "anchor": "不得自动选择订单或取得办理授权。",
            "text": "用户只描述商品特征时，先按商品检索确认对象，再回到订单。",
            "hypothesis": "先定商品再定订单，可减少查到无关订单",
            "expected_dimension": "task_completion",
            "risk": "商品检索会多一次工具调用",
        }
    ]
}


def test_create_records_the_request_then_waits(tmp_path):
    client = ManualClient(tmp_path, "tuner")
    with pytest.raises(AwaitingResponse) as error:
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    directory = tmp_path / "tuner-001"
    assert error.value.response_path == directory / "response.json"
    recorded = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    assert recorded["model"] == "m"
    assert not (directory / "response.json").exists()


def test_answer_is_replayed_on_the_next_call(tmp_path):
    client = ManualClient(tmp_path, "tuner")
    with pytest.raises(AwaitingResponse) as error:
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    answer(error.value.directory, "答案")
    replayed = ManualClient(tmp_path, "tuner")
    response = replayed.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    assert response.choices[0].message.content == "答案"
    assert response.choices[0].message.tool_calls is None


def test_tool_calls_are_replayable_so_the_agent_loop_can_use_this_transport(tmp_path):
    # ReAct 读的是 response.choices[0].message.tool_calls[0].function.name，
    # 回 dict 会直接 AttributeError —— 这也是 manual 通道以前只能驱动 tuner 的原因。
    client = ManualClient(tmp_path, "model")
    with pytest.raises(AwaitingResponse) as error:
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "查物流"}])
    answer(error.value.directory, None,
           tool_calls=[{"name": "find_orders", "arguments": '{"order_id": "DEMO-1"}'}])
    replayed = ManualClient(tmp_path, "model")
    response = replayed.chat.completions.create(model="m", messages=[{"role": "user", "content": "查物流"}])
    call = response.choices[0].message.tool_calls[0]
    assert response.choices[0].finish_reason == "tool_calls"
    assert call.function.name == "find_orders"
    assert call.function.arguments == '{"order_id": "DEMO-1"}'


def test_numbering_advances_per_call(tmp_path):
    client = ManualClient(tmp_path, "tuner")
    for _ in range(2):
        with pytest.raises(AwaitingResponse):
            client.chat.completions.create(model="m", messages=[])
    assert (tmp_path / "tuner-001").is_dir()
    assert (tmp_path / "tuner-002").is_dir()


def test_a_changed_request_is_not_silently_answered(tmp_path):
    """Replaying an answer to a different question would corrupt the round.

    The run is expected to be deterministic, so a differing request means the
    evidence moved. Answering the old question anyway would feed the Tuner a
    response to something it did not ask.
    """
    client = ManualClient(tmp_path, "tuner")
    with pytest.raises(AwaitingResponse):
        client.chat.completions.create(model="m", messages=[{"role": "user", "content": "first"}])
    answer(tmp_path / "tuner-001", "旧答案")
    with pytest.raises(RequestMismatch):
        ManualClient(tmp_path, "tuner").chat.completions.create(
            model="m", messages=[{"role": "user", "content": "second"}]
        )


def test_answer_requires_a_recorded_request(tmp_path):
    with pytest.raises(FileNotFoundError):
        answer(tmp_path / "missing", "x")


def test_propose_runs_end_to_end_over_the_file_channel(tmp_path):
    """The seam must satisfy the real Tuner, not just a stand-in.

    ``propose`` retries schema failures, so the first call has to be answered with
    valid JSON for the patch to come back at all.
    """
    from app.rsi.tuner import propose

    client = ManualClient(tmp_path, "tuner")
    with pytest.raises(AwaitingResponse) as error:
        propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    request = json.loads((error.value.directory / "request.json").read_text(encoding="utf-8"))
    # The prompt the operator answers must be the one the Tuner actually built.
    assert request["messages"][0]["role"] == "system"
    assert "tools.find_orders" in request["messages"][1]["content"]

    answer(error.value.directory, json.dumps(PATCHES, ensure_ascii=False))
    patches = propose(
        EVIDENCE, PACKAGE, client=ManualClient(tmp_path, "tuner"), model="m", allowed_seats=("capability",)
    )
    assert [patch["target"] for patch in patches] == ["tools.find_orders"]
    assert patches[0]["op"] == "append"


def test_propose_treats_an_unanswered_retry_as_a_stop(tmp_path):
    """A schema failure consumes a numbered call, so the stop lands on call two."""
    from app.rsi.tuner import propose

    client = ManualClient(tmp_path, "tuner")
    with pytest.raises(AwaitingResponse) as first:
        propose(EVIDENCE, PACKAGE, client=client, model="m", allowed_seats=("capability",))
    answer(first.value.directory, "not json")
    with pytest.raises(AwaitingResponse) as second:
        propose(EVIDENCE, PACKAGE, client=ManualClient(tmp_path, "tuner"), model="m", allowed_seats=("capability",))
    assert second.value.directory.name == "tuner-002"
