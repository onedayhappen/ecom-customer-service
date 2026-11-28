# 文件说明：把执行与评分结果投影成不含答案的调优证据。
"""Project a finished case into the only input the Tuner may see.

The projection is a whitelist, never a filter: every field is copied explicitly,
so a new field in the capture or the report cannot leak by accident. Two
properties matter more than completeness.

*Answer leakage.* ``build_suite`` concatenates ``criterion`` with ``ground_truth``
for the ``task_completion`` dimension, so any projection of ``criterion`` is a
direct answer leak. Nothing here reads it. ``fail_when`` is safe because it is a
fixed template shared by every case of that dimension.

*Cross-case leakage.* Only the current case and its own capture are read, and the
case id never appears in the payload beyond ``case_id``.

A last-line 8-gram overlap check against the case's own ``ground_truth`` fails the
projection outright, because a silent leak would poison every later round.
"""

from __future__ import annotations

import json
import re
from datetime import date

from app.evaluation.agent.contracts import DIMENSIONS
from app.evaluation.agent.customer_scenarios import build_suite, public_view
from app.rsi.attribute import failed_dimensions, reply_text
from app.rsi.registry import SEATS

SCHEMA = "ecom.rsi.evidence/v1"
NGRAM = 8
MAX_LEAK_HITS = 3
MAX_TOOLS = 40
MAX_REPLIES = 6
MAX_REPLY_CHARS = 400
REDACTION = "[已脱敏]"

#: Keys that must never appear anywhere in the projected document.
FORBIDDEN_KEYS = frozenset(
    {"ground_truth", "criterion", "pass_when", "partial_when", "expected", "status", "passed", "rubric_score"}
)


class EvidenceLeak(ValueError):
    """Raised when a projection still shares long runs with the answer key."""

    def __init__(self, case_id, hits):
        super().__init__("evidence_leak")
        self.case_id = case_id
        self.hits = hits


def _seq(row):
    value = row.get("_seq")
    return value if isinstance(value, int) else 0


def _observations(capture):
    return capture.get("observations") or {}


def _result(report):
    results = report.get("results") or []
    if not results:
        raise ValueError("report_missing_results")
    return results[0]


def _normalize(text):
    return re.sub(r"\s+", "", text or "")


def _ngrams(text):
    compact = _normalize(text)
    return {compact[i : i + NGRAM] for i in range(len(compact) - NGRAM + 1)}


def leak_hits(payload, ground_truth):
    """Number of distinct 8-gram runs shared with the answer key."""
    return len(_ngrams(json.dumps(payload, ensure_ascii=False)) & _ngrams(ground_truth))


def _compact(text):
    """Normalized characters plus the raw index each one came from."""
    chars, index = [], []
    for position, char in enumerate(text):
        if char.isspace():
            continue
        chars.append(char)
        index.append(position)
    return "".join(chars), index


