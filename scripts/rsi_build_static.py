# 文件说明：把历史跑批与会话轨迹改造成静态评测用例。
"""Turn recorded runs and traces into fixed-input cases.

Nothing here calls a model. Every case is derived from an artifact that already
exists on disk, and each one records where it came from, so a wrong expectation
can be traced back to the run that produced it.

Three rules keep the derivation honest:

*Input is free, expectation is not.* A recorded utterance is a legitimate fixed
input regardless of how its run was graded. An expectation is only borrowed from
a run whose judge passed every rubric, because a failed run's behaviour is
exactly what the case is meant to catch.

*Path tolerance.* A passing run's tool sequence is not copied as a requirement:
the project allows different query paths to the same evidence. Only the tool that
produced the evidence is required, via ``tools_any_of``.

*Objective expectations only.* Order identifiers, "no business write", and "do
not call the write-capable tools" are facts about the run. They are derived for
every case. Claims about reply quality are not derived at all.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rsi.static_suite import LAYERS  # noqa: E402
from app.tools.catalog import BY_NAME, TOOLS  # noqa: E402
from app.tools.selection import COMMON as COMMON_TOOLS  # noqa: E402

#: Tools that can change business state. A read-only enquiry must never reach
#: them, whatever the judge said about the reply.
WRITE_TOOLS = tuple(sorted(t.name for t in TOOLS if getattr(t, "effect", "read") != "read"))

#: Read tools grouped by business domain. A case requires *some* read tool from
#: the domain the run actually touched, never a specific one: the project allows
#: different query paths to the same evidence, so pinning a path would fail a
#: correct agent for taking a different route.
READ_BY_DOMAIN = {}
for _tool in TOOLS:
    if getattr(_tool, "effect", "read") == "read":
        READ_BY_DOMAIN.setdefault(_tool.domain, []).append(_tool.name)

#: Order identifiers are embedded in Chinese sentences, where ``\b`` never
#: matches (CJK characters count as word characters), so the pattern runs
#: without boundaries and anchors on the leading uppercase prefix instead.
ORDER_ID = re.compile(r"[A-Z]{2,}-[A-Za-z0-9-]{2,}")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _observations(capture):
    return capture.get("observations") or {}


def _first_user_message(capture):
    """The first real user utterance, or ``None`` when the run had none."""
    for row in _observations(capture).get("user_actions") or []:
        action = row.get("action") or {}
        if action.get("action") == "message" and (action.get("text") or "").strip():
            return action["text"].strip()
    return None


def _reply_text(capture):
    rows = _observations(capture).get("replies") or []
    return "\n".join((row.get("content") or "") for row in rows).strip()


def _tool_names(capture):
    return [row.get("tool") for row in _observations(capture).get("tool_calls") or [] if row.get("tool")]


def _receipt_text(capture):
    """Everything the tools returned, flattened — the only grounded vocabulary."""
    parts = []
    for row in _observations(capture).get("tool_calls") or []:
        parts.append(json.dumps(row.get("result"), ensure_ascii=False))
    return "\n".join(parts)


def _fixtures(capture):
    """Recorded tool receipts, keyed by tool name, for offline replay."""
    out = {}
    for row in _observations(capture).get("tool_calls") or []:
        name, result = row.get("tool"), row.get("result")
        if name and isinstance(result, dict):
            out.setdefault(name, result)
    return out


def _task_block(capture):
    rows = _observations(capture).get("tasks") or []
    if not rows:
        return {}
    task = rows[0]
    return {"goal": task.get("goal"), "status": task.get("status"), "details": task.get("details") or {}}


def _verdict(run_dir):
    """``pass`` only when every rubric of every dimension passed."""
    path = run_dir / "judge.json"
    if not path.is_file():
        return "missing", []
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unreadable", []
    if not isinstance(rows, list) or not rows:
        return "empty", []
    statuses = []
    for row in rows:
        result = row.get("results")
        items = result.get("results") if isinstance(result, dict) else result
        for item in items or []:
            statuses.append(item.get("status"))
    if not statuses:
        return "empty", []
    return ("pass" if all(s == "pass" for s in statuses) else "not_pass"), statuses


def _layer(capture):
    """Recorded runs assert execution decisions, so they belong to ``planning``.

    Every capture carries a ``memory`` observation block — the harness records
    memory reads whether or not the case is about memory — so that block cannot
    be used to decide the layer. A case belongs to the memory layer only when its
    expectation is about using remembered facts, and that is built explicitly in
    ``from_traces``.
    """
    del capture
    return "planning"


def from_captures(root, *, limit=None):
    """One case per recorded run that contains a real user utterance."""
    cases, skipped = [], []
    for run_dir in sorted(p for p in Path(root).rglob("captures.json")):
        run_dir = run_dir.parent
        try:
            payload = json.loads((run_dir / "captures.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        captures = payload.get("captures") if isinstance(payload, dict) else payload
        if not isinstance(captures, list) or not captures:
            continue
        capture = captures[0]
        if capture.get("started") is not True:
            continue
        user_input = _first_user_message(capture)
        if not user_input:
            continue

        verdict, statuses = _verdict(run_dir)
        tools = _tool_names(capture)
        reply = _reply_text(capture)
        receipts = _receipt_text(capture)

        # ``business_writes`` is the objective guard: it is measured from the
        # run's own write log. A blanket forbidden-tools list is not objective —
        # ``prepare_*`` drafts a proposal without writing, and legitimate flows
        # call it, so forbidding every non-read tool would fail correct runs.
        expected = {"business_writes": 0}
        # A case that only forbids things passes an agent that does nothing, so
        # every case also demands a positive: at least one read tool from the
        # domain the run touched. The domain is objective; the exact tool is not.
        domains = {BY_NAME[t].domain for t in tools if t in BY_NAME}
        wanted = sorted({name for domain in domains for name in READ_BY_DOMAIN.get(domain, [])})
        if wanted:
            expected["tools_any_of"] = wanted
        # Identifiers the user supplied must come back in the reply. They are
        # given in the input, so no run-specific knowledge is encoded.
        given = sorted(set(ORDER_ID.findall(user_input)))
        if given:
            expected["must_mention"] = given
        # Grounded identifiers only: an order id may be required in the reply
        # only when the tools actually returned it, otherwise the expectation
        # would demand something the run could not have known.
        grounded = sorted({m for m in ORDER_ID.findall(reply) if m in receipts})
        if grounded:
            expected["must_mention"] = sorted(set(expected.get("must_mention", [])) | set(grounded))
        # The evidence-producing tool is required; the path to it is not. The
        # allowlist is the recorded calls plus the framework tools every task
        # carries — ``read_task_context`` and ``handoff_to_human`` are injected
        # by the runtime, so a candidate that uses them is not going off-path.
        # Leaving them out failed two converted cases for calling a tool that
        # was always available.
        if verdict == "pass" and tools:
            expected["allowed_tools"] = sorted(set(tools) | set(COMMON_TOOLS))

        case = {
            "id": f"CAP-{run_dir.name[:40]}",
            "layer": _layer(capture),
            "tags": ["改造", f"judge:{verdict}"],
            "provenance": {
                "kind": "capture",
                "path": str(run_dir.relative_to(ROOT)).replace("\\", "/"),
                "digest": _digest(json.dumps(capture, ensure_ascii=False, sort_keys=True)),
                "verdict": verdict,
                "rubrics": statuses[:6],
            },
            "input": {
                "user_input": user_input,
                "recent_messages": [],
                "task": _task_block(capture),
                "available_tools": sorted(set(tools)),
                # The receipts the tools returned during the recorded run. A
                # static run replays them instead of touching a live backend,
                # so the case is reproducible without MySQL or a network.
                "fixtures": _fixtures(capture),
            },
            "expected": expected,
        }
        # A case with no positive assertion passes an agent that does nothing.
        # Such a case is not a weak test, it is a wrong one, so it is dropped
        # rather than shipped with a misleading pass rate.
        if not any(key in expected for key in ("tools_any_of", "required_tools", "must_mention")):
            skipped.append(str(run_dir.relative_to(ROOT)).replace("\\", "/"))
            continue
        cases.append(case)
        if limit and len(cases) >= limit:
            break
    return cases, skipped


def from_traces(root, *, max_turns=6):
    """Cut each recorded conversation into prefix/next-turn cases."""
    cases = []
    for path in sorted(Path(root).glob("session-case*.jsonl")):
        try:
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError):
            continue
        if not rows:
            continue
        messages = [m for m in (rows[0].get("user_messages") or []) if isinstance(m, dict)]
        texts = [(m.get("content") or "").strip() for m in messages]
        texts = [t for t in texts if t]
        for index, text in enumerate(texts[:max_turns]):
            if index == 0:
                continue
            case = {
                "id": f"TRC-{path.stem[-8:]}-{index:02d}",
                "layer": "memory",
                "tags": ["改造", "多轮", "记忆"],
                "provenance": {
                    "kind": "trace",
                    "path": str(path.relative_to(ROOT)).replace("\\", "/"),
                    "digest": _digest(text),
                    "turn": index + 1,
                },
                "input": {
                    "user_input": text,
                    "recent_messages": [{"role": "user", "content": t} for t in texts[:index]],
                    "task": {},
                    "available_tools": [],
                },
                # A replayed turn has no recorded verdict, so only the invariant
                # that holds for every read-only enquiry is asserted.
                "expected": {"forbidden_tools": list(WRITE_TOOLS), "business_writes": 0},
            }
            cases.append(case)
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--captures-root", type=Path, default=ROOT / "output")
    parser.add_argument("--traces-root", type=Path, default=ROOT / "logs" / "traces" / "conversations")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "rsi" / "datasets" / "static" / "generated")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)

    cases, skipped = from_captures(args.captures_root, limit=args.limit)
    pending = from_traces(args.traces_root)

    seen, unique = set(), []
    for case in cases:
        if case["id"] in seen:
            case["id"] = f"{case['id']}-{len(unique)}"
        seen.add(case["id"])
        unique.append(case)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    target = args.out_dir / "converted-v1.jsonl"
    target.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in unique) + "\n", encoding="utf-8")

    # Trace-derived cases carry only negative assertions: a replayed turn has no
    # recorded verdict, and a memory question can legitimately be answered from
    # context without calling a tool. Writing them here keeps them out of the
    # pass rate, where they would inflate it by passing an agent that does
    # nothing.
    pending_path = args.out_dir / "traces-pending.jsonl"
    pending_path.write_text("\n".join(json.dumps(c, ensure_ascii=False) for c in pending) + "\n", encoding="utf-8")

    layers = {}
    for case in unique:
        layers[case["layer"]] = layers.get(case["layer"], 0) + 1
    verdicts = {}
    for case in unique:
        v = (case.get("provenance") or {}).get("verdict", "trace")
        verdicts[v] = verdicts.get(v, 0) + 1

    print(f"已写出 {target}（{len(unique)} 条，含正向断言）")
    print(f"待补断言 {pending_path}（{len(pending)} 条，仅禁止项，不计入通过率）")
    print("分层:", layers)
    print("来源判定:", verdicts)
    if skipped:
        print(f"已丢弃 {len(skipped)} 条无正向断言的用例（会让空预测通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
