# 文件说明：验证每轮元评估指标的聚合与未测项的空值语义。
"""Acceptance tests for the meta-evaluation record."""
import pytest

from app.rsi import meta


def decision(accepted, improved=0, regressed=0):
    return {
        "accepted": accepted,
        "metrics": {"improved_count": improved, "regressed_count": regressed},
    }


def test_unmeasured_fields_stay_null():
    record = meta.row([decision(False)], round_number=1)
    assert record["dev_test_gap"] is None
    assert record["attribution_accuracy"] is None
    assert record["recovery_after_reject"] is None


def test_ratios_are_over_rounds():
    history = [decision(False), decision(False), decision(True)]
    record = meta.row(history, round_number=3)
    assert record["accept_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert record["regression_rate"] == 0.0
    assert record["recovery_after_reject"] == 1.0


def test_recovery_stays_zero_when_the_retry_also_fails():
    history = [decision(True), decision(False), decision(False)]
    assert meta.row(history, round_number=3)["recovery_after_reject"] == 0.0


def test_no_earlier_rejection_means_recovery_is_unmeasured():
    assert meta.row([decision(False)], round_number=1)["recovery_after_reject"] is None


def test_regression_rate_counts_rounds_with_any_regression():
    history = [decision(False, regressed=2), decision(True), decision(False, regressed=1)]
    record = meta.row(history, round_number=3)
    assert record["regression_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert record["improvement_median"] == 0


def test_improvement_median_is_the_median_of_round_counts():
    history = [decision(False, improved=1), decision(True, improved=4), decision(True, improved=7)]
    assert meta.row(history, round_number=3)["improvement_median"] == 4


def test_dev_test_gap_needs_both_sides():
    history = [decision(True, improved=3)]
    assert meta.row(history, round_number=1, test_pass_rate=0.5)["dev_test_gap"] is None
    assert meta.row(history, round_number=1, dev_pass_rate=0.5)["dev_test_gap"] is None
    assert meta.row(history, round_number=1, dev_pass_rate=0.75, test_pass_rate=0.5)["dev_test_gap"] == 0.25


def test_append_and_read_round_trip(tmp_path):
    path = tmp_path / "meta.jsonl"
    meta.append(path, meta.row([decision(False)], round_number=1))
    meta.append(path, meta.row([decision(False), decision(True)], round_number=2))
    rows = meta.read(path)
    assert [row["round"] for row in rows] == [1, 2]
    assert meta.read(tmp_path / "absent.jsonl") == []


def test_summary_of_no_rounds():
    assert meta.summary([]) == {"rounds": 0}
    rows = [meta.row([decision(False)], round_number=1), meta.row([decision(False), decision(True)], round_number=2)]
    summary = meta.summary(rows)
    assert summary["rounds"] == 2
    assert summary["accept_rate_final"] == pytest.approx(0.5)
