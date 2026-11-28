# 文件说明：按 RSI 候选包覆盖读取提示词与工具描述文本，缺失时回退内置值。
"""Resolve RSI package overrides for prompt and tool-description text.

A package is a directory of ``<module>.<ATTR>.txt`` files. When
``RSI_PACKAGE_ROOT`` is unset or a file is missing, the built-in default is
returned unchanged.

Nothing is cached here. A single process must keep one package for its whole
lifetime: ``app.tools.registry.TOOL_DEFINITIONS`` is built once at import time,
so comparing two packages requires two separate processes. ``run_isolated``
already runs each attempt in a child process, which satisfies this.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_VAR = "RSI_PACKAGE_ROOT"


def package_root() -> Path | None:
    """Return the configured package directory, or ``None`` when unset or empty."""
    value = os.environ.get(ENV_VAR, "")
    return Path(value) if value else None


def resolve(module: str, attr: str, default: str) -> str:
    """Return the override text for ``module.attr``, else ``default``.

    A missing package directory or asset file falls back to ``default``. A file
    that exists but cannot be read raises ``RuntimeError`` rather than falling
    back, so a broken package is never silently mistaken for the built-in text.
    """
    root = package_root()
    if root is None:
        return default
    path = root / f"{module}.{attr}.txt"
    if not path.is_file():
        return default
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise RuntimeError(f"无法读取 RSI 资产：{path}") from error


def asset_name(module: str, attr: str) -> str:
    """Return the canonical asset identifier used by packages and allowlists."""
    return f"{module}.{attr}"
