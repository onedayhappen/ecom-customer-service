# 文件说明：静态评测命令行，用固定答案给预测结果打分并输出可审计报告。
"""Score a predictions file against a fixed static suite.

Predictions are produced elsewhere — by a real run, by a recording, or by a
hand-written fixture. Keeping production and scoring apart means the same
predictions can be rescored after the answer key changes, and that the harness
can be tested without a model.

A prediction line looks like::

    {"id": "S-P01", "state": "ready", "tool_calls": [{"name": "query_order"}],
     "reply": "...", "business_writes": 0, "published_replies": 1}
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rsi import static_suite  # noqa: E402

DEFAULT_DATASET = ROOT / "rsi" / "datasets" / "static" / "planning-v1.jsonl"


def _read_jsonl(path):
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path} 第 {number} 行不是合法 JSON：{exc}") from exc
    return rows


def template(cases):
    """Emit one empty prediction per case so the expected shape is discoverable."""
    return [
        {"id": case["id"], "state": None, "tool_calls": [], "reply": "",
         "business_writes": None, "published_replies": None}
        for case in cases
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="静态评测集 JSONL")
    parser.add_argument("--predictions", type=Path, default=None, help="预测结果 JSONL")
    parser.add_argument("--json", type=Path, default=None, help="把报告写到该路径")
    parser.add_argument("--template", type=Path, default=None, help="生成预测模板后退出")
    args = parser.parse_args(argv)

    cases = static_suite.load(args.dataset)

    if args.template:
        args.template.parent.mkdir(parents=True, exist_ok=True)
        args.template.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in template(cases)) + "\n",
            encoding="utf-8",
        )
        print(f"已生成预测模板：{args.template}（{len(cases)} 条）")
        return 0

    if not args.predictions:
        parser.error("需要 --predictions 或 --template")

    report = static_suite.evaluate(cases, _read_jsonl(args.predictions))
    report["dataset"] = {"path": str(args.dataset), "cases": len(cases)}

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    for item in report["results"]:
        mark = {"pass": "PASS", "fail": "FAIL", "not_evaluated": "N/A "}[item["status"]]
        print(f"{mark}  {item['id']}  {','.join(item['tags'])}")
        if item["failed_checks"]:
            for check in item["checks"]:
                if check["status"] == "fail":
                    print(f"      {check['id']}: {json.dumps(check['detail'], ensure_ascii=False)}")
        if item["status"] == "not_evaluated":
            print(f"      未收敛，全部断言跳过：{','.join(item['not_evaluated_checks'])}")
    rate = f"{report['pass_rate']:.1%}" if report["pass_rate"] is not None else "—"
    settled = f"{report['settled_rate']:.1%}" if report["settled_rate"] is not None else "—"
    print(f"\n通过 {report['passed']}/{report['graded']}（{rate}）｜收敛 {report['settled']}/{report['total']}（{settled}）")
    if report["not_evaluated"]:
        print(f"未计入分母 {report['not_evaluated']} 条")
    if report["degraded_reasons"]:
        detail = "，".join(f"{k} {v}" for k, v in sorted(report["degraded_reasons"].items(), key=lambda x: -x[1]))
        print(f"未产出答复 {report['total'] - report['settled']} 条：{detail}")
    if report["missing_predictions"]:
        print(f"缺预测：{', '.join(report['missing_predictions'])}")
    return 0 if report["passed"] == report["graded"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
