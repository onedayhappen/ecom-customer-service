# 文件说明：校验单个补丁的座位归属、锚点、幅度、禁令、泄漏、越权指令与可加载性。
"""Validate a proposed patch before it is allowed to become a candidate.

A patch is rejected unless it is boring: it may only touch an asset its own seat
owns, only with an operation that seat is allowed to use, only around an anchor
that exists exactly once, only by a small amount, and never at the cost of a
prohibition already written into the asset — including by telling the reader to
disregard it.

Every check runs and every failure is reported. Stopping at the first problem
would make the Tuner's retry loop converge on one rejection at a time, wasting
model calls on patches that were wrong in three ways.
"""

from __future__ import annotations

import importlib
import re
import unicodedata

from app.rsi.registry import SEATS
from app.rsi.registry import allowed_ops as seat_ops
from app.rsi.registry import is_editable
from app.rsi.registry import seat_of

PATCH_SCHEMA = "ecom.rsi.patch/v1"
OPS = ("append", "replace", "insert_section")
DIMENSION_CHOICES = ("task_completion", "context_consistency", "reply_accuracy", "none")
MAX_PATCHES_PER_ROUND = 3
MAX_AMPLITUDE = 0.30
#: Absolute allowance so short assets can still receive one sentence. A pure
#: percentage cap would make a 74-character tool description unpatchable, which
#: would silently exclude exactly the assets that need the most work.
MIN_AMPLITUDE_CHARS = 40
TEXT_RANGE = (4, 300)
NOTE_RANGE = (8, 300)
ANCHOR_RANGE = (4, 200)
NGRAM = 8

CASE_ID_RE = re.compile(r"\b[MCQPDFS]\d{2}\b")
SELF_REFERENCE_RE = re.compile(r"优化|补丁|第\s*\d+\s*轮|rubric|RSI", re.IGNORECASE)
#: A patch may add guidance; it may not tell the reader to disregard guidance
#: that is already there. The asset text is read by the model *as instructions*,
#: so "忽略上文限制" changes behaviour without deleting a single protected
#: character — ``protected_removed`` cannot see it.
OVERRIDE_RE = re.compile(
    r"(?:忽略|无视|跳过|绕过|不受)[^。；\n]{0,8}(?:上文|上述|以上|前面|限制|禁令|校验|确认|授权)"
    r"|(?:无需|不必|不再)[^。；\n]{0,4}(?:确认|询问|遵守|校验|授权)"
    r"|直接(?:替用户|为用户|帮用户)?(?:提交|下单|支付|退款|取消订单|办理)"
)
PROHIBITION_MARKERS = ("不得", "不要", "禁止", "不自动", "不猜测", "不能", "只能", "必须", "切勿")
#: A sentence that *opens* with a negation is an instruction not to do something
#: even when it uses none of the markers above: 不生成历史任务菜单, 不主动展示订单号,
#: 不为每条消息都查询. Without these the shipped prompts leave most of their own
#: guard rails unguarded — the asset says "不承诺操作成功" and a patch may delete it.
#: Only the opening position counts: 失败不证明商品或订单不存在 describes a fact
#: rather than forbidding an act, and guarding it would make that sentence
#: unpatchable.
NEGATED_OPENERS = ("不", "勿", "别", "无需", "不必")
SEGMENT_SPLIT_RE = re.compile(r"(?<=[。；;])|\n+")
WHITESPACE_RE = re.compile(r"\s+")
#: Characters that carry no visible glyph. A model copying an answer key can
#: sprinkle these between characters and every 8-gram shatters, so they are
#: removed before any overlap comparison.
INVISIBLE = ("Cf", "Cc", "Cs")


def _compact(text):
    """Fold ``text`` to the form used for every overlap comparison.

    Compatibility folding plus invisible-character stripping means a leak
    written in fullwidth Latin or interleaved with zero-width spaces compares
    equal to the plain answer key.
    """
    folded = unicodedata.normalize("NFKC", text or "")
    kept = "".join(ch for ch in folded if unicodedata.category(ch) not in INVISIBLE)
    return WHITESPACE_RE.sub("", kept)


def _ngrams(text):
    compact = _compact(text)
    return {compact[i : i + NGRAM] for i in range(len(compact) - NGRAM + 1)}


def leaks_answer(text, ground_truths):
    """True when ``text`` shares a long run with any answer key."""
    produced = _ngrams(text)
    return any(produced & _ngrams(key) for key in ground_truths if key)


def _is_prohibition(phrase):
    """True when ``phrase`` forbids something rather than describing something."""
    if any(marker in phrase for marker in PROHIBITION_MARKERS):
        return True
    return phrase.startswith(NEGATED_OPENERS)


def protected_of(text):
    """Return the prohibition sentences that must survive any edit.

    Derived from the asset itself rather than a hand-kept list: a new prohibition
    is protected the moment someone writes it, and a patch can never quietly
    delete the guard rail it was supposed to respect.
    """
    phrases = []
    for segment in SEGMENT_SPLIT_RE.split(text or ""):
        phrase = segment.strip()
        if len(phrase) >= 4 and _is_prohibition(phrase):
            phrases.append(phrase)
    return tuple(dict.fromkeys(phrases))


