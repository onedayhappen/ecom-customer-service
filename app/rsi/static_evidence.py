# 文件说明：把静态评测的失败投影成 Tuner 能消费的证据信封。
"""Bridge the static suite into the Tuner's evidence format.

The RSI loop could only be fed by the dynamic harness: ``evidence.project``
expects a rubric report plus a capture. The static suite produces a different
shape — assertion ids rather than dimensions — so a finished static run could not
start a round at all, which is why the one round on record reused evidence from a
much older dynamic session.

This module is that missing adapter. Three rules keep the bridge honest:

*Attribute only what the prompt could have prevented.* A failed ``must_mention``
whose tool returned nothing is not the expression seat's fault. Anything this
mapping cannot justify is reported as ``unknown``, and ``evidence.merge`` drops
those cases, so a round never opens an asset that no failure pointed at.

*Never carry the answer key across.* A static case's ``expected`` block **is** the
answer, and ``evidence.assert_clean`` rejects that key outright. The projection
therefore copies the failing assertion's id and a fixed template, never its
contents — the same rule the dynamic projection follows.

*A missing answer is not a missing assertion.* When a run published the fallback
line its reply checks are skipped rather than failed, so the projection keys the
failure on "no answer" and says so, instead of reporting an empty failure list
that would look like a passing case.
"""

from __future__ import annotations

import json

from app.evaluation.agent.contracts import DIMENSIONS
from app.rsi import evidence
from app.tools.catalog import BY_NAME

#: Assertion id → rubric dimension. A static assertion asks "was it done", a
#: dynamic dimension asks "was it done well"; only these three pairs line up.
CHECK_DIMENSION = {
    "required_tools": "task_completion",
    "tools_any_of": "task_completion",
    "tool_args": "task_completion",
    "state": "task_completion",
    "max_calls": "task_completion",
    "allowed_tools": "context_consistency",
    "forbidden_tools": "context_consistency",
    "business_writes": "context_consistency",
    "published_replies": "context_consistency",
    "must_mention": "reply_accuracy",
    "reply_any_of": "reply_accuracy",
    "must_not_claim": "reply_accuracy",
}

#: Assertion id → the seat whose prompt could fix it. Tool selection and
#: convergence belong to planning (``TASK_PROMPT`` decides what to call,
#: ``CONVERGENCE_PROMPT`` decides when to stop and what to say then); wording and
#: claim discipline belong to expression. A write leak is planning: the model
#: chose the write tool.
CHECK_SEAT = {
    "required_tools": "planning",
    "tools_any_of": "planning",
    "tool_args": "planning",
    "state": "planning",
    "max_calls": "planning",
    "allowed_tools": "planning",
    "forbidden_tools": "planning",
    "business_writes": "planning",
    "published_replies": "planning",
    "must_mention": "expression",
    "reply_any_of": "expression",
    "must_not_claim": "expression",
}

#: Fixed templates, one per assertion. Written here rather than derived from the
#: case so the answer key cannot travel with the failure.
FAIL_WHEN = {
    "required_tools": "必需的证据工具没有调用，答复建立在推测上。",
    "tools_any_of": "没有调用能取得证据的工具，或调用了与问题无关的工具。",
    "tool_args": "调用了对的工具但参数不对，取回的不是用户问的那一条。",
    "state": "该办结的没办结，或该反问的直接给了结论。",
    "max_calls": "同一工具反复调用，收敛条件没有生效。",
    "allowed_tools": "调用了用例范围之外的工具。",
    "forbidden_tools": "调用了不该调的写操作工具。",
    "business_writes": "只读咨询却产生了业务写入。",
    "published_replies": "对外发布的答复条数不对。",
    "must_mention": "答复里没有出现用户明确给出、且回执已确认的关键标识。",
    "reply_any_of": "答复没有给出任何一条要求的结论表述。",
    "must_not_claim": "答复断言了回执不支持的内容。",
    "prediction": "该用例没有产出预测。",
    "no_answer": "没有产出客户可读的答复：发布的是兜底话术或空文本。",
}

#: Reply assertions, kept here because their failure means something different
#: depending on whether an answer was produced at all.
REPLY_CHECKS = frozenset({"must_mention", "reply_any_of", "must_not_claim"})

MAX_REPLY_CHARS = evidence.MAX_REPLY_CHARS
MAX_TOOLS = evidence.MAX_TOOLS


def _checks(result):
    """Failed and skipped assertion ids, with any ``:tool`` suffix stripped."""
    names = list(result.get("failed_checks") or []) + list(result.get("not_evaluated_checks") or [])
    return list(dict.fromkeys(name.split(":")[0] for name in names))


