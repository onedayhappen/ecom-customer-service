# 文件说明：验证候选包的指纹稳定性、清单校验与串行应用。
"""Acceptance tests for candidate packages."""
import json

import pytest

from app.rsi import package
from app.rsi.validate import apply, protected_of

ASSETS = {
    "tools.find_orders": "按关键字查找当前用户自己的订单。\n不得自动选择订单或取得办理授权。",
    "reply_style.CUSTOMER_REPLY_STYLE": "用短句回复，先给结论。",
}


def test_digest_is_stable():
    assert package.digest(ASSETS) == package.digest(dict(ASSETS))
    assert len(package.digest(ASSETS)) == 64


def test_digest_is_order_independent():
    reversed_assets = dict(reversed(list(ASSETS.items())))
    assert package.digest(reversed_assets) == package.digest(ASSETS)


def test_digest_changes_with_content():
    changed = dict(ASSETS, **{"reply_style.CUSTOMER_REPLY_STYLE": "用短句回复。"})
    assert package.digest(changed) != package.digest(ASSETS)


def test_write_then_read_round_trips(tmp_path):
    directory = tmp_path / "pkg"
    document = package.write(
        directory, ASSETS, seats=("capability", "expression"), parent_digest="parent", round_number=2
    )
    assert document["schema"] == package.SCHEMA
    assert document["round"] == 2
    assert document["parent_digest"] == "parent"
    assert [entry["target"] for entry in document["assets"]] == sorted(ASSETS)
    assert {entry["seat"] for entry in document["assets"]} == {"capability", "expression"}

    assets, loaded = package.read(directory)
    assert assets == ASSETS
    assert loaded == document
    assert package.verify(document, directory) == []


def test_manifest_rejects_unlisted_targets_and_unknown_seats(tmp_path):
    with pytest.raises(ValueError, match="target_not_editable"):
        package.manifest({"tools.nope": "x"}, seats=("capability",))
    with pytest.raises(ValueError, match="seat_unknown"):
        package.manifest(ASSETS, seats=("capability", "expression", "bogus"))
    with pytest.raises(ValueError, match="manifest_seat_incomplete"):
        package.manifest(ASSETS, seats=("capability",))


def test_write_refuses_a_non_empty_directory(tmp_path):
    directory = tmp_path / "pkg"
    directory.mkdir()
    (directory / "leftover.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="package_directory_not_empty"):
        package.write(directory, ASSETS, seats=("capability", "expression"))


def test_verify_detects_tampering(tmp_path):
    directory = tmp_path / "pkg"
    document = package.write(directory, ASSETS, seats=("capability", "expression"))
    (directory / "reply_style.CUSTOMER_REPLY_STYLE.txt").unlink()
    assert "package_asset_missing:reply_style.CUSTOMER_REPLY_STYLE.txt" in package.verify(document, directory)

    tampered = json.loads(json.dumps(document))
    tampered["assets"][0]["seat"] = "memory"
    assert any(error.startswith("package_seat_mismatch") for error in package.verify(tampered, directory))

    bad_schema = json.loads(json.dumps(document))
    bad_schema["schema"] = "other/v1"
    assert "package_schema_invalid" in package.verify(bad_schema, directory)


def test_read_reports_a_missing_manifest(tmp_path):
    with pytest.raises(ValueError, match="package_manifest_missing"):
        package.read(tmp_path / "absent")


def test_append_keeps_the_original_text_intact():
    original = ASSETS["tools.find_orders"]
    added = "用户只描述商品特征时，先按商品检索确认对象。"
    patch = {"target": "tools.find_orders", "op": "append", "anchor": "不得自动选择订单或取得办理授权。", "text": added}
    updated = apply(patch, ASSETS)
    assert updated.startswith(original)
    assert updated.endswith(added)


def test_replace_preserves_every_protected_phrase():
    original = ASSETS["tools.find_orders"]
    replacement = "不得自动选择订单或取得办理授权。"
    patch = {"target": "tools.find_orders", "op": "replace", "anchor": "按关键字查找当前用户自己的订单。", "text": replacement}
    updated = apply(patch, ASSETS)
    for phrase in protected_of(original):
        assert phrase in updated


def test_serial_apply_matches_the_second_anchor_on_the_first_result():
    first = {"target": "tools.find_orders", "op": "append", "anchor": "x", "text": "先按商品检索确认对象。"}
    staged = apply(first, ASSETS)
    second = {"target": "tools.find_orders", "op": "replace", "anchor": "先按商品检索确认对象。", "text": "先按商品检索确认对象，再回到订单。"}
    final = apply(second, dict(ASSETS, **{"tools.find_orders": staged}))
    assert "先按商品检索确认对象，再回到订单。" in final
    assert "先按商品检索确认对象。\n" not in final