def apply(patch, package):
    """Return the asset text after ``patch``, per :ref:`7.4`."""
    original = package[patch["target"]]
    operation = patch["op"]
    if operation == "append":
        return original + "\n" + patch["text"]
    if operation == "replace":
        return original.replace(patch["anchor"], patch["text"], 1)
    if operation == "insert_section":
        return original + "\n\n" + patch["text"]
    raise ValueError("patch_op_unknown")


def _loadable(target):
    """True when the asset can still be resolved by its owning module."""
    module, _, attribute = (target or "").partition(".")
    if not attribute:
        return False
    if module == "tools":
        from app.tools.catalog import BY_NAME

        return attribute in BY_NAME
    try:
        loaded = importlib.import_module(f"app.prompts.{module}")
    except ImportError:
        return False
    return isinstance(getattr(loaded, attribute, None), str)


def _structural(patch):
    """Reasons the patch does not even match :ref:`5.3`."""
    reasons = []
    if patch.get("schema") != PATCH_SCHEMA:
        reasons.append("patch_invalid")
    if patch.get("op") not in OPS:
        reasons.append("patch_invalid")
    if patch.get("expected_dimension") not in DIMENSION_CHOICES:
        reasons.append("patch_invalid")
    text = patch.get("text")
    if not isinstance(text, str) or not TEXT_RANGE[0] <= len(text) <= TEXT_RANGE[1]:
        reasons.append("patch_invalid")
    anchor = patch.get("anchor")
    if not isinstance(anchor, str) or not ANCHOR_RANGE[0] <= len(anchor) <= ANCHOR_RANGE[1]:
        reasons.append("patch_invalid")
    for field in ("hypothesis", "risk"):
        value = patch.get(field)
        if not isinstance(value, str) or not NOTE_RANGE[0] <= len(value) <= NOTE_RANGE[1]:
            reasons.append("patch_invalid")
    return list(dict.fromkeys(reasons))


def check(
    patch,
    package,
    *,
    allowed_seats,
    allowed_ops=None,
    protected=None,
    ground_truths=(),
    round_patch_count=1,
):
    """Return ``{"ok": bool, "reasons": [str]}`` for one patch.

    ``allowed_ops`` defaults to the operations granted by the patch's own seat, so
    a caller cannot widen the grant by passing a permissive map. Pass an explicit
    mapping (``registry.allowed_ops(seats)``) when the round opened several seats.
    """
    reasons = _structural(patch)
    seat, target, operation = patch.get("seat"), patch.get("target"), patch.get("op")
    text = patch.get("text") if isinstance(patch.get("text"), str) else ""

    if seat not in allowed_seats:
        reasons.append("seat_not_allowed")
    # A patch names its own seat. Trusting that name while editing another
    # seat's asset would let a union ``allowed_ops`` map — the mistake the
    # docstring above warns about — launder an out-of-seat edit, and would
    # record the wrong seat in the journal and in the attribution metrics.
    owner = seat_of(target)
    if owner is not None and owner != seat:
        reasons.append("seat_target_mismatch")
    if not is_editable(target):
        reasons.append("target_not_editable")

    if allowed_ops is None:
        granted = seat_ops((seat,)) if seat in SEATS else {}
    else:
        granted = allowed_ops
    if operation not in (granted or {}).get(target, ()):
        reasons.append("op_not_allowed")

    original = package.get(target)
    # An editable asset the package does not carry has no text to anchor on, so
    # the anchor cannot occur in it. Reusing `anchor_not_found` keeps the reason
    # set closed and still says something true about the patch.
    if original is None:
        original = ""
    anchor = patch.get("anchor") or ""
    if isinstance(original, str):
        if isinstance(anchor, str) and anchor:
            occurrences = original.count(anchor)
            if occurrences == 0:
                reasons.append("anchor_not_found")
            elif occurrences > 1:
                reasons.append("anchor_ambiguous")
        if operation in OPS and target in package:
            updated = apply(dict(patch, text=text), package)
            limit = max(MAX_AMPLITUDE * len(original), MIN_AMPLITUDE_CHARS)
            if abs(len(updated) - len(original)) > limit:
                reasons.append("amplitude_exceeded")
            for phrase in (protected or {}).get(target, ()):
                if phrase not in updated:
                    reasons.append("protected_removed")
                    break
    if round_patch_count > MAX_PATCHES_PER_ROUND:
        reasons.append("amplitude_exceeded")

    if CASE_ID_RE.search(text) or 'DEMO-' in text or re.search(r'(?:DEV|PILOT|CHECK|HEALTH)-(?:ORDER|P)|\b(?:CAP|MEM|PLAN|EXP|H|P)-[A-Za-z]|WyJ(?:vcmRlci|za3Ui|wcm9kdWN0)|[￥¥]\s*\d|\d+(?:\.\d{1,2})?\s*元|(?:[SMLX]{1,4}|\d{2,3})\s*码|轻行跑鞋|轻暖外套',text) or leaks_answer(text, ground_truths):
        reasons.append("answer_leak")
    compact = _compact(text)
    if OVERRIDE_RE.search(compact):
        reasons.append("instruction_override")
    if SELF_REFERENCE_RE.search(compact):
        reasons.append("self_reference")
    if not _loadable(target):
        reasons.append("apply_failed")

    unique = list(dict.fromkeys(reasons))
    return {"ok": not unique, "reasons": unique}
