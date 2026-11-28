# 文件说明：验证跑批脚本的候选包参数注入、继承语义与包指纹。
"""Acceptance tests for the --package-root flag and package fingerprinting."""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_customer_scenarios as runner  # noqa: E402

from app.evaluation.agent.contracts import digest  # noqa: E402


def test_package_root_injected(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RSI_PACKAGE_ROOT", raising=False)
    package = tmp_path / "pkg"
    package.mkdir()
    assert runner.main(["--list", "--package-root", str(package)]) is None
    assert Path(os.environ["RSI_PACKAGE_ROOT"]) == package.resolve()


def test_missing_package_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RSI_PACKAGE_ROOT", raising=False)
    with pytest.raises(SystemExit) as error:
        runner.main(["--list", "--package-root", str(tmp_path / "absent")])
    assert error.value.code == 2


def test_package_path_must_be_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RSI_PACKAGE_ROOT", raising=False)
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        runner.main(["--list", "--package-root", str(target)])
    assert error.value.code == 2


def test_inherited_value_kept(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RSI_PACKAGE_ROOT", str(tmp_path))
    runner.main(["--list"])
    assert os.environ["RSI_PACKAGE_ROOT"] == str(tmp_path)


def test_flag_overrides_inherited(tmp_path, monkeypatch, capsys):
    inherited = tmp_path / "inherited"
    inherited.mkdir()
    override = tmp_path / "override"
    override.mkdir()
    monkeypatch.setenv("RSI_PACKAGE_ROOT", str(inherited))
    runner.main(["--list", "--package-root", str(override)])
    assert Path(os.environ["RSI_PACKAGE_ROOT"]) == override.resolve()


def test_no_package_leaves_env_absent(monkeypatch, capsys):
    monkeypatch.delenv("RSI_PACKAGE_ROOT", raising=False)
    runner.main(["--list"])
    assert "RSI_PACKAGE_ROOT" not in os.environ


def test_package_digest_empty(monkeypatch):
    monkeypatch.delenv("RSI_PACKAGE_ROOT", raising=False)
    assert runner.package_digest() == digest({})


def test_package_digest_tracks_assets(tmp_path, monkeypatch):
    package = tmp_path / "pkg"
    package.mkdir()
    monkeypatch.setenv("RSI_PACKAGE_ROOT", str(package))
    empty = runner.package_digest()
    (package / "tools.find_orders.txt").write_text("x", encoding="utf-8")
    assert runner.package_digest() != empty
    assert runner.package_digest() == digest({"tools.find_orders.txt": digest("x")})


def test_api_guard_permits_only_the_configured_transport():
    from types import SimpleNamespace
    import httpx

    def respond(request):
        return httpx.Response(200, text="fixture", request=request)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client, httpx.Client() as other:
        blocked = []
        with runner.model_network_guard(SimpleNamespace(_client=client), blocked):
            assert client.get("https://test.invalid").text == "fixture"
            with pytest.raises(RuntimeError, match="Unconfigured"):
                other.get("https://test.invalid")
        assert blocked == [True]


def test_package_digest_ignores_non_txt(tmp_path, monkeypatch):
    package = tmp_path / "pkg"
    package.mkdir()
    monkeypatch.setenv("RSI_PACKAGE_ROOT", str(package))
    baseline = runner.package_digest()
    (package / "package.json").write_text("{}", encoding="utf-8")
    assert runner.package_digest() == baseline