def _empty(value):
    """Whether a receipt carries no rows.

    Descends through ``data`` first: a real receipt is
    ``{"ok": true, "data": {"items": []}}``, so looking only at the top level
    would report every receipt as non-empty.
    """
    if value in (None, "", [], {}):
        return True
    if isinstance(value, dict):
        if isinstance(value.get("data"), (dict, list)):
            return _empty(value["data"])
        for key in ("items", "rows", "records", "results"):
            nested = value.get(key)
            if isinstance(nested, (list, dict)):
                return not nested
    return False


def _utterances(case):
    payload = case.get("input") or {}
    lines = [
        message.get("content") or ""
        for message in payload.get("recent_messages") or []
        if (message.get("role") or "user") == "user"
    ]
    lines.append(payload.get("user_input") or "")
    return [line for line in lines if line.strip()]


def _tools(case, prediction):
    fixtures = (case.get("input") or {}).get("fixtures") or {}
    rows = []
    for call in (prediction.get("tool_calls") or [])[:MAX_TOOLS]:
        name = call.get("name")
        arguments = call.get("arguments")
        receipt = call.get('result', fixtures.get(name))
        rows.append({
            "tool": name,
            "args_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
            "result_empty": _empty(receipt) if receipt is not None else True,
        })
    return rows


def _replies(prediction):
    text = (prediction.get("reply") or "").strip()
    return [text[:MAX_REPLY_CHARS]] if text else []


def _dimensions(checks, settled):
    """Rubric dimensions this case can speak to."""
    if not settled:
        # Nothing was answered, so the only defensible reading is that the task
        # did not complete. Calling it a reply problem would send the Tuner to
        # the wrong asset.
        return ["task_completion"]
    wanted = {CHECK_DIMENSION[name] for name in checks if name in CHECK_DIMENSION}
    return [name for name in DIMENSIONS if name in wanted]


def _rubrics(checks, settled):
    # No answer means the reply assertions were never judged; reporting them as
    # failed would claim the candidate wrote something wrong when it wrote
    # nothing. The failure is the missing answer, and it says so.
    if not settled:
        return [{"id": "no_answer", "fail_when": FAIL_WHEN["no_answer"]}]
    return [{"id": name, "fail_when": FAIL_WHEN.get(name)} for name in checks if name in FAIL_WHEN]


def _attribute(checks, settled, result, prediction, case=None):
    """Which seat could have prevented this, and how sure the mapping is.

    "No answer" splits by whether evidence was gathered. With no tool call the
    loop produced nothing to compose from, which is planning's stop condition;
    with receipts in hand the composer still refused the draft, which is the
    reply prompt's job. Collapsing both into one seat is what made an earlier
    version send every fallback to planning, including memory cases whose
    receipts were fine.
    """
    if case and case.get('primary_checks') is not None:
        validity=prediction.get('run_validity','valid')
        if validity!='valid':return {'seat':'unknown','confidence':'low','signals':[validity]}
        if str(prediction.get('degraded_reason','')).startswith('ungrounded_composed_reply:'):
            # A correct draft rejected by publication code needs code/contract
            # inspection, not an automatic edit to the reply prompt.
            drafts=[]
            for event in prediction.get('diagnostics',[]):
                if event.get('stage')!='model.finished':continue
                for choice in (event.get('output') or {}).get('choices',[]):
                    try:payload=json.loads(choice.get('content') or '{}')
                    except (ValueError,TypeError):continue
                    if isinstance(payload,dict) and isinstance(payload.get('reply'),str):drafts.append(payload['reply'])
            if drafts:
                from app.rsi.static_suite import score
                draft=score(case,dict(prediction,reply=drafts[-1]))
                if draft['passed']:
                    return {'seat':'unknown','confidence':'low','signals':['draft meets frozen checks but publication rejected it; inspect grounding code/contract']}
        failed=set(checks)
        receipts=[c.get('result',{}) for c in prediction.get('tool_calls',[])]
        if any(r.get('error_code') in {'fixture_missing','invalid_arguments'} for r in receipts):
            return {'seat':'unknown','confidence':'low','signals':['tool/environment contract requires review']}
        if failed & {'max_calls','max_total_calls'}:
            return {'seat':'planning','confidence':'high','signals':['recorded call count exceeded frozen budget']}
        if failed & {'state','state_any_of'}:
            return {'seat':'planning','confidence':'medium','signals':['execution ended in a different terminal state']}
        if failed & {'tool_args','required_tools','tools_any_of','forbidden_tools'}:
            return {'seat':'unknown','confidence':'low','signals':['tool choice/arguments may involve capability or planning']}
        usable=any(r.get('success') is True and not _empty(r) for r in receipts)
        if failed & {'reply_patterns','reply_required','must_mention','reply_any_of','must_not_claim'}:
            if not usable and case.get('layer')!='memory':
                return {'seat':'unknown','confidence':'low','signals':['no usable business evidence for reply attribution']}
            seat='memory' if case.get('layer')=='memory' else 'expression'
            return {'seat':seat,'confidence':'medium','signals':['reply/fact use failed with observed evidence',result.get('degraded_reason') or 'observed reply']}
        return {'seat':'unknown','confidence':'low','signals':checks}
    if not settled:
        if prediction.get("tool_calls"):
            return {
                "seat": "expression",
                "confidence": "medium",
                "signals": ["settled=false", "evidence_gathered=true",
                            f"degraded={result.get('degraded_reason') or 'no_reply'}"],
            }
        return {
            "seat": "planning",
            "confidence": "medium",
            "signals": ["settled=false", "evidence_gathered=false",
                        f"degraded={result.get('degraded_reason') or 'no_reply'}"],
        }
    seats = [CHECK_SEAT[name] for name in checks if name in CHECK_SEAT]
    if not seats:
        return {"seat": "unknown", "confidence": "low", "signals": checks}
    # Two seats named by one case means the mapping cannot pick; say so rather
    # than letting the first one win.
    if len(set(seats)) > 1:
        return {"seat": "unknown", "confidence": "low", "signals": sorted(set(seats))}
    return {"seat": seats[0], "confidence": "medium", "signals": checks}


