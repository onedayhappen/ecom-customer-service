# 文件说明：从静态评测报告生成 tuner 证据，并记录哪些失败被排除。
"""Turn a finished static report into the Tuner's evidence envelope.

Runs offline: it reads the suite, the predictions and the scored report, and
writes one ``evidence.json`` plus a build record. The record matters as much as
the envelope — it says which failures were used and which were left out, so a
round can be audited for what it chose to act on.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rsi import static_evidence, static_suite  # noqa: E402

DEFAULT_SUITE = ROOT / "rsi" / "datasets" / "static" / "generated" / "suite-v1.jsonl"
DEFAULT_RUN = ROOT / "rsi" / "runs" / "static" / "baseline"

#: Layers whose cases assert what the agent *said*, not which tool it picked.
#: Only these can drive a round against the reply-side prompts: a capability case
#: that fails ``tools_any_of`` says nothing about how a reply is worded, and a
#: round opened on it would edit tool descriptions for a wording problem.
DEFAULT_LAYERS = ("memory", "expression")


def _jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--run", type=Path, default=DEFAULT_RUN, help="含 predictions.jsonl 与 report.json 的目录")
    parser.add_argument("--layers", default=",".join(DEFAULT_LAYERS),
                        help="只从这些层取证据；传 all 表示不限制")
    parser.add_argument("--out", type=Path, default=None, help="证据输出路径，默认写到 --run 下")
    args = parser.parse_args(argv)

    cases = static_suite.load(args.suite)
    predictions = _jsonl(args.run / "predictions.jsonl")
    report = json.loads((args.run / "report.json").read_text(encoding="utf-8"))

    if args.layers != "all":
        wanted = {name.strip() for name in args.layers.split(",") if name.strip()}
        cases = [case for case in cases if case.get("layer") in wanted]
        report = {**report, "results": [row for row in report["results"] if row["layer"] in wanted]}

    envelope, record = static_evidence.build(report, cases, predictions)
    record["layers"] = sorted({case.get("layer") for case in cases})
    out = args.out or (args.run / "evidence.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(envelope, ensure_ascii=False, indent=2), encoding="utf-8")
    (out.parent / "evidence-build.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    reasons = {}
    for item in record["excluded"]:
        reasons[item["reason"]] = reasons.get(item["reason"], 0) + 1
    print(f"证据写入 {out}")
    print(f"可用于调优 {len(record['used'])} 条 | 座位候选 {record['seat_candidates']}")
    if reasons:
        print("排除：" + "，".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
    return 0 if record["used"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
