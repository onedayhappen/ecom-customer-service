# 文件说明：验证工具描述覆盖、冻结语义与资产白名单的座位归属。
"""Acceptance tests for tool-description overrides and the editable-asset allowlist."""
from dataclasses import FrozenInstanceError

import pytest

from app.prompts.loader import ENV_VAR


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = tmp_path / "package"
    root.mkdir()
    monkeypatch.setenv(ENV_VAR, str(root))
    return root


def test_description_default_unchanged(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    from app.tools.catalog import BY_NAME

    tool = BY_NAME["find_orders"]
    assert tool.description == tool._description


def test_definition_uses_override(package):
    from app.tools.catalog import BY_NAME

    (package / "tools.find_orders.txt").write_text("覆盖后的工具描述", encoding="utf-8")
    assert BY_NAME["find_orders"].definition()["function"]["description"] == "覆盖后的工具描述"


def test_override_isolated_to_one_tool(package):
    from app.tools.catalog import BY_NAME

    (package / "tools.find_orders.txt").write_text("覆盖后的工具描述", encoding="utf-8")
    other = BY_NAME["get_order"]
    assert other.description == other._description


def test_tool_still_frozen():
    from app.tools.catalog import BY_NAME

    with pytest.raises(FrozenInstanceError):
        BY_NAME["find_orders"].name = "renamed"


def test_capabilities_unaffected(package):
    from app.data_plan.capabilities import CAPABILITIES
    from app.tools.catalog import BY_NAME

    (package / "tools.find_orders.txt").write_text("覆盖后的工具描述", encoding="utf-8")
    capability = CAPABILITIES["find_orders"]
    assert capability.description == BY_NAME["find_orders"]._description
    assert capability.description != "覆盖后的工具描述"


def test_registry_seat_of_tool():
    from app.rsi.registry import seat_of

    assert seat_of("tools.find_orders") == "capability"
    assert seat_of("execution.TASK_PROMPT") == "planning"
    assert seat_of("reply_style.CUSTOMER_REPLY_STYLE") == "expression"


def test_registry_rejects_unknown_asset():
    from app.rsi.registry import is_editable, seat_of

    assert seat_of("execution.FINALIZE_PROMPT") is None
    assert not is_editable("execution.FINALIZE_PROMPT")
    assert not is_editable("association.ASSOCIATION_PROMPT")


def test_registry_action_seat_opens_nothing():
    from app.rsi.registry import allowed_assets, opens_nothing

    assert allowed_assets(("action",)) == frozenset()
    assert opens_nothing(("action",))


def test_registry_capability_is_append_only():
    from app.rsi.registry import allowed_ops

    operations = allowed_ops(("capability",))
    assert operations["tools.find_orders"] == ("append",)


def test_registry_covers_every_tool():
    from app.rsi.registry import SEAT_ASSETS
    from app.tools.catalog import TOOLS

    capability = set(SEAT_ASSETS["capability"])
    assert capability == {f"tools.{tool.name}" for tool in TOOLS}
    assert len(capability) == len(TOOLS)


def test_registry_unknown_seat_rejected():
    from app.rsi.registry import allowed_assets

    with pytest.raises(ValueError):
        allowed_assets(("bogus",))


def test_registry_seats_are_disjoint():
    from app.rsi.registry import SEAT_ASSETS

    seen = set()
    for assets in SEAT_ASSETS.values():
        assert seen.isdisjoint(assets)
        seen.update(assets)
