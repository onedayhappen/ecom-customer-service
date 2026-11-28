# 文件说明：验证 RSI 数据集划分的隔离、配额、分层与指纹约束。
"""Acceptance tests for the RSI split builder and validator."""
import json
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import rsi_split  # noqa: E402


def make_cases(spec):
    """Build synthetic cases from ``{category: count}``."""
    cases = []
    for category, count in spec.items():
        for index in range(count):
            cases.append({"id": f"{category}{index:02d}", "category": category})
    return cases


# Mirrors the real corpus: one dominant category plus five small ones.
CASES = make_cases({"A": 15, "B": 2, "C": 2, "D": 2, "E": 2, "F": 2})


def document_for(cases, dev_size=12, test_size=8, seed=0):
    splits, unassigned = rsi_split.build(cases, dev_size, test_size, seed)
    payload = {"scenarios": cases}
    return payload, {
        "source_digest": rsi_split.digest(payload),
        "splits": splits,
        "unassigned": unassigned,
    }


def test_disjoint():
    _, document = document_for(CASES)
    splits = document["splits"]
    smoke, dev, test = set(splits["smoke"]), set(splits["dev"]), set(splits["test"])
    assert smoke.isdisjoint(dev)
    assert dev.isdisjoint(test)
    assert smoke.isdisjoint(test)
    assert set(document["unassigned"]).isdisjoint(smoke | dev | test)


def test_coverage_is_exact():
    payload, document = document_for(CASES)
    splits = document["splits"]
    covered = set(splits["smoke"]) | set(splits["dev"]) | set(splits["test"]) | set(document["unassigned"])
    assert covered == {case["id"] for case in payload["scenarios"]}


def test_quota():
    _, document = document_for(CASES)
    assert len(document["splits"]["dev"]) == 12
    assert len(document["splits"]["test"]) == 8
    assert len(document["splits"]["smoke"]) == 3


def test_category_balance():
    payload, document = document_for(CASES)
    category = {case["id"]: case["category"] for case in payload["scenarios"]}
    dev = Counter(category[i] for i in document["splits"]["dev"])
    test = Counter(category[i] for i in document["splits"]["test"])
    totals = Counter(category.values())
    for name, count in totals.items():
        if count >= 2:
            assert dev[name] >= 1, f"{name} 未进入 dev"
            assert test[name] >= 1, f"{name} 未进入 test"


def test_proportion_gap_within_bound():
    payload, document = document_for(CASES)
    category = {case["id"]: case["category"] for case in payload["scenarios"]}
    dev = Counter(category[i] for i in document["splits"]["dev"])
    test = Counter(category[i] for i in document["splits"]["test"])
    for name in Counter(category.values()):
        gap = abs(dev[name] / len(document["splits"]["dev"]) - test[name] / len(document["splits"]["test"]))
        assert gap <= rsi_split.MAX_PROPORTION_GAP


def test_deterministic():
    first, _ = rsi_split.build(CASES, 12, 8, seed=7)
    second, _ = rsi_split.build(CASES, 12, 8, seed=7)
    assert first == second


def test_seed_actually_used():
    """Different seeds must be able to produce different draws."""
    seen = {json.dumps(rsi_split.build(CASES, 12, 8, seed=seed)[0], sort_keys=True) for seed in range(8)}
    assert len(seen) > 1


def test_insufficient_cases():
    small = make_cases({"A": 6, "B": 2, "C": 2})
    with pytest.raises(rsi_split.SplitError) as error:
        rsi_split.build(small, 12, 8, 0)
    assert error.value.code == "split_insufficient_cases"


def test_singleton_categories_rejected():
    many_singletons = make_cases({"A": 8, "B": 8, "C": 1, "D": 1, "E": 1})
    with pytest.raises(rsi_split.SplitError) as error:
        rsi_split.build(many_singletons, 10, 6, 0)
    assert error.value.code == "split_category_short"


def test_stale_digest_rejected():
    payload, document = document_for(CASES)
    document["source_digest"] = "0" * 64
    assert "split_stale" in rsi_split.validate(payload, document)


def test_overlap_detected():
    payload, document = document_for(CASES)
    document["splits"]["test"].append(document["splits"]["dev"][0])
    assert any(code.startswith("split_overlap") for code in rsi_split.validate(payload, document))


def test_incomplete_detected():
    payload, document = document_for(CASES)
    document["unassigned"].pop()
    assert "split_incomplete" in rsi_split.validate(payload, document)


def test_dev_size_bounds():
    payload, document = document_for(CASES)
    document["splits"]["dev"] = document["splits"]["dev"][:5]
    document["unassigned"].extend(document["splits"]["dev"][5:])
    codes = rsi_split.validate(payload, document)
    assert "split_dev_size" in codes


def test_real_source_produces_valid_split():
    payload = json.loads(rsi_split.SOURCE.read_text(encoding="utf-8"))
    splits, unassigned = rsi_split.build(payload["scenarios"], 12, 8, 0)
    document = {
        "source_digest": rsi_split.digest(payload),
        "splits": splits,
        "unassigned": unassigned,
    }
    assert rsi_split.validate(payload, document) == []
    assert len(splits["dev"]) == 12
    assert len(splits["test"]) == 8
    assert len(splits["smoke"]) == 3
