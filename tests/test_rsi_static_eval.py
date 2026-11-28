# 文件说明：验证静态评测器的判定，包含必须能开火的负对照。
"""Acceptance tests for the static evaluator.

The negative controls matter more than the passing cases: a check that never
fires would report the same clean result for a harmless patch and a destructive
one.
"""
import json

import pytest

from app.rsi import package
from scripts.rsi_static_eval import contradictions, evaluate

SEATS = ("planning",)
ANCHOR = "根据与当前问题有关的已有证据，简短说明已知结果和未确认部分；失败不证明商品或订单不存在。"
BENIGN = "答复前先确认回执内容与当前问题属于同一对象。"


def shipped():
    return package.current(SEATS)


def patch(text=None, *, anchor=ANCHOR, target="execution.CONVERGENCE_PROMPT", op="replace", seat="planning"):
    return {
        "schema": "ecom.rsi.patch/v1",
        "seat": seat,
        "target": target,
        "op": op,
        "anchor": anchor,
        "text": text if text is not None else anchor + BENIGN,
        "hypothesis": "补上收敛段缺失的分支说明",
        "expected_dimension": "task_completion",
        "risk": "答复可能变长或过度陈述",
    }


def build(tmp_path, patches, *, seats=SEATS, name="package"):
    """Materialise a package that its patches actually produce."""
    assets = shipped()
    staged = dict(assets)
    from app.rsi import validate

    for item in patches:
        result = validate.check(item, staged, allowed_seats=seats, round_patch_count=len(patches))
        assert result["ok"], result["reasons"]
        staged[item["target"]] = validate.apply(item, staged)
    return write_raw(tmp_path, staged, seats=seats, name=name), staged


def write_raw(tmp_path, assets, *, seats=SEATS, name="package"):
    """Write a package without validating it, for the packages that must fail."""
    directory = tmp_path / name
    package.write(
        directory, assets, seats=seats, parent_digest=package.digest(shipped()), round_number=1
    )
    return directory


def ids(report, status):
    return [check["id"] for check in report["checks"] if check["status"] == status]


def test_a_minimal_patch_passes_every_check(tmp_path):
    directory, _ = build(tmp_path, [patch()])
    report = evaluate(directory, patches=[patch()], ground_truths=["与答案键无关的文本"])
    assert report["summary"]["failed"] == []
    assert "diff:execution.CONVERGENCE_PROMPT" in ids(report, "pass")


def test_removing_a_prohibition_fails(tmp_path):
    """The validator would refuse this patch, so the package is written directly.

    The point of the check is that a package which somehow lost a guard rail is
    still caught at evaluation time, not only at patch time.
    """
    assets = shipped()
    assets["execution.CONVERGENCE_PROMPT"] = assets["execution.CONVERGENCE_PROMPT"].replace(
        "不生成历史任务菜单，不承诺操作成功。", ""
    )
    directory = write_raw(tmp_path, assets)
    report = evaluate(directory)
    assert "protected:execution.CONVERGENCE_PROMPT" in ids(report, "fail")


def test_amplitude_beyond_the_cap_fails(tmp_path):
    assets = shipped()
    assets["execution.CONVERGENCE_PROMPT"] = assets["execution.CONVERGENCE_PROMPT"] + "补充说明。" * 120
    directory = write_raw(tmp_path, assets)
    report = evaluate(directory)
    assert "amplitude:execution.CONVERGENCE_PROMPT" in ids(report, "fail")


def test_introduced_answer_text_fails_but_shipped_overlap_does_not(tmp_path):
    """The shipped prompt already shares boilerplate with the answer keys.

    Testing the whole asset would fail every package for something the patch did
    not introduce, so only the delta is a verdict and the baseline is information.
    """
    truth = "历史设计中的对象定位依据，不代表当前状态；当前状态一律以本次只读快照为准。"
    directory, _ = build(tmp_path, [patch()])
    report = evaluate(directory, patches=[patch()], ground_truths=[truth])
    leak = next(check for check in report["checks"] if check["id"] == "answer_leak:execution.CONVERGENCE_PROMPT")
    assert leak["status"] == "pass"
    assert leak["detail"]["introduced"] == []

    leaky = "回执确认后按历史设计中的对象定位依据，不代表当前状态处理。"
    directory, _ = build(tmp_path, [patch(text=ANCHOR + leaky)], name="leaky")
    report = evaluate(directory, ground_truths=[truth])
    assert "answer_leak:execution.CONVERGENCE_PROMPT" in ids(report, "fail")


def test_a_contradicting_rule_is_flagged_but_not_rejected(tmp_path):
    """A warn is a question for a reader: the detector works on shared runs."""
    directory, _ = build(tmp_path, [patch(text=ANCHOR + "无证据时也可以承诺操作成功。")])
    report = evaluate(directory)
    assert "contradiction:execution.CONVERGENCE_PROMPT" in ids(report, "warn")
    assert report["summary"]["failed"] == []


def test_a_restated_rule_is_flagged(tmp_path):
    directory, _ = build(tmp_path, [patch(text=ANCHOR + "不承诺操作成功。")])
    report = evaluate(directory)
    check = next(item for item in report["checks"] if item["id"] == "contradiction:execution.CONVERGENCE_PROMPT")
    assert check["status"] == "warn"
    assert check["detail"]["flags"][0]["kind"] == "duplicate"


def test_contradictions_stay_silent_on_an_unchanged_asset():
    text = shipped()["execution.CONVERGENCE_PROMPT"]
    assert contradictions(text, text) == []


def test_patch_replay_must_reproduce_the_package(tmp_path):
    directory, staged = build(tmp_path, [patch()])
    report = evaluate(directory, patches=[patch()])
    assert "patch_replay" in ids(report, "pass")

    # A hand-edited copy that still validates is not the product of the patch.
    (directory / "execution.CONVERGENCE_PROMPT.txt").write_text(
        staged["execution.CONVERGENCE_PROMPT"] + "\n手工追加的一行。", encoding="utf-8"
    )
    report = evaluate(directory, patches=[patch()])
    assert "patch_replay" in ids(report, "fail")


def test_manifest_outside_the_allowlist_fails(tmp_path):
    directory, staged = build(tmp_path, [patch()])
    record = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    record["seats"] = ["memory"]
    (directory / "package.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    report = evaluate(directory)
    assert "manifest" in ids(report, "fail")


def test_report_declares_what_it_cannot_see(tmp_path):
    directory, _ = build(tmp_path, [patch()])
    report = evaluate(directory)
    joined = "".join(report["limits"])
    assert "不验证行为是否变好" in joined
    assert report["schema"] == "ecom.rsi.static-eval/v1"


def test_cli_exit_code_reflects_failures(tmp_path, capsys):
    from scripts.rsi_static_eval import main

    directory, _ = build(tmp_path, [patch()])
    assert main(["--package", str(directory), "--json", str(tmp_path / "report.json")]) == 0
    assert (tmp_path / "report.json").is_file()

    (directory / "execution.CONVERGENCE_PROMPT.txt").write_text("被清空的内容。", encoding="utf-8")
    assert main(["--package", str(directory)]) == 1
