# 文件说明：把单 case 的失败按可观测证据归因到策略座位。
"""Attribute a failed case to one policy seat using only observable evidence.

Attribution is the only place where a failure is turned into a *target*. A wrong
seat does not just waste a round: it points the Tuner at assets that cannot
influence the observed behaviour, and a closed seat (``action``) owns no asset at
all, so the round can never produce a patch. Every rule below therefore prefers
silence (``unknown``) over a guess, and the caller aborts the run once the
unknown share passes :data:`UNKNOWN_RATIO_LIMIT`.

The rules are evaluated in order and the first hit decides the seat. Later hits
are kept as ``alternatives`` so a human reviewing the round can see that the
evidence was ambiguous.
"""

from __future__ import annotations

from app.evaluation.agent.contracts import DIMENSIONS
from app.tools.catalog import BY_NAME

UNKNOWN_RATIO_LIMIT = 0.4
FLOW_DOMAIN = "flow"
ASK_MARKERS = ("？", "?")

#: Business domains a case category may legitimately touch. A tool outside the
#: set means the agent looked up the wrong kind of object, which is a capability
#: (tool-description) problem rather than a reasoning problem. Categories absent
#: from this table skip the rule entirely: an unknown taxonomy must not become a
#: fabricated attribution.
CATEGORY_DOMAINS: dict[str, frozenset[str]] = {
    "商品咨询": frozenset({"product", "policy", "user"}),
    "跨店比价": frozenset({"product", "policy", "user"}),
    "破损售后": frozenset({"sale", "order", "product"}),
    "库存补货": frozenset({"product", "order", "user"}),
    "配送运费": frozenset({"order", "product", "user"}),
}

DOMAIN_NAMES = {
    "order": "订单",
    "product": "商品",
    "sale": "售后",
    "invoice": "发票",
    "coupon": "优惠券",
    "policy": "政策",
    "user": "账户",
    "flow": "流程",
}


class AttributionUnreliable(ValueError):
    """Raised when too many cases cannot be attributed to any seat."""

    def __init__(self, ratio, unknown, total):
        super().__init__("attribution_unreliable")
        self.ratio = ratio
        self.unknown = unknown
        self.total = total


def _seq(row):
    value = row.get("_seq")
    return value if isinstance(value, int) else 0


def _observations(capture):
    return capture.get("observations") or {}


def _result(report):
    results = report.get("results") or []
    return results[0] if results else None


def failed_dimensions(result):
    """Return the dimensions that did not pass, ignoring non-applicable ones."""
    failed = []
    for name in DIMENSIONS:
        status = (result.get("dimensions") or {}).get(name, {}).get("status")
        if status in (None, "not_applicable", "pass"):
            continue
        failed.append(name)
    return failed


def _business_tools(capture):
    rows = []
    for row in _observations(capture).get("tool_calls") or []:
        tool = BY_NAME.get(row.get("tool"))
        if tool is None or tool.domain == FLOW_DOMAIN:
            continue
        rows.append((_seq(row), tool))
    rows.sort(key=lambda item: item[0])
    return rows


def reply_text(row):
    """Return a public reply's text, tolerating both captured shapes.

    Current captures copy ``content`` onto the reply row; older ones only carry
    it under ``payload``. Reading one shape silently drops every reply in the
    other, which is exactly how a clarification rule can look "never triggered"
    on real data while being correct in code.
    """
    text = row.get("content")
    if isinstance(text, str) and text:
        return text
    payload = row.get("payload")
    if isinstance(payload, dict):
        value = payload.get("content")
        if isinstance(value, str):
            return value
    return ""


def _asks(text):
    return any(marker in text for marker in ASK_MARKERS)


def _clarification_turns(capture):
    """Count turns that answered the user with a question and no lookup.

    A turn starts at the user message and ends at the assistant reply. Any tool
    call inside that window means the agent did investigate, so the reply is not
    a blind clarification even when it ends with a question.
    """
    observations = _observations(capture)
    replies = sorted((r for r in observations.get("replies") or [] if _seq(r)), key=_seq)
    call_points = sorted(_seq(r) for r in observations.get("tool_calls") or [])
    user_points = sorted(
        _seq(r)
        for r in observations.get("events") or []
        if r.get("kind") in {"user_step", "user_followup"} and _seq(r)
    )
    count = 0
    for reply in replies:
        if not _asks(reply_text(reply)):
            continue
        point = _seq(reply)
        start = max((p for p in user_points if p < point), default=0)
        if any(start < p < point for p in call_points):
            continue
        count += 1
    return count


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _used_memory(capture):
    """Return the fact strings a memory read surfaced, if any were readable."""
    facts = []
    for row in _observations(capture).get("memory") or []:
        if row.get("kind") != "read" or row.get("blocked"):
            continue
        for fact in row.get("facts") or []:
            facts.extend(text for text in _strings(fact) if len(text) >= 2)
    return facts


def _expects_operation(case):
    """True when the case authorises a business write at all.

    ``operations`` and ``writes`` are structurally empty in the read-only
    evaluation harness, so without this guard every task-completion failure would
    be blamed on the closed ``action`` seat.
    """
    return any(phase.get("confirmations") for phase in case.get("phases") or [])


def _signal(rule, seat, weight, evidence):
    return {"rule": rule, "seat": seat, "weight": weight, "evidence": evidence}


def _rule_no_operation_submitted(case, result, capture, failed):
    if "task_completion" not in failed or not _expects_operation(case):
        return None
    observations = _observations(capture)
    if observations.get("operations") or observations.get("writes"):
        return None
    return _signal(
        "no_operation_submitted",
        "action",
        0.8,
        "本 case 需要提交业务操作，但 operations 与 writes 均为空，任务完成度失败",
    )