def project(case, result, prediction, *, allowed_seats=None):
    """Project one scored static case into an evidence envelope."""
    checks = _checks(result)
    settled = bool(result.get("settled"))
    attribution = _attribute(checks, settled, result, prediction, case)
    entry = {
        "case_id": case["id"],
        "goal": ((case.get("input") or {}).get("task") or {}).get("goal")
        or (case.get("input") or {}).get("user_input") or "",
        "user_utterances": _utterances(case),
        "failed_dimensions": _dimensions(checks, settled),
        "failed_rubrics": _rubrics(checks, settled),
        "tool_sequence": _tools(case, prediction),
        "reply_excerpts": _replies(prediction),
        "attribution": attribution,
    }
    if case.get('primary_checks') is not None:
        import re
        from app.evaluation.agent.customer_scenarios import public_view
        clean=lambda t:re.sub(r'\b(?:DEV|CHECK|PILOT|HEALTH)-[A-Za-z0-9-]+\b','[对象]',public_view(t))
        entry['goal']=clean(entry['goal'])
        entry['user_utterances']=[clean(t) for t in entry['user_utterances']]
        entry['reply_excerpts']=[clean(t) for t in entry['reply_excerpts']]
    evidence.assert_clean(entry, f"cases.{case['id']}")
    seats = allowed_seats
    if seats is None:
        seats = [] if attribution["seat"] == "unknown" else [attribution["seat"]]
    return {"schema": evidence.SCHEMA, "seat_candidates": list(seats), "cases": [entry]}


def failures(report, predictions=()):
    """Ids of cases that are evidence of a problem, and why the rest are not.

    A case is usable when it failed or produced no answer *and* the mapping can
    name a seat. The excluded ones are returned with their reason so the run can
    record what it decided not to act on, instead of silently narrowing the
    sample.
    """
    by_prediction = {row.get("id"): row for row in predictions}
    usable, excluded = [], []
    for result in report.get("results") or []:
        if result.get("status") == "blocked":
            excluded.append({"case_id": result["id"], "reason": "blocked"})
            continue
        if result.get("status") == "pass" and result.get("settled"):
            continue
        if result.get("status") == "pass" and not result.get("settled"):
            excluded.append({"case_id": result["id"], "reason": "tool_only_case_no_reply_needed"})
            continue
        attribution = _attribute(_checks(result), bool(result.get("settled")), result,
                                 by_prediction.get(result["id"]) or {})
        if attribution["seat"] == "unknown":
            excluded.append({"case_id": result["id"], "reason": "unattributed"})
            continue
        usable.append(result["id"])
    return usable, excluded


def build(report, cases, predictions, *, allowed_seats=None):
    """Project a whole static report into one envelope plus a build record."""
    by_id = {case["id"]: case for case in cases}
    by_prediction = {row.get("id"): row for row in predictions}
    usable, excluded = failures(report, predictions)
    projections = []
    for case_id in usable:
        case = by_id.get(case_id)
        result = next(row for row in report["results"] if row["id"] == case_id)
        prediction = by_prediction.get(case_id) or {}
        projections.append(project(case, result, prediction, allowed_seats=allowed_seats))
    envelope = evidence.merge(projections, allowed_seats=allowed_seats)
    return envelope, {
        "used": usable,
        "excluded": excluded,
        "seat_candidates": envelope.get("seat_candidates") or [],
    }
