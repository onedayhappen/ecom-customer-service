# 文件说明：声明 RSI 可编辑资产、座位归属与允许的补丁操作。
"""Editable-asset allowlist and seat mapping for RSI.

An asset is a single text unit that a candidate package may override. Assets are
grouped by seat so that a candidate can be attributed to one policy module and
validated against that seat's allowed operations.

Structural assets (``association.*``, ``query_rewrite.*``) support overrides at
the loader level but are deliberately absent here: they affect every downstream
stage and require a separate experiment before being opened.
"""

from __future__ import annotations

from app.tools.catalog import TOOLS

SEATS = ("memory", "planning", "capability", "action", "expression")

# Assets each seat owns. Order is stable so packages and reports are comparable.
SEAT_ASSETS: dict[str, tuple[str, ...]] = {
    "capability": tuple(f"tools.{tool.name}" for tool in TOOLS),
    "memory": (
        "context.SUMMARY_NOTE",
        "context.RECALL_NOTE",
        "context.TASK_STATE_NOTE",
        "context.MEMORY_NOTE",
        "context.HISTORICAL_MEMORY_NOTE",
        "context.TASK_CONTEXT_NOTE",
        "context.PROGRESS_NOTE",
    ),
    "planning": (
        "execution.TASK_PROMPT",
        "execution.CONVERGENCE_PROMPT",
    ),
    "expression": (
        "reply_style.CUSTOMER_REPLY_STYLE",
        "natural_reply.NATURAL_REPLY_PROMPT",
    ),
    # Action stays closed: any wording drift here can turn a clarification into a
    # committed business operation.
    "action": (),
}

# Operations each seat may use. Capability is append-only for the first phase so
# existing prohibitions ("不猜测", "不自动选择订单") cannot be weakened.
SEAT_OPS: dict[str, tuple[str, ...]] = {
    "capability": ("append",),
    "memory": ("replace", "append"),
    "planning": ("replace",),
    "expression": ("replace",),
    "action": (),
}

_ASSET_TO_SEAT = {
    asset: seat for seat, assets in SEAT_ASSETS.items() for asset in assets
}


def seat_of(target: str) -> str | None:
    """Return the seat owning ``target``, or ``None`` when not editable."""
    return _ASSET_TO_SEAT.get(target)


def is_editable(target: str) -> bool:
    return target in _ASSET_TO_SEAT


def allowed_assets(seats: tuple[str, ...] | list[str]) -> frozenset[str]:
    """Return every asset editable by the given seats."""
    unknown = set(seats) - set(SEATS)
    if unknown:
        raise ValueError(f"未知座位：{','.join(sorted(unknown))}")
    return frozenset(asset for seat in seats for asset in SEAT_ASSETS[seat])


def allowed_ops(seats: tuple[str, ...] | list[str]) -> dict[str, tuple[str, ...]]:
    """Return ``{asset: allowed operations}`` for the given seats."""
    return {asset: SEAT_OPS[seat] for seat in seats for asset in SEAT_ASSETS[seat]}


def opens_nothing(seats: tuple[str, ...] | list[str]) -> bool:
    """True when the selection grants no editable asset at all."""
    return not allowed_assets(seats)
