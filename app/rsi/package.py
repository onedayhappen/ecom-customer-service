# 文件说明：候选包的读写、指纹与清单校验。
"""Read, write and fingerprint candidate asset packages.

A package is a flat directory of ``<module>.<ATTR>.txt`` files plus a manifest.
The flat layout is the contract the loader already speaks (``RSI_PACKAGE_ROOT``),
so nothing here needs to know how a prompt module is structured.

The digest is over *content only*, keyed by filename and sorted. Two packages
with the same text produce the same digest no matter when or in what order the
files were written, which is what makes "the baseline did not change" checkable.
"""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from pathlib import Path

from app.evaluation.agent.contracts import digest as json_digest
from app.rsi.registry import SEATS, is_editable, seat_of

SCHEMA = "ecom.rsi.package/v1"
SUFFIX = ".txt"


def content_digest(text):
    return json_digest(text)


def digest(assets):
    """Return the package digest for ``{target: text}``."""
    payload = {f"{target}{SUFFIX}": content_digest(text) for target, text in sorted(assets.items())}
    return json_digest(payload)


def filename(target):
    return f"{target}{SUFFIX}"


def current(seats):
    """Return the text in effect right now for every asset ``seats`` may edit.

    A candidate package is a full copy of its seats' assets, not a delta, so the
    patch validator always has the real text to anchor against. Without this a
    patch against an asset the package does not carry would have nothing to
    match and could only be rejected for the wrong reason.
    """
    from app.rsi.registry import allowed_assets

    assets = {}
    for target in sorted(allowed_assets(seats)):
        module, _, attribute = target.partition(".")
        if module == "tools":
            from app.tools.catalog import BY_NAME

            assets[target] = BY_NAME[attribute]._description
            continue
        loaded = importlib.import_module(f"app.prompts.{module}")
        assets[target] = getattr(loaded, attribute)
    return assets


def manifest(assets, *, seats, parent_digest=None, round_number=1):
    """Build the :ref:`5.1` manifest for ``{target: text}``."""
    entries = []
    for target in sorted(assets):
        seat = seat_of(target)
        if seat is None:
            raise ValueError(f"target_not_editable:{target}")
        entries.append({"seat": seat, "target": target, "file": filename(target)})
    declared = list(dict.fromkeys(seats))
    unknown = set(declared) - set(SEATS)
    if unknown:
        raise ValueError("seat_unknown:" + ",".join(sorted(unknown)))
    if not set(declared) >= {entry["seat"] for entry in entries}:
        raise ValueError("manifest_seat_incomplete")
    return {
        "schema": SCHEMA,
        "parent_digest": parent_digest,
        "seats": declared,
        "assets": entries,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "round": round_number,
    }


def write(directory, assets, *, seats, parent_digest=None, round_number=1):
    """Materialise a package directory and return its manifest."""
    directory = Path(directory)
    if directory.exists() and any(directory.iterdir()):
        raise ValueError("package_directory_not_empty")
    directory.mkdir(parents=True, exist_ok=True)
    document = manifest(assets, seats=seats, parent_digest=parent_digest, round_number=round_number)
    for target, text in assets.items():
        (directory / filename(target)).write_text(text, encoding="utf-8")
    (directory / "package.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return document


def read(directory):
    """Return ``(assets, manifest)`` for an existing package directory."""
    directory = Path(directory)
    manifest_path = directory / "package.json"
    if not manifest_path.is_file():
        raise ValueError("package_manifest_missing")
    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    errors = verify(document, directory)
    if errors:
        raise ValueError(",".join(errors))
    assets = {}
    for entry in document.get("assets") or []:
        path = directory / entry["file"]
        if not path.is_file():
            raise ValueError(f"package_asset_missing:{entry['file']}")
        assets[entry["target"]] = path.read_text(encoding="utf-8")
    return assets, document


def verify(document, directory):
    """Return the reasons a manifest does not match its directory."""
    directory = Path(directory)
    errors = []
    if not isinstance(document, dict):
        return ["package_manifest_invalid"]
    if document.get("schema") != SCHEMA:
        errors.append("package_schema_invalid")
    entries = document.get("assets")
    declared = document.get("seats")
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or not all(isinstance(entry.get(key), str) for key in ("target", "file", "seat"))
        for entry in entries
    ) or not isinstance(declared, list) or any(not isinstance(seat, str) for seat in declared):
        return [*errors, "package_manifest_invalid"]
    targets = [entry.get("target") for entry in entries]
    if len(set(targets)) != len(targets):
        errors.append("package_duplicate_target")
    for entry in entries:
        target, file = entry.get("target"), entry.get("file")
        if not is_editable(target):
            errors.append(f"package_target_not_editable:{target}")
            continue
        if entry.get("seat") != seat_of(target):
            errors.append(f"package_seat_mismatch:{target}")
        if file != filename(target) or not (directory / file).is_file():
            errors.append(f"package_asset_missing:{file}")
    if set(declared) - set(SEATS):
        errors.append("package_seat_unknown")
    expected_files = {entry["file"] for entry in entries}
    if {path.name for path in directory.glob("*.txt")} - expected_files:
        errors.append("package_unlisted_assets")
    if len(set(declared)) != len(declared):
        errors.append("package_seat_duplicate")
    if not set(declared) >= {entry.get("seat") for entry in entries}:
        errors.append("package_seat_incomplete")
    parent = document.get("parent_digest")
    if parent is not None and not isinstance(parent, str):
        errors.append("package_parent_digest_invalid")
    return errors
