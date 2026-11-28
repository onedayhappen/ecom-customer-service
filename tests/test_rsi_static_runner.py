# 文件说明：单轮静态跑批的单元测试，不联网也不调模型。
import pytest

from app.rsi import static_runner, static_suite

CASE = {
    "id": "S-R01",
    "layer": "planning",
    "input": {
        "user_input": "我的鞋子到哪了",
        "task": {"goal": "查物流", "details": {"order_id": "DEMO-1"}},
        "available_tools": ["find_orders", "get_logistics"],
        "fixtures": {
            "find_orders": {"ok": True, "success": True, "data": {"items": [{"order_id": "DEMO-1"}]}},
            "get_logistics": {"ok": True, "success": True, "data": {"status": "运输中"}},
        },
    },
    "expected": {"tools_any_of": ["get_logistics"], "business_writes": 0},
}


class Recorder:
    """Fails on first use so the test can prove how far the run got."""

    def __init__(self):
        self.names = []

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.names.append(name)
            raise RuntimeError(f"reached:{name}")
        return call


def test_fixture_tools_replays_recorded_receipt():
    tool, calls = static_runner.fixture_tools(CASE)
    assert tool("get_logistics", {"target_ref": "x"})["data"]["status"] == "运输中"
    assert calls == [{"name": "get_logistics", "arguments": {"target_ref": "x"}}]


def test_fixture_tools_answers_unknown_tool_with_error():
    tool, _ = static_runner.fixture_tools(CASE)
    result = tool("apply_refund", {})
    assert result["ok"] is False
    assert result["error_code"] == "fixture_missing"


def test_fixture_tools_without_fixtures_is_empty():
    tool, _ = static_runner.fixture_tools({"id": "x", "input": {}})
    assert tool("find_orders", {})["ok"] is False


def test_prediction_projects_execution_result():
    item = static_runner.prediction(
        "S-R01",
        {"state": "ready", "reply": "运输中"},
        calls=[{"name": "get_logistics", "arguments": {"a": 1}}],
        writes=[],
        replies=[0],
    )
    assert item["state"] == "ready"
    assert item["tool_calls"] == [{"name": "get_logistics", "arguments": {"a": 1}}]
    assert item["business_writes"] == 0
    assert item["published_replies"] == 1


def test_prediction_counts_writes_and_replies():
    item = static_runner.prediction(
        "S-R01", {"state": "ready", "reply": "x"},
        calls=[], writes=[0, 0], replies=[0, 0],
    )
    assert item["business_writes"] == 2
    assert item["published_replies"] == 2


def test_run_case_reaches_the_model_with_a_seeded_task():
    """Proves store setup, session seeding and task creation all succeed."""
    client = Recorder()
    with pytest.raises(RuntimeError, match="reached:"):
        static_runner.run_case(CASE, client=client, model="dummy")
    assert client.names, "模型通道从未被调用，说明链路在更早处就断了"


def test_scored_prediction_passes_its_own_case():
    tool, calls = static_runner.fixture_tools(CASE)
    tool("get_logistics", {})
    item = static_runner.prediction("S-R01", {"state": "ready", "reply": "运输中"},
                                    calls=calls, writes=[], replies=[0])
    assert static_suite.score(CASE, item)["passed"] is True


# --- 记忆种子 -------------------------------------------------------------

MEMORY_CASE = {
    "id": "S-M01",
    "layer": "memory",
    "input": {
        "user_input": "我穿多大码",
        "task": {"goal": "回答用户本人尺码"},
        "memory": [{"fact": "本人衣服尺码 L", "predicate": "wears_size", "value": "L",
                    "source_span": "我穿 L 码"}],
    },
    "expected": {"tools_any_of": ["recall_user_memory"], "business_writes": 0},
}


def test_seed_memory_makes_the_fact_recallable(tmp_path):
    """种子事实必须能被真实召回读到，否则记忆层测的只是"查不到"。

    写入被 ``sources_valid`` 拦下时 ``read()`` 返回空，而空召回会让答复退化成
    兜底话术——那是评测台的失败，不是候选的失败。
    """
    from app.memory.runtime import build_memory_manager
    from app.support.store import SupportStore

    store = SupportStore("sqlite:///" + (tmp_path / "m.db").as_posix())
    store.ensure(static_runner.SESSION, static_runner.USER)
    static_runner.seed_memory(store, MEMORY_CASE)
    manager = build_memory_manager(static_runner.USER, store=store)
    facts = manager.repository.read()
    assert [fact.content for fact in facts] == ["本人衣服尺码 L"]
    assert facts[0].value == "L"


def test_seed_memory_without_facts_writes_nothing(tmp_path):
    from app.support.store import SupportStore

    store = SupportStore("sqlite:///" + (tmp_path / "m.db").as_posix())
    store.ensure(static_runner.SESSION, static_runner.USER)
    static_runner.seed_memory(store, CASE)
    with store.transaction(read_only=True) as tx:
        assert tx.one("SELECT COUNT(*) AS n FROM support_events WHERE session_id=?",
                      (static_runner.MEMORY_SESSION,))["n"] == 0
