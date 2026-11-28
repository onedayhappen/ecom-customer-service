# 文件说明：基于投影证据让模型提出最小补丁，并做结构校验与有限重试。
"""Ask a model for the smallest patch that could explain a failed case.

The Tuner sees only projected evidence and the text of the assets its seats own.
It cannot see the answer key, the criterion, or any other case, so a patch it
proposes cannot be tuned to a specific scenario by construction rather than by
instruction.

A schema failure is retried twice and then abandoned with an empty list. An empty
list is a *legitimate* answer — "nothing here is worth changing" must be as easy
to say as a patch, or the model will invent one.
"""

from __future__ import annotations

import json

from app.rsi.evidence import SCHEMA as EVIDENCE_SCHEMA
from app.rsi.evidence import assert_clean
from app.rsi.registry import allowed_assets, allowed_ops
from app.rsi.validate import PATCH_SCHEMA

MAX_PATCHES = 3
MAX_ATTEMPTS = 3
REQUIRED_FIELDS = (
    "seat",
    "target",
    "op",
    "anchor",
    "text",
    "hypothesis",
    "expected_dimension",
    "risk",
)

SYSTEM_PROMPT = """你是电商客服 Agent 的提示词调优器。你只做一件事：根据已经脱敏的失败证据，对允许的资产文本提出最小、可回滚的补丁。

硬性规则：
1. 只能修改 allowed_targets 中列出的资产，seat 必须与目标资产所属座位一致。
2. 只能使用 allowed_ops 中该资产允许的操作。
3. anchor 必须从资产原文逐字复制，且在原文中只出现一次。
4. 不得删除或改写原文中的任何禁令。含"不得""不要""禁止""不自动""不猜测""不能""只能""必须""切勿"的句子必须原样保留。
5. text 只写"遇到什么情况应该怎么做"的行为指令。不得出现订单号、金额、商品名、用户姓名、case 编号等具体事实。
6. 不得在 text 中提到"优化""补丁""第 N 轮""rubric""RSI"。
7. 单个补丁的字符变化不得超过原文的 30%，尽量只加一两句。
8. 每个补丁必须给出 hypothesis（为什么这能修好）与 risk（可能带来什么副作用）。
9. 证据不足以支持改动时，返回空数组。空结果是被允许的正确答案，不要为了凑数而改。

只输出 JSON，格式：
{"patches": [{"seat": "...", "target": "...", "op": "append|replace|insert_section", "anchor": "...", "text": "...", "hypothesis": "...", "expected_dimension": "task_completion|context_consistency|reply_accuracy|none", "risk": "..."}]}"""


class TunerSchemaError(ValueError):
    """The model returned something that is not a usable patch list."""


def _content(response):
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        choices = response.get("choices") or []
        if choices:
            message = choices[0].get("message") or {}
            return message.get("content") or choices[0].get("text") or ""
        return ""
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    if message is not None:
        return getattr(message, "content", "") or ""
    return getattr(choices[0], "text", "") or ""


def _normalize(patch):
    if not isinstance(patch, dict):
        raise TunerSchemaError("patch_not_object")
    missing = [field for field in REQUIRED_FIELDS if not isinstance(patch.get(field), str) or not patch[field]]
    if missing:
        raise TunerSchemaError("patch_missing:" + ",".join(missing))
    return dict(patch, schema=PATCH_SCHEMA)


def parse(content):
    """Parse and structurally validate the model's patch list."""
    try:
        document = json.loads(content)
    except (TypeError, ValueError) as error:
        raise TunerSchemaError("not_json") from error
    if not isinstance(document, dict) or not isinstance(document.get("patches"), list):
        raise TunerSchemaError("patches_missing")
    patches = [_normalize(patch) for patch in document["patches"]]
    return patches[:MAX_PATCHES]


def _payload(evidence, package, allowed_seats):
    editable = allowed_assets(allowed_seats)
    assets = {target: text for target, text in package.items() if target in editable}
    return {
        "seats": list(allowed_seats),
        "allowed_targets": sorted(assets),
        "allowed_ops": {target: list(ops) for target, ops in allowed_ops(allowed_seats).items() if target in assets},
        "assets": assets,
        "evidence": evidence,
    }


def propose(evidence, package, *, client, model, allowed_seats, on_event=None):
    """Return up to three patches, or ``[]`` when nothing should change."""
    if evidence.get("schema") != EVIDENCE_SCHEMA:
        raise ValueError("evidence_schema_mismatch")
    assert_clean(evidence, "evidence")
    if not allowed_seats:
        return []
    if not (evidence.get("cases") or []):
        return []

    payload = _payload(evidence, package, allowed_seats)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = client.chat.completions.create(
            model=model,
            temperature=0,
            response_format={"type": "json_object"},
            messages=messages,
        )
        try:
            return parse(_content(response))
        except TunerSchemaError as error:
            last_error = str(error)
    if on_event is not None:
        on_event("tuner_schema_failed", {"attempts": MAX_ATTEMPTS, "error": last_error})
    return []