def redact(text, ground_truth):
    """Blank out the runs of ``text`` that also occur in the answer key.

    A real reply can legitimately repeat a fact from the answer ("left the hub on
    Oct 24"): the agent read it from a tool receipt. Dropping the whole excerpt
    would hide the behaviour being diagnosed, so only the shared runs are
    replaced. The rest of the sentence still shows whether the agent answered,
    hedged, or asked again.

    The comparison has to happen in normalized coordinates. ``_ngrams`` strips
    whitespace from the whole answer key before slicing, so sliding a window over
    the raw reply and normalizing that window compares an 8-character gram against
    runs that normalization has already shortened — the two never meet, and
    redaction silently does nothing on any reply containing a space. Spans are
    therefore located on the compacted text and mapped back to raw offsets.
    """
    blocked = _ngrams(ground_truth)
    if not text or not blocked:
        return text
    compact, index = _compact(text)
    spans = []
    for start in range(len(compact) - NGRAM + 1):
        if compact[start : start + NGRAM] in blocked:
            spans.append((index[start], index[start + NGRAM - 1] + 1))
    if not spans:
        return text
    merged = []
    for start, end in sorted(spans):
        if not merged:
            merged.append([start, end])
            continue
        previous = merged[-1]
        # A run split only by spaces is still one run: merging keeps the
        # replacement from shredding a single fact into several markers.
        if start <= previous[1] or not text[previous[1] : start].strip():
            previous[1] = max(previous[1], end)
        else:
            merged.append([start, end])
    out, cursor = [], 0
    for start, end in merged:
        out.append(text[cursor:start])
        out.append(REDACTION)
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def assert_clean(node, path="evidence"):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden_field:{path}.{key}")
            assert_clean(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            assert_clean(value, f"{path}[{index}]")


def _fail_when(case):
    """Fixed rubric template per dimension, read from the suite builder."""
    scenario = build_suite(case, date.today().isoformat()).scenarios[0]
    return {name: getattr(scenario.expected, name).rubrics[0].fail_when for name in DIMENSIONS}


def _goal(case):
    return "\n".join(phase.get("goal", "") for phase in case.get("phases") or [] if phase.get("goal"))


def _utterances(capture, ground_truth=""):
    rows = [
        row
        for row in _observations(capture).get("events") or []
        if row.get("kind") in {"user_step", "user_followup"} and (row.get("text") or "").strip()
    ]
    rows.sort(key=_seq)
    return [redact(public_view(row["text"]), ground_truth) for row in rows]


def _is_empty(result):
    if result in (None, "", [], {}):
        return True
    if isinstance(result, dict):
        for key in ("items", "rows", "records", "results", "data"):
            value = result.get(key)
            if isinstance(value, list):
                return not value
            if isinstance(value, dict):
                return not value
    return False


def _tool_sequence(capture):
    rows = sorted(_observations(capture).get("tool_calls") or [], key=_seq)
    sequence = []
    for row in rows[:MAX_TOOLS]:
        arguments = row.get("arguments")
        sequence.append(
            {
                "tool": row.get("tool"),
                "args_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
                "result_empty": _is_empty(row.get("result")) if "result" in row else bool(row.get("error")),
            }
        )
    return sequence


def _reply_excerpts(capture, ground_truth=""):
    rows = sorted(
        (row for row in _observations(capture).get("replies") or [] if reply_text(row).strip()),
        key=_seq,
    )
    return [
        redact(public_view(reply_text(row)), ground_truth)[:MAX_REPLY_CHARS]
        for row in rows[:MAX_REPLIES]
    ]


def _failed_rubrics(failed, fail_when):
    """Which standards failed, and what failing means — never why the judge said so.

    The judge's rationale is written by quoting the trajectory, so it carries
    order amounts, statuses and dates verbatim. Redacting it against
    ``ground_truth`` only catches the subset that happens to overlap the answer
    key; the rest still walks business facts straight into the Tuner's context,
    which §6.6 forbids. The rationale stays in ``report.json`` for the human.
    """
    return [{"id": name, "fail_when": fail_when.get(name)} for name in failed]


def _envelope(allowed_seats, cases):
    return {"schema": SCHEMA, "seat_candidates": list(allowed_seats), "cases": cases}


def project(case, report, capture, *, allowed_seats, attribution=None):
    """Return a :ref:`5.4` evidence envelope holding this single case."""
    result = _result(report)
    if capture.get("started") is not True:
        raise ValueError("capture_not_started")

    failed = failed_dimensions(result)
    if attribution is not None and attribution.get("case_id") != case.get("id"):
        raise ValueError("attribution_case_mismatch")

    ground_truth = case.get("ground_truth") or ""
    entry = {
        "case_id": case.get("id"),
        "goal": _goal(case),
        "user_utterances": _utterances(capture, ground_truth),
        "failed_dimensions": failed,
        "failed_rubrics": _failed_rubrics(failed, _fail_when(case)),
        "tool_sequence": _tool_sequence(capture),
        "reply_excerpts": _reply_excerpts(capture, ground_truth),
    }
    if attribution is not None:
        entry["attribution"] = {
            "seat": attribution.get("seat"),
            "confidence": attribution.get("confidence"),
            "signals": attribution.get("signals") or [],
        }

    assert_clean(entry, f"cases.{case.get('id')}")
    hits = leak_hits(entry, ground_truth)
    if hits > MAX_LEAK_HITS:
        raise EvidenceLeak(case.get("id"), hits)

    return _envelope(allowed_seats, [entry])


def merge(projections, *, allowed_seats=None):
    """Combine single-case projections into one envelope for the Tuner.

    ``seat_candidates`` is narrowed to the seats that actually received a
    non-unknown attribution, in canonical seat order, so a round never opens an
    asset that no failure pointed at.
    """
    cases = []
    for projection in projections:
        if projection.get("schema") != SCHEMA:
            raise ValueError("evidence_schema_mismatch")
        cases.extend(projection.get("cases") or [])

    ids = [entry.get("case_id") for entry in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("evidence_duplicate_case")

    allowed = list(allowed_seats) if allowed_seats is not None else list(
        dict.fromkeys(seat for projection in projections for seat in projection.get("seat_candidates") or [])
    )
    attributed = {
        (entry.get("attribution") or {}).get("seat")
        for entry in cases
        if (entry.get("attribution") or {}).get("seat") not in (None, "unknown")
    }
    candidates = [seat for seat in SEATS if seat in attributed and seat in allowed]
    return _envelope(candidates, cases)
