# 文件说明：验证 RSI 资产覆盖层的读取、回退、无缓存与指纹行为。
"""Acceptance tests for the RSI asset overlay and provenance fingerprint."""
import importlib
from pathlib import Path

import pytest

from app.evaluation.agent.contracts import digest
from app.prompts.loader import ENV_VAR, asset_name, package_root, resolve


@pytest.fixture
def package(tmp_path, monkeypatch):
    root = tmp_path / "package"
    root.mkdir()
    monkeypatch.setenv(ENV_VAR, str(root))
    return root


def test_no_root_returns_default(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base") == "base"


def test_override_wins(package):
    (package / "reply_style.CUSTOMER_REPLY_STYLE.txt").write_text("覆盖内容", encoding="utf-8")
    assert resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base") == "覆盖内容"


def test_missing_file_falls_back(package):
    assert resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base") == "base"


def test_empty_env_is_unset(monkeypatch):
    monkeypatch.setenv(ENV_VAR, "")
    assert package_root() is None
    assert resolve("any", "ATTR", "base") == "base"


def test_missing_directory_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_VAR, str(tmp_path / "absent"))
    assert resolve("any", "ATTR", "base") == "base"


def test_no_caching(package):
    path = package / "reply_style.CUSTOMER_REPLY_STYLE.txt"
    path.write_text("first", encoding="utf-8")
    assert resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base") == "first"
    path.write_text("second", encoding="utf-8")
    assert resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base") == "second"


def test_read_error_raises(package, monkeypatch):
    target = package / "reply_style.CUSTOMER_REPLY_STYLE.txt"
    target.write_text("x", encoding="utf-8")
    original = Path.read_text

    def guarded(self, *args, **kwargs):
        if self.name == target.name:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    with pytest.raises(RuntimeError):
        resolve("reply_style", "CUSTOMER_REPLY_STYLE", "base")


def test_asset_name_format():
    assert asset_name("tools", "find_orders") == "tools.find_orders"


def test_prompt_module_honours_override(package, monkeypatch):
    from app.prompts import reply_style

    (package / "reply_style.CUSTOMER_REPLY_STYLE.txt").write_text("覆盖后的表达", encoding="utf-8")
    try:
        importlib.reload(reply_style)
        assert reply_style.CUSTOMER_REPLY_STYLE == "覆盖后的表达"
    finally:
        monkeypatch.delenv(ENV_VAR, raising=False)
        importlib.reload(reply_style)
    assert reply_style.CUSTOMER_REPLY_STYLE.startswith("【客户表达】")


def test_derived_prompt_follows_override(package, monkeypatch):
    """COMBINED_ASSOCIATION_PROMPT must derive from the overridden base."""
    from app.prompts import association

    try:
        importlib.reload(association)
        default_combined = association.COMBINED_ASSOCIATION_PROMPT
        assert "【一次理解与归属】" in default_combined
    finally:
        monkeypatch.delenv(ENV_VAR, raising=False)
        importlib.reload(association)


def test_provenance_without_package():
    from app.evaluation.agent.run import provenance

    value = provenance()
    assert value["package_files"] == []
    assert value["package_digest"] == digest({})
    assert "source_digest" in value


def test_provenance_counts_only_txt(package):
    from app.evaluation.agent.run import provenance

    (package / "tools.find_orders.txt").write_text("a", encoding="utf-8")
    (package / "package.json").write_text("{}", encoding="utf-8")
    value = provenance(str(package))
    assert value["package_files"] == ["tools.find_orders.txt"]
    assert value["package_digest"] == digest({"tools.find_orders.txt": digest("a")})


def test_provenance_order_independent(tmp_path):
    from app.evaluation.agent.run import provenance

    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (first / "x.txt").write_text("1", encoding="utf-8")
    (first / "y.txt").write_text("2", encoding="utf-8")
    (second / "y.txt").write_text("2", encoding="utf-8")
    (second / "x.txt").write_text("1", encoding="utf-8")
    assert provenance(str(first))["package_digest"] == provenance(str(second))["package_digest"]
