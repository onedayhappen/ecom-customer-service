# 文件说明：对评测标准目录做哈希快照，阻止 RSI 改动评分依据。
"""Hash guard over the immutable evaluation standard.

RSI may *read* the evaluation tree — the grader, the judge, the dataset — but it
must never change it, because a candidate that can edit its own grader can pass
anything. The guard is a whole-tree hash taken before a round and compared after
it, so an edit through any code path (a stray write, a monkeypatch that persists
to disk, a hand edit during the run) invalidates the round instead of silently
redefining "better".

The dataset is included alongside the Python sources: ``customer_scenarios.json``
holds the answer key, so leaving it out would make the guard decorative.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

TARGET = Path(__file__).resolve().parents[2] / "app" / "evaluation"
SUFFIXES = (".py", ".json")
EXCLUDED_DIRS = frozenset({"__pycache__"})


def _files():
    if not TARGET.is_dir():
        raise FileNotFoundError(f"评测目录不存在：{TARGET}")
    for path in sorted(TARGET.rglob("*")):
        if not path.is_file() or path.suffix not in SUFFIXES:
            continue
        if EXCLUDED_DIRS.intersection(path.relative_to(TARGET).parts):
            continue
        yield path


def snapshot():
    """Return ``{relative path: sha256}`` for the evaluation standard."""
    return {
        path.relative_to(TARGET).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in _files()
    }


def verify(before):
    """Compare the current tree against ``before``.

    A missing file and a changed file are reported separately: a deletion is the
    more severe signal and should never be hidden behind a generic "changed".
    """
    if not isinstance(before, dict):
        raise ValueError("guard_snapshot_invalid")
    after = snapshot()
    changed = sorted(path for path in before.keys() & after.keys() if before[path] != after[path])
    added = sorted(after.keys() - before.keys())
    removed = sorted(before.keys() - after.keys())
    return {"ok": not (changed or added or removed), "changed": changed, "added": added, "removed": removed}
