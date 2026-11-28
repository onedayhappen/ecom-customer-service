# 文件说明：用固定输入单轮跑一次 Agent，产出静态评测所需的预测。
"""Run one case once, with no simulated user and no judge.

The dynamic harness drives a conversation: a simulator invents each user turn
and a judge grades the result. A static case already knows what the user said,
so the simulator has nothing to add. This module sends that one utterance, lets
the agent use its tools, and records what it decided.

Two consequences of dropping the simulator are worth stating, because they bound
what a static prediction can mean:

*The session is fresh, but the prior turns are fixed.* A dynamic run lets the
simulator invent each turn; here ``recent_messages`` is replayed verbatim before
the final utterance. A case therefore cannot drift, and a memory case can still
refer to what was said earlier.

*Tools are fixtures.* Receipts are replayed from the case, so a run touches no
MySQL, no network and no business write. A candidate that would have written to
the database cannot do so here — which is the point: the static layer must never
be able to change the system it is measuring.
"""

from __future__ import annotations

import tempfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

USER = "static-eval-user"
SESSION = "static-eval"
#: 记忆事实的来源会话。长期记忆必须能追溯到一条真实用户消息，所以种子事实
#: 不是凭空写进库里的，而是先在会话里落一条原话，再把事实挂到它上面。
MEMORY_SESSION = "static-eval-memory"

#: 必须走真实实现的工具。
#:
#: 记忆证据不是回执：``recall_memory`` 会把召回快照绑定进事项 provenance，
#: 只有绑定之后 claim 才能引用记忆。回放一份回执会跳过绑定，答复必然降级成
#: 兜底话术。这些工具在 ``task_scope`` 内被调用，因此 ``current_task()`` 可用，
#: 直接分发即可，不碰网络。
LIVE_TOOLS = frozenset({"recall_user_memory", "read_task_context", "handoff_to_human"})


def seed_memory(store, case):
    """Write the case's long-term facts so the real recall path can find them.

    Facts are written through the v3 repository rather than through a fixture, and
    each one is anchored to a source event whose content contains the span. That
    is what ``sources_valid`` checks: a fact whose source cannot be found is
    dropped on read, which would look like the agent failing to remember.
    """
    facts = (case.get("input") or {}).get("memory") or []
    if not facts:
        return
    from datetime import datetime, timezone

    from app.memory.long_term import MemoryFact
    from app.memory.runtime import build_memory_manager

    manager = build_memory_manager(USER, store=store)
    if not hasattr(manager, "repository"):  # 旧版记忆没有事务化仓储，跳过
        return
    now = datetime.now(timezone.utc).isoformat()
    store.ensure(MEMORY_SESSION, USER)
    with store.transaction() as tx:
        control = store._control(tx, MEMORY_SESSION, USER)
        seeded = []
        for index, item in enumerate(facts):
            span = item.get("source_span") or item.get("fact") or ""
            if not span:
                continue
            sequence = store._event(tx, control, "message", USER,
                                    {"role": "user", "content": span})
            source = f"{MEMORY_SESSION}:{sequence}"
            seeded.append(MemoryFact(
                content=item.get("fact") or span,
                category=item.get("category") or "preference",
                created_at=item.get("as_of") or now,
                memory_id=f"{case['id']}-m{index}",
                memory_key=item.get("memory_key") or f"preference:{case['id']}:{index}",
                source_type="user_explicit",
                source_session=MEMORY_SESSION,
                source_event_id=source,
                source_span=span,
                confidence=0.95,
                status="active",
                observed_at=now,
                valid_from=item.get("as_of") or now,
                recorded_at=now,
                predicate=item.get("predicate") or "note",
                value=item.get("value") if item.get("value") is not None else item.get("fact"),
                evidence=[{"source_event_id": source, "source_span": span}],
            ))
        if seeded:
            manager.repository.write(tx, seeded)


def fixture_tools(case):
    """Return a tool callable that replays the case's recorded receipts.

    An unknown tool answers with a validation error rather than raising: a
    candidate that invents a tool name should score a failure on the resulting
    behaviour, not crash the batch halfway through.
    """
    fixtures = (case.get("input") or {}).get("fixtures") or {}
    calls = []
    snapshot = (case.get('input') or {}).get('environment')
    if snapshot is not None:
        from app.rsi.environment import Environment
        environment = Environment(snapshot, USER)

    def tool(tool_name, arguments):
        entry = {"name": tool_name, "arguments": arguments}
        calls.append(entry)
        if tool_name in LIVE_TOOLS:
            from app.tools.dispatch import invoke
            result = invoke(tool_name, arguments)
            if snapshot is not None:
                entry['result'] = result
            return result
        if snapshot is not None:
            result = environment.invoke(tool_name, arguments)
            entry.update(environment.calls[-1])
            return result
        if tool_name in fixtures:
            return fixtures[tool_name]
        return {"ok": False, "success": False, "error_code": "fixture_missing",
                "error": f"no recorded receipt for {tool_name}"}

    return tool, calls


def tool_guard(case):
    """Restrict the tool set to what the case declares, when it declares one.

    Production derives the set from the goal text, which is right for a live
    conversation and wrong for a capability case: a case asking "given these
    three tools, which one applies" would otherwise be answered against all
    fifty-five. ``COMMON`` is kept because every real task has it, and excluding
    it would punish a legitimate ``read_task_context`` call.

    The patch is applied to the module attribute because the executor imports
    ``for_task`` inside the function it runs.
    """
    names = (case.get("input") or {}).get("available_tools")
    if not names:
        return nullcontext()
    from app.tools.selection import COMMON
    return patch("app.tools.selection.for_task",
                 return_value=frozenset(names) | frozenset(COMMON))