def _rule_tool_object_mismatch(case, result, capture, failed):
    allowed = CATEGORY_DOMAINS.get(case.get("category") or "")
    if allowed is None:
        return None
    tools = _business_tools(capture)
    if not tools:
        return None
    _, tool = tools[0]
    if tool.domain in allowed:
        return None
    names = "、".join(DOMAIN_NAMES.get(d, d) for d in sorted(allowed))
    return _signal(
        "tool_object_mismatch",
        "capability",
        0.75,
        f"目标对象属于{case.get('category')}（允许 {names}），首个业务工具 {tool.name} 属于"
        f"{DOMAIN_NAMES.get(tool.domain, tool.domain)}",
    )


def _rule_clarify_not_converged(case, result, capture, failed):
    count = _clarification_turns(capture)
    if count < 2:
        return None
    return _signal(
        "clarify_not_converged",
        "planning",
        0.7,
        f"有 {count} 轮未做任何查询就反问用户，澄清没有收敛",
    )


def _rule_memory_unused(case, result, capture, failed):
    facts = _used_memory(capture)
    if not facts:
        return None
    replies = " ".join(reply_text(row) for row in _observations(capture).get("replies") or [])
    if any(fact in replies for fact in facts):
        return None
    return _signal(
        "memory_unused",
        "memory",
        0.65,
        f"记忆读取返回 {len(facts)} 条事实，但公开答复没有引用其中任何一条",
    )


def _rule_reply_missing_limit(case, result, capture, failed):
    if failed != ["reply_accuracy"]:
        return None
    return _signal(
        "reply_missing_limit",
        "expression",
        0.6,
        "任务完成与上下文一致均通过，只有答复准确性失败，属于表达层遗漏边界",
    )


def _rule_task_unfinished(case, result, capture, failed):
    """Only task completion failed: the agent looked in the right place and stopped short.

    Context and accuracy passing means the agent used the right objects and told
    the truth; it simply never turned what it found into the answer the user
    asked for. That is a planning failure, not a capability or wording one.
    """
    if failed != ["task_completion"]:
        return None
    return _signal(
        "task_unfinished",
        "planning",
        0.55,
        "上下文一致与答复准确均通过，只有任务完成失败：查到了但没有收敛成结论",
    )


def _rule_evidence_not_converged(case, result, capture, failed):
    """Task and accuracy failed together while the objects stayed straight.

    ``context_consistency`` passing is the load-bearing part: it means the agent
    kept the right order, item and user in view throughout. An agent that queried
    the right objects with the right tools has no capability problem to fix — the
    tool descriptions were evidently sufficient to find them. What is left is that
    the evidence it gathered never became the answer: the task is incomplete *and*
    the reply says something unsupported, which is one failure, not two.

    A trajectory with no business tool call is excluded. There the agent never
    investigated, so "did not converge" describes nothing, and the failure could
    equally be a runner fault.
    """
    if set(failed) != {"task_completion", "reply_accuracy"}:
        return None
    if not _business_tools(capture):
        return None
    return _signal(
        "evidence_not_converged",
        "planning",
        0.6,
        "对象始终一致且已用正确工具查询，但任务未完成且答复不准确：取到的证据没有收敛成结论",
    )


RULES = (
    _rule_no_operation_submitted,
    _rule_tool_object_mismatch,
    _rule_clarify_not_converged,
    _rule_memory_unused,
    _rule_reply_missing_limit,
    _rule_task_unfinished,
    _rule_evidence_not_converged,
)


def _unknown(case_id):
    return {
        "case_id": case_id,
        "seat": "unknown",
        "confidence": 0.0,
        "signals": [],
        "alternatives": [],
    }


def classify(case, report, capture):
    """Return the :ref:`5.5` attribution document for one case.

    A case that passed carries no failure to attribute, so it yields ``unknown``.
    Callers should only classify failed cases; the guard exists so a mis-wired
    loop cannot invent a seat for a healthy trajectory.
    """
    result = _result(report)
    if result is None:
        raise ValueError("report_missing_results")
    if capture.get("started") is not True:
        raise ValueError("capture_not_started")

    case_id = case.get("id")
    if result.get("passed") is True:
        return _unknown(case_id)

    failed = failed_dimensions(result)
    if not failed:
        return _unknown(case_id)

    hits = [hit for hit in (rule(case, result, capture, failed) for rule in RULES) if hit]
    if not hits:
        return _unknown(case_id)

    primary = hits[0]
    return {
        "case_id": case_id,
        "seat": primary["seat"],
        "confidence": primary["weight"],
        "signals": [{"rule": hit["rule"], "evidence": hit["evidence"]} for hit in hits],
        "alternatives": [
            {"seat": hit["seat"], "reason": hit["evidence"]}
            for hit in hits[1:]
            if hit["seat"] != primary["seat"]
        ],
    }


def unknown_ratio(attributions):
    """Share of cases that could not be attributed to any seat."""
    items = list(attributions)
    if not items:
        return 0.0
    return sum(1 for item in items if item.get("seat") == "unknown") / len(items)


def check_reliable(attributions):
    """Return the unknown share, or raise when attribution is too weak to use."""
    items = list(attributions)
    ratio = unknown_ratio(items)
    if ratio > UNKNOWN_RATIO_LIMIT:
        unknown = sum(1 for item in items if item.get("seat") == "unknown")
        raise AttributionUnreliable(ratio, unknown, len(items))
    return ratio
