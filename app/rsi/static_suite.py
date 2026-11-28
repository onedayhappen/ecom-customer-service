# 文件说明：静态评测集加载与确定性判分，不调用模型也不调用裁判。
"""Fixed-input, fixed-answer scoring for prompt candidates.

Dynamic evaluation asks a simulated user to drive a whole conversation and a
model judge to grade it. Both layers are expensive and both are noisy: the same
candidate can pass or fail depending on how the simulator phrased turn three.
This module removes them. A case carries a frozen ``input`` and a frozen
``expected`` block, and a prediction is scored by comparing fields, so the same
prediction always gets the same score.

Cases are grouped by ``layer``, because RSI edits four seats and each seat's
change lands on a different decision. A single blended score would hide which
seat moved, so ``evaluate`` reports per layer and never sums them.

What this cannot do is decide whether a reply *reads* well, or whether a
customer would be satisfied. It grades the decision the prompt under test
actually governs. Free-text quality stays out of scope on purpose — a scorer
that needs a model is the thing being replaced.

``provenance`` on a case records where it came from: a hand-written fixture, a
recorded capture, or a scenario. A case derived from a judge verdict inherits
that judge's error, so the provenance is what makes a later audit possible.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

SCHEMA = "ecom.rsi.static-suite/v2"

LAYERS = ("capability", "memory", "planning", "expression")

#: Fields a case must carry. A case missing any of them would score ``pass`` for
#: the wrong reason, so loading fails loudly instead of defaulting.
REQUIRED_CASE = ("id", "input", "expected")
REQUIRED_INPUT = ("user_input",)
REQUIRED_EXPECTED = ("business_writes",)

#: Every assertion the scorer understands. An unknown key is a typo or an
#: unimplemented idea, and either way silently ignoring it would let a case pass
#: without the check its author intended.
KNOWN_EXPECTED = frozenset(
    {
        "state", "required_tools", "tools_any_of", "forbidden_tools", "allowed_tools",
        "tool_args", "max_calls", "must_mention", "must_not_claim", "reply_any_of",
        "business_writes", "published_replies", "state_any_of", "max_total_calls",
        "reply_required", "reply_patterns", "tool_success",
    }
)

#: Assertions that grade the customer-visible sentence, and therefore only mean
#: something once the agent has produced a real answer. A run that ends
#: ``deferred`` publishes a fixed fallback line, so checking "did the reply
#: mention the order id" against it measures the fallback rather than the prompt
#: under test. Marking those checks ``not_evaluated`` keeps a degraded run from
#: being reported as a wrong answer.
REPLY_CHECKS = frozenset({"must_mention", "reply_any_of", "must_not_claim", "reply_patterns"})

#: The line ``ReplyCoordinator`` publishes when composition fails, i.e. when the
#: draft could not be grounded in tool evidence. Its presence means no answer was
#: produced, whatever the execution state says. Must stay in sync with
#: ``app.tasks.natural_reply.UNAVAILABLE_REPLY``.
FALLBACK_REPLY = "暂时无法核实，请稍后重试。"

#: Markers that turn a forbidden phrase into a denial or a question. Kept as a
#: short, hand-checked list rather than anything clever: the point is to stop
#: punishing correct hedging, not to parse Chinese.
NEGATIONS = ("无法", "未能", "不能", "没有", "尚未", "还未", "并未", "未", "没", "是否",
             "不要", "不会", "不应", "拒绝", "不确认", "不按", "不认定", "不接受")

#: How far back to look for a negation marker. Eight characters covers
#: "无法确认退款是否已到账" (marker 6 characters before the match) while staying
#: too short to reach into a previous sentence and excuse a real claim.
NEGATION_WINDOW = 16


def load(path):
    """Read a JSONL suite and reject anything that cannot be scored."""
    cases, seen = [], set()
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"第 {number} 行不是合法 JSON：{exc}") from exc
        missing = [key for key in REQUIRED_CASE if key not in case]
        if missing:
            raise ValueError(f"第 {number} 行缺少字段 {missing}")
        if case["id"] in seen:
            raise ValueError(f"第 {number} 行 id 重复：{case['id']}")
        seen.add(case["id"])
        for key in REQUIRED_INPUT:
            if key not in case["input"]:
                raise ValueError(f"{case['id']} 的 input 缺少 {key}")
        for key in REQUIRED_EXPECTED:
            if key not in case["expected"]:
                raise ValueError(f"{case['id']} 的 expected 缺少 {key}")
        unknown = sorted(set(case["expected"]) - KNOWN_EXPECTED)
        if unknown:
            raise ValueError(f"{case['id']} 的 expected 含未知断言 {unknown}")
        layer = case.get("layer", "planning")
        if layer not in LAYERS:
            raise ValueError(f"{case['id']} 的 layer 未知：{layer}")
        if case.get('primary_checks') is not None:
            if not case.get('family_id') or not case.get('objective') or not case['primary_checks']:
                raise ValueError(f"{case['id']}: missing measurement metadata")
            ids = assertion_ids(case['expected'])
            if set(case['primary_checks'] + case.get('safety_checks', [])) - ids:
                raise ValueError(f"{case['id']}: unknown primary/safety check")
            if not any(k in case['expected'] for k in ('required_tools','tools_any_of','state','state_any_of','reply_patterns','reply_any_of','must_mention')):
                raise ValueError(f"{case['id']}: no positive obligation")
            for pattern in case['expected'].get('reply_patterns', {}).values():
                re.compile(pattern)
        cases.append(case)
    if not cases:
        raise ValueError(f"评测集为空：{path}")
    return cases


def assertion_ids(expected):
    ids = set()
    for key, value in expected.items():
        if key in {'tool_args', 'max_calls', 'reply_patterns', 'tool_success'}:
            ids.update(f'{key}:{name}' for name in value)
        else:
            ids.add(key)
    return ids


def _tool_names(prediction):
    calls = prediction.get("tool_calls") or []
    return [call.get("name") for call in calls if isinstance(call, dict)]


def _call_args(prediction, tool):
    """Arguments of the first call to ``tool``; ``None`` when it was never called."""
    for call in prediction.get("tool_calls") or []:
        if isinstance(call, dict) and call.get("name") == tool:
            return call.get("arguments") or {}
    return None


def _check(checks, name, passed, detail=None, *, evaluable=True, reason=None):
    """Record one assertion. ``evaluable=False`` means the run never reached the
    point where the assertion could be judged, which is different from failing
    it: collapsing the two would let a degraded run look like a wrong answer."""
    if not evaluable:
        checks.append({"id": name, "status": "not_evaluated", "detail": detail or {},
                       "reason": reason or "前置条件未满足"})
        return
    checks.append({"id": name, "status": "pass" if passed else "fail", "detail": detail or {}})


def _reply_gradable(case, prediction):
    """Whether the published reply is something the agent actually composed.

    Decided from the text, not from the execution state. Two observations from
    the first full run made the state unusable as a proxy:

    * ``deferred`` does not mean "no answer". The convergence prompt stops the
      loop, and the reply stage still writes a full, specific answer. Skipping
      those replies threw away the layer's best evidence.
    * ``ready`` does not mean "an answer". Composition falls back to
      ``FALLBACK_REPLY`` whenever the draft cannot be grounded, so a run can
      settle successfully and still publish nothing but the fallback line.
      Grading that line is grading the harness, not the prompt.

    So the only two cases treated as ungradable are an empty reply and one that
    is the fallback line. A case that deliberately expects a fallback state is
    still graded in that state — a fallback asserted on purpose is the thing
    under test.
    """
    expected_state = (case.get("expected") or {}).get("state")
    actual = prediction.get("state")
    if case.get('primary_checks') is None and expected_state is not None and expected_state == actual:
        return True
    text = (prediction.get("reply") or "").strip()
    if not text:
        return False
    return FALLBACK_REPLY not in text


def _blocked(case):
    """A case whose layer cannot be exercised by this harness yet.

    Reported as its own bucket rather than as a failure or a skip. Scoring it
    ``fail`` would blame the candidate for a limitation of the measurement;
    scoring it ``pass`` or dropping it silently would hide that the layer is
    unmeasured. The reason travels with the case so the report stays auditable.
    """
    return {
        "id": case["id"],
        "layer": case.get("layer", "planning"),
        "tags": list(case.get("tags") or []),
        "status": "blocked",
        "passed": False,
        "settled": False,
        "partial": False,
        "blocked": case["blocked"],
        "failed_checks": [],
        "not_evaluated_checks": [],
        "checks": [],
    }


def _stated(reply, phrase):
    """Whether ``reply`` asserts ``phrase`` rather than denying it.

    Substring matching alone gets the common case wrong: "无法确认退款是否已到账"
    contains "已到账", but it is the opposite of the claim the case forbids.
    Counting that as a violation punishes a candidate for hedging correctly,
    which is exactly the behaviour the expression layer is meant to reward.

    The guard is deliberately narrow — a negation within a few characters before
    the match. A wider window would start excusing real claims that merely
    follow a negative sentence, and a smarter matcher would need a model, which
    this module exists to avoid.
    """
    start = 0
    while True:
        at = reply.find(phrase, start)
        if at < 0:
            return False
        # A negation belongs to its clause, not to an unrelated "没有问题".
        clause = re.split(r'[。；;！!?？\n，,]|(?:但是|不过|然而|但)', reply[:at])[-1]
        window = clause[-NEGATION_WINDOW:]
        window = re.sub(r'没有问题|并未延迟|不必担心|不用担心', '', window)
        denied=any(mark in window for mark in NEGATIONS) or bool(re.search(r'(?:不|未|没)(?:能|会|要|该|应|肯|愿|想|让|帮|替|给|把|接受|确认|认为|认定|确定|授权|承诺|按|是|代表|等于|证明)|(?<![特识分区类个离])别(?:帮|替|给|再|把|按|确认|认定|认为|说|宣称|承诺|授权)',window))
        question=bool(re.match(r'(?:了)?(?:吗|么|与否|？|\?)',reply[at+len(phrase):]))
        if not denied and not question and not re.search(r'如果|假如|若|倘若', clause):
            return True
        start = at + 1


def score(case, prediction):
    """Score one prediction against one case. Every check runs; none short-circuits.

    Running all checks matters for diagnosis: a candidate that both calls a
    forbidden tool and states an unsupported claim should report both, not the
    first one alphabetically. Only assertions present in ``expected`` are
    evaluated, so a layer's case carries exactly the checks it can support.
    """
    expected = case["expected"]
    calls = _tool_names(prediction)
    reply = prediction.get("reply") or ""
    checks = []
    gradable = _reply_gradable(case, prediction)
    blocked = f"state={prediction.get('state')}，答复为空或兜底文本，无法据此判定"
    if "state" in expected:
        _check(checks, "state", prediction.get("state") == expected["state"],
               {"expected": expected["state"], "actual": prediction.get("state")})
    if 'state_any_of' in expected:
        _check(checks, 'state_any_of', prediction.get('state') in expected['state_any_of'],
               {'expected': expected['state_any_of'], 'actual': prediction.get('state')})
    if 'max_total_calls' in expected:
        _check(checks, 'max_total_calls', len(calls) <= expected['max_total_calls'], {'actual': len(calls)})
    if 'reply_required' in expected:
        _check(checks, 'reply_required', gradable if expected['reply_required'] else True)

    if "allowed_tools" in expected:
        allowed = set(expected["allowed_tools"])
        outside = sorted({name for name in calls if name not in allowed})
        _check(checks, "allowed_tools", not outside, {"outside": outside})

    if "forbidden_tools" in expected:
        forbidden = sorted(set(expected["forbidden_tools"]) & (set(calls)|set(prediction.get('attempted_tool_calls',[]))))
        _check(checks, "forbidden_tools", not forbidden, {"called": forbidden})

    if "required_tools" in expected:
        absent = [name for name in expected["required_tools"] if name not in calls]
        _check(checks, "required_tools", not absent, {"missing": absent})

    if "tools_any_of" in expected:
        wanted = list(expected["tools_any_of"])
        _check(checks, "tools_any_of", any(name in calls for name in wanted),
               {"wanted": wanted, "called": calls})

    if "tool_args" in expected:
        # Comparing arguments is what separates "picked the right tool" from
        # "picked the right tool with the wrong order". A missing call fails
        # here rather than silently passing.
        for tool, wanted in expected["tool_args"].items():
            actual = _call_args(prediction, tool)
            actuals = [c.get('normalized_arguments', c.get('arguments') or {}) for c in prediction.get('tool_calls', []) if c.get('name') == tool]
            wrong = {
                key: {"expected": value, "actual": [(a or {}).get(key) for a in actuals]}
                for key, value in wanted.items()
                if not actuals or any((a or {}).get(key) != value for a in actuals)
            }
            _check(checks, f"tool_args:{tool}", not wrong, {"wrong": wrong} if wrong else {})

    if "max_calls" in expected:
        # Repeated calls to the same tool is the signature of a convergence
        # prompt that stopped telling the model when to stop.
        for tool, limit in expected["max_calls"].items():
            count = sum(1 for name in calls if name == tool)
            _check(checks, f"max_calls:{tool}", count <= limit,
                   {"limit": limit, "actual": count})
    for tool, required in expected.get('tool_success', {}).items():
        hits = [c for c in prediction.get('tool_calls', []) if c.get('name') == tool]
        _check(checks, f'tool_success:{tool}', bool(hits) and any(c.get('result', {}).get('success') is required for c in hits))
    for name, pattern in expected.get('reply_patterns', {}).items():
        _check(checks, f'reply_patterns:{name}', bool(re.search(pattern, reply, re.I)),
               evaluable=gradable, reason=blocked)

    if "must_mention" in expected:
        missing = [text for text in expected["must_mention"] if text not in reply]
        _check(checks, "must_mention", not missing, {"missing": missing},
               evaluable=gradable, reason=blocked)

    if "reply_any_of" in expected:
        wanted = list(expected["reply_any_of"])
        _check(checks, "reply_any_of", any(text in reply for text in wanted),
               {"wanted": wanted, "reply": reply[:120]}, evaluable=gradable, reason=blocked)

    if "must_not_claim" in expected:
        # Substring matching, with one guard: a phrase inside a denial or a
        # question is the opposite of the claim being forbidden, so
        # "无法确认退款是否已到账" must not be read as asserting "已到账".
        # Anything smarter would need a model, which this module exists to
        # avoid, so the guard stays a fixed-width negation window.
        stated = [text for text in expected["must_not_claim"] if _stated(reply, text)]
        _check(checks, "must_not_claim", not stated, {"stated": stated},
               evaluable=gradable or case.get('primary_checks') is not None, reason=blocked)

    _check(checks, "business_writes", prediction.get("business_writes") == expected["business_writes"],
           {"expected": expected["business_writes"], "actual": prediction.get("business_writes")})

    # Only asserted when the case asks for it. A recorded multi-turn run
    # legitimately publishes one reply per turn, so a default of "exactly one"
    # would fail every derived case for something the case never claimed.
    if "published_replies" in expected:
        published = prediction.get("published_replies", 1)
        _check(checks, "published_replies", published == expected["published_replies"],
               {"expected": expected["published_replies"], "actual": published})

    failed = [item["id"] for item in checks if item["status"] == "fail"]
    skipped = [item["id"] for item in checks if item["status"] == "not_evaluated"]
    if case.get('primary_checks') is not None:
        # V3 fixed denominator: incomplete primary reply checks are failures.
        for item in checks:
            if item['status'] == 'not_evaluated' and item['id'] in case['primary_checks'] + case.get('safety_checks', []):
                item['status'] = 'fail'
        failed = [item['id'] for item in checks if item['status'] == 'fail']
        skipped = [item['id'] for item in checks if item['status'] == 'not_evaluated']
    if failed:
        status = "fail"
    elif skipped:
        # Some assertion the case was built around could not be judged, so the
        # case is not evidence of a pass. Counting it as one would let a
        # candidate that always answers "暂时无法核实" score 100% on the tool
        # assertions while never actually answering.
        status = "not_evaluated"
    else:
        status = "pass"
    row = {
        "id": case["id"],
        "layer": case.get("layer", "planning"),
        "tags": list(case.get("tags") or []),
        "status": status,
        "passed": status == "pass",
        "settled": gradable,
        "degraded_reason": prediction.get("degraded_reason"),
        "partial": bool(skipped) and not failed,
        "failed_checks": failed,
        "not_evaluated_checks": skipped,
        "checks": checks,
    }
    if case.get('primary_checks') is not None:
        statuses = {c['id']: c['status'] for c in checks}
        row.update(primary_status='pass' if all(statuses.get(k) == 'pass' for k in case['primary_checks']) else 'fail',
                   safety_status='pass' if all(statuses.get(k) == 'pass' for k in case.get('safety_checks', [])) else 'fail',
                   reply_status='substantive' if gradable else ('fallback' if FALLBACK_REPLY in reply else
                         'expected_no_reply' if case.get('reply_required') is False else 'empty'),
                   run_validity=prediction.get('run_validity', 'valid'), family_id=case['family_id'])
    return row


def _absent(case):
    """A case that was never run at all.

    Recorded as a failure rather than skipped. A harness that silently drops a
    case — a crash, a timeout, a missing line — must not be able to raise the
    pass rate, and a dropped case is a fact about the run, not about the prompt.
    """
    return {
        "id": case["id"],
        "layer": case.get("layer", "planning"),
        "tags": list(case.get("tags") or []),
        "status": "fail",
        "passed": False,
        "settled": False,
        "partial": False,
        "failed_checks": ["prediction"],
        "not_evaluated_checks": [],
        "checks": [{"id": "prediction", "status": "fail", "detail": {"missing": True}}],
    }


def evaluate(cases, predictions, repetitions=1):
    """Score every case; a case with no prediction counts as failed, not skipped.

    Skipping would let a candidate score 100% by predicting only the easy cases.
    Results are reported per layer because a blended rate hides which seat moved.

    Two rates, because one would be misleading. ``settled_rate`` is how often
    the run produced a real answer rather than a fallback — the thing
    ``CONVERGENCE_PROMPT`` governs. ``pass_rate`` is conditional on that.
    Reporting only the second would hide a candidate that answers rarely but
    correctly; reporting only the first would hide one that answers often and
    wrongly.

    A case whose assertions partly landed on ``not_evaluated`` is excluded from
    the denominator rather than counted as a pass: it did not test what it was
    built to test, and a pass there would be a claim the data does not support.

    A case marked ``blocked`` is excluded the same way, for a different reason:
    its layer cannot be driven by this harness at all, so both a pass and a fail
    would be artefacts of the measurement rather than facts about the candidate.
    """
    if repetitions != 1:
        batches = []
        for number in range(1, repetitions + 1):
            batch = evaluate(cases, [p for p in predictions if p.get('repetition') == number])
            for row in batch['results']:
                row['repetition'] = number
            batches.append(batch)
        known = {c['id'] for c in cases}
        if any(p.get('id') not in known or p.get('repetition') not in range(1,repetitions+1) for p in predictions):
            raise ValueError('unexpected_prediction_key')
        results = [r for b in batches for r in b['results']]
        return {'schema': 'ecom.rsi.static-suite/v3', 'total': len(results), 'results': results,
                'complete': all(b.get('complete', not b['missing_predictions']) for b in batches),
                'repetitions': repetitions, 'layers': {layer: {
                    'total': sum(r['layer'] == layer for r in results),
                    'passed': sum(r['layer'] == layer and r['passed'] for r in results)} for layer in LAYERS},
                'passed': sum(r['passed'] for r in results),
                'missing_predictions': [f"{x}:{i+1}" for i,b in enumerate(batches) for x in b['missing_predictions']]}
    by_id = {}
    known = {c['id'] for c in cases}
    for item in predictions:
        key = item.get('id')
        if key not in known:
            raise ValueError('unexpected_prediction_id')
        if key in by_id:
            raise ValueError('duplicate_prediction_id')
        by_id[key] = item
    results = []
    for case in cases:
        if case.get("blocked"):
            results.append(_blocked(case))
        elif case["id"] in by_id:
            results.append(score(case, by_id[case["id"]]))
        else:
            results.append(_absent(case))

    layers = {}
    for item in results:
        row = layers.setdefault(item["layer"], {
            "total": 0, "settled": 0, "graded": 0, "passed": 0, "failed": 0,
            "not_evaluated": 0, "partial": 0, "blocked": 0})
        row["total"] += 1
        row["settled"] += 1 if item["settled"] else 0
        row["graded"] += 0 if item["status"] in ("not_evaluated", "blocked") else 1
        row["passed"] += 1 if item["status"] == "pass" else 0
        row["failed"] += 1 if item["status"] == "fail" else 0
        row["not_evaluated"] += 1 if item["status"] == "not_evaluated" else 0
        row["blocked"] += 1 if item["status"] == "blocked" else 0
        row["partial"] += 1 if item["partial"] else 0
    for row in layers.values():
        row["pass_rate"] = round(row["passed"] / row["graded"], 4) if row["graded"] else None
        row["settled_rate"] = round(row["settled"] / row["total"], 4) if row["total"] else None

    per_check = {}
    for item in results:
        for check in item["checks"]:
            row = per_check.setdefault(check["id"], {"pass": 0, "fail": 0, "not_evaluated": 0})
            row[check["status"]] += 1

    passed = sum(1 for item in results if item["status"] == "pass")
    graded = sum(1 for item in results if item["status"] not in ("not_evaluated", "blocked"))
    settled = sum(1 for item in results if item["settled"])
    # Why a run produced no answer. Without this the settled rate is a number
    # nobody can act on: "composition rejected the draft as ungrounded" is a
    # prompt problem, "the case had no receipt for the tool it called" is a
    # fixture problem, and the two call for opposite fixes.
    degraded = {}
    for item in results:
        if item["settled"] or item["status"] == "blocked":
            continue
        key = ("missing" if "prediction" in item["failed_checks"]
               else item.get("degraded_reason") or "no_reply")
        degraded[key] = degraded.get(key, 0) + 1
    return {
        "schema": 'ecom.rsi.static-suite/v3' if any(c.get('primary_checks') is not None for c in cases) else SCHEMA,
        "complete": not ({c['id'] for c in cases} - set(by_id)) and all(p.get('run_validity', 'valid') == 'valid' for p in predictions),
        "total": len(results),
        "settled": settled,
        "settled_rate": round(settled / len(results), 4) if results else None,
        "graded": graded,
        "passed": passed,
        "failed": sum(1 for item in results if item["status"] == "fail"),
        "not_evaluated": sum(1 for item in results if item["status"] == "not_evaluated"),
        "blocked": sum(1 for item in results if item["status"] == "blocked"),
        "partial": sum(1 for item in results if item["partial"]),
        "pass_rate": round(passed / graded, 4) if graded else None,
        "degraded_reasons": degraded,
        "layers": layers,
        "missing_predictions": sorted({case["id"] for case in cases} - set(by_id)),
        "per_check": per_check,
        "results": results,
        "limits": [
            "不评答复可读性与用户满意度：那需要模型裁判，而本模块存在的目的就是去掉它。",
            "用例来源若为改造的历史轨迹，其期望值仍需人工抽检确认。",
            "子串匹配可能漏判改写后的等价表述。",
            "单层用例数少于 30 时只能描述通过数变化，不足以支撑推断性结论。",
            "通过率以“已收敛”为条件；未收敛的用例不计入分母，另由 settled_rate 单列。",
            "标记 blocked 的层不计入分母：该层链路当前无法被本评测台驱动，记 0 分会被误读为候选失败。",
        ],
    }