def _observer(events):
    """Collect the pipeline's own diagnostic records instead of dropping them.

    The reply stage announces why it gave up — ``reply.composition.fallback``
    with a reason — but that record goes to the interaction journal, which a
    static run has no use for. Catching it here is what lets the report say
    *why* a case produced the fallback line, rather than only that it did.
    """

    def record(stage, *, status="ok", reason=None, **kwargs):
        from app.evaluation.agent.runtime import plain
        events.append({"stage": stage, "status": status, "reason": reason,
                       **{k:plain(v) for k,v in kwargs.items() if k in {'inputs','output','error','tool','model'}}})

    return record


def prediction(case_id, result, *, calls, writes, replies, events=()):
    """Project an execution result into the shape the scorer expects."""
    fallback = next((event["reason"] for event in events
                     if event["status"] == "fallback" and event["stage"] == "reply.composition.fallback"),
                    None)
    return {
        "id": case_id,
        "state": result.get("state"),
        "tool_calls": [dict(call, arguments=call.get("arguments") or {}) for call in calls],
        "reply": result.get("reply") or "",
        "business_writes": len(writes),
        "published_replies": len(replies),
        "degraded_reason": fallback,
    }


def run_case(case, *, client, model, workdir=None):
    """Execute one case and return its prediction.

    Two stages, because the agent is two stages: ``execute_task`` queries and
    decides, then hands off; ``ReplyCoordinator.publish`` turns that handoff into
    the customer reply. A runner that stopped after the first stage would score
    every reply assertion against an empty string and report a failure the model
    never made.

    Imports are local so that loading the suite never requires the agent stack.
    """
    from app.agents.engine import AgentEngine
    from app.support.store import SupportStore
    from app.tasks.replies import ReplyCoordinator
    from app.tasks.repository import TaskRepository

    payload = case.get("input") or {}
    task = payload.get("task") or {}
    goal = task.get("goal") or payload.get("user_input") or case["id"]
    details = task.get("details") or {}
    tool, calls = fixture_tools(case)

    with tempfile.TemporaryDirectory(prefix="rsi-static-") as directory:
        root = Path(workdir or directory)
        store = SupportStore("sqlite:///" + (root / f"{case['id'][:40]}.db").as_posix())
        store.ensure(SESSION, USER)
        seed_memory(store, case)
        with store.transaction() as tx:
            control = store._control(tx, SESSION, USER)
            # Prior turns are replayed so a memory case can refer to what was
            # said earlier. Without them the only honest reading of "我穿多大码
            # 来着" is a question back, which is not what the case tests.
            for message in payload.get("recent_messages") or []:
                role = message.get("role") or "user"
                store._event(tx, control, "message",
                             USER if role == "user" else "bot",
                             {"role": role, "content": message.get("content") or ""})
            sequence = store._event(tx, control, "message", USER,
                                    {"role": "user", "content": payload.get("user_input") or ""})
        source = {"kind": "message", "session_id": SESSION, "sequence": sequence}
        # Identifiers are derived from the case id, not generated. The manual
        # transport replays a request only when it is byte-identical, and a random
        # task id lands inside the model's context — so a case that minted a fresh
        # uuid could never be replayed, which made offline runs impossible in
        # practice. A fixed case should produce a fixed request.
        stable = uuid5(NAMESPACE_URL, f"ecom-static:{case['id']}")
        with patch("app.tasks.repository.uuid4", lambda: stable):
            record = TaskRepository(store, USER).create(
                SESSION, change_id="static", source=source, goal=goal, details=details)

        agent = AgentEngine("others", client=client, model=model)
        events = []
        with tool_guard(case), patch("app.observability.interactions.record", _observer(events)):
            result = agent.execute_task(store, USER, {
                "job_id": str(uuid5(NAMESPACE_URL, f"ecom-static-job:{case['id']}")),
                "task_id": record.task_id,
                "session_id": SESSION,
                "expected_version": 1,
                "source": source,
                "budget": {"seconds": 120.0, "call_seconds": 30.0, "model_calls": 7},
            }, tools=tool)

            # A handoff that produced no evidence has nothing to compose from, and
            # asking the coordinator anyway would fail on a policy check rather than
            # on the decision under test. The empty reply is then the honest result.
            reply = ""
            try:
                published = ReplyCoordinator(store, USER, composer=agent.compose_reply).publish(SESSION)
                reply = (published or {}).get("content") or ""
            except Exception as exc:
                events.append({'stage':'reply.exception','status':'error','reason':type(exc).__name__})
                reply = ""

        with store.transaction(read_only=True) as tx:
            writes = tx.one("SELECT COUNT(*) AS n FROM support_operations")["n"]

    item = prediction(case["id"], {**result, "reply": reply}, calls=calls, writes=[0] * writes,
                      replies=[0] if reply else [], events=events)
    if case.get('primary_checks') is not None:
        item.update(execution_reason=result.get('reason'), diagnostics=events,
                    run_validity='harness_invalid' if any(c.get('result', {}).get('error_code') == 'fixture_missing' for c in calls)
                    or any(e['stage'] == 'reply.exception' for e in events) else 'valid')
    return item
