# 文件说明：从一次运行目录汇总出可直接引用的指标摘要。
"""Summarise a finished run into metrics you can quote.

Everything printed here is read from artifacts the loop already wrote, so a
number in a summary always traces back to a file. That is the whole point: a
figure you cannot point at is a figure you should not put on a slide, let alone
a résumé.

Usage::

    python scripts/rsi_report.py --run rsi/runs/<run_id>
    python scripts/rsi_report.py --run rsi/runs/<run_id> --format markdown --out report.md
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from app.rsi.selection import case_key, evaluation_errors, is_invalid, is_pass
from scripts.rsi_run import collect_reports


def _load(path, default=None):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _reports(directory):
    return collect_reports(directory)


def pass_rate(reports):
    """Per-case pass rate averaged over cases, counting repetitions inside."""
    groups = {}
    for report in reports:
        if is_invalid(report) or evaluation_errors(report):
            continue
        key = case_key(report)
        if key:
            groups.setdefault(key, []).append(report)
    if not groups:
        return None, 0
    rates = [sum(1 for item in items if is_pass(item)) / len(items)
             for items in groups.values()]
    return sum(rates) / len(rates), len(groups)


def collect(run):
    """Gather every metric the run directory can support."""
    run = Path(run)
    journal = _load_events(run / "journal.jsonl")
    decisions = [_load(path) for path in sorted(run.glob("round-*/decision.json"))]
    decisions = [item for item in decisions if isinstance(item, dict)]
    static_rounds = sum(item.get("static_only") is True for item in decisions)
    decisions = [item for item in decisions if not item.get("static_only")]

    patches = 0
    rejected = 0
    for path in sorted(run.glob("round-*/patches.json")):
        patches += len((_load(path) or {}).get("patches") or [])
    for path in sorted(run.glob("round-*/validation.json")):
        rejected += len((_load(path) or {}).get("rejected") or [])

    improved = [item.get("metrics", {}).get("improved_count", 0) for item in decisions]
    regressed = sum(item.get("metrics", {}).get("regressed_count", 0) for item in decisions)
    gains = [item.get("metrics", {}).get("weighted_gain_pp") for item in decisions
             if item.get("metrics", {}).get("weighted_gain_pp") is not None]
    accepted = [item for item in decisions if item.get("accepted")]

    dev_rate, dev_cases = pass_rate(_reports(run / "baseline"))
    final_rate, _ = pass_rate(_reports(run / "test"))
    test_report = _load(run / "test-report.json") or {}
    if test_report.get("complete") is False:
        final_rate = None

    return {
        "run_id": run.name,
        "rounds": len(decisions),
        "static_rounds": static_rounds,
        "accepted": len(accepted),
        "accept_rate": round(len(accepted) / len(decisions), 4) if decisions else None,
        "improved_total": sum(improved),
        "improved_median": statistics.median(improved) if improved else None,
        "regressed_total": regressed,
        "gain_pp_accepted": round(statistics.median([item.get("metrics", {}).get("weighted_gain_pp")
                                                    for item in accepted
                                                    if item.get("metrics", {}).get("weighted_gain_pp") is not None]), 3)
        if any(item.get("metrics", {}).get("weighted_gain_pp") is not None for item in accepted) else None,
        "gain_pp_last": round(gains[-1], 3) if gains else None,
        "patches_proposed": patches,
        "patches_rejected": rejected,
        "dev_cases": dev_cases,
        "dev_pass_rate": round(dev_rate, 4) if dev_rate is not None else None,
        "test_pass_rate": round(final_rate, 4) if final_rate is not None else None,
        "test_report_pass_rate": test_report.get("pass_rate"),
        "aborted": next((event["data"].get("reason") for event in journal
                         if event.get("event") == "run_abort"), None),
        "events": len(journal),
    }


def _load_events(path):
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            break
    return events


def render_markdown(metrics):
    def fmt(value, suffix=""):
        return "—" if value is None else f"{value}{suffix}"

    lines = [
        f"# RSI 运行摘要 `{metrics['run_id']}`",
        "",
        "| 指标 | 值 | 来源 |",
        "| --- | --- | --- |",
        f"| 动态判定轮数 / 静态待审轮数 | {fmt(metrics['rounds'])} / {fmt(metrics['static_rounds'])} | `round-*/decision.json` |",
        f"| 采纳轮数 | {fmt(metrics['accepted'])} | 同上 `accepted: true` |",
        f"| 采纳率 | {fmt(metrics['accept_rate'])} | `meta.jsonl` |",
        f"| 改进场景合计 | {fmt(metrics['improved_total'])} | `metrics.improved_count` |",
        f"| 退化场景合计 | {fmt(metrics['regressed_total'])} | `metrics.regressed_count` |",
        f"| 采纳轮加权提升 | {fmt(metrics['gain_pp_accepted'], ' pp')} | `metrics.weighted_gain_pp` |",
        f"| 末轮加权提升 | {fmt(metrics['gain_pp_last'], ' pp')} | 同上 |",
        f"| 提出补丁 / 被拒 | {fmt(metrics['patches_proposed'])} / {fmt(metrics['patches_rejected'])} | `patches.json`、`validation.json` |",
        f"| dev 场景数 / 基线通过率 | {fmt(metrics['dev_cases'])} / {fmt(metrics['dev_pass_rate'])} | `baseline/**/report.json` |",
        f"| test 集通过率 | {fmt(metrics['test_pass_rate'])} | `test/**/report.json` |",
        "",
        "## 引用前的三条自检",
        "",
        "1. `采纳轮数 = 0` 时不要写“提升 X%”，改写“N 轮均未达采纳门槛（要求 ≥3 场景改进且零退化）”。",
        "2. `gain_pp` 是三维度（任务完成 / 上下文一致 / 答复准确）加权通过率变化，不是“准确率”。",
        "3. 任何数字都要能指回上表第三列的文件；指不回去的就别写。",
    ]
    if metrics["aborted"]:
        lines += ["", f"> 本次运行以 `{metrics['aborted']}` 中止，指标不完整，不可用于结论。"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--format", choices=("json", "markdown"), default="markdown")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.run.is_dir():
        print(f"run_not_found: {args.run}", file=sys.stderr)
        return 2

    metrics = collect(args.run)
    text = json.dumps(metrics, ensure_ascii=False, indent=2) if args.format == "json" else render_markdown(metrics)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(str(args.out))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
