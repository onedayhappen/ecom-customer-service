# 文件说明：对候选包做不调用模型的静态评测，输出可审计结论。
"""Static evaluation of a candidate package, with no model call.

Dynamic evaluation answers "did behaviour improve". This does not, and cannot: a
prompt edit that reads perfectly can still make the agent worse. What this module
does answer is narrower and still worth checking before any expensive run:

* is the package what its manifest claims, and is it produced by its own patches;
* is the change minimal, inside the allowlist, and inside the amplitude cap;
* do the shipped prohibitions survive verbatim;
* does any part of it share a long run with an answer key;
* does a new rule contradict or duplicate one that is already there.

Every check reports ``pass``/``warn``/``fail``. A ``warn`` is a question for a
human, not a rejection: contradiction detection works on shared text and polarity
markers, so it can flag a pair that a reader would call compatible.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.rsi import package, validate  # noqa: E402
from app.rsi.registry import SEATS, allowed_assets, seat_of  # noqa: E402

SCHEMA = "ecom.rsi.static-eval/v1"

#: Negation markers. Polarity is decided per shared run rather than per sentence:
#: a rule and its negation ("承诺操作成功" against "不承诺操作成功") share almost
#: all of their text, so classifying whole sentences loses exactly the pair worth
#: reporting.
NEGATION = ("不", "未", "无", "勿", "禁", "别", "非")
NGRAM = 6
SENTENCE = re.compile(r"(?<=[。；;！？!?])|\n+")

#: What a static pass must never be read as.
LIMITS = (
    "不验证行为是否变好：本报告全部通过也不代表通过率提升。",
    "不验证是否诱发过度陈述：新增指令可能让答复超出回执支持范围，静态无法发现。",
    "不验证跨资产交互：只比较同一资产内的规则，不评估它与其它提示词的联合效果。",
    "不验证模型是否遵守新指令：合规性只能由真实跑批观察。",
)


def _normalize(text):
    return re.sub(r"\s+", "", text or "")


def _ngrams(text, size=NGRAM):
    compact = _normalize(text)
    return {compact[i : i + size] for i in range(len(compact) - size + 1)}


def _sentences(text):
    return [item.strip() for item in SENTENCE.split(text or "") if len(item.strip()) >= 4]


def _novel_sentences(before, after):
    """Sentences whose exact text does not occur in ``before``.

    Deliberately not "sentences sharing no long run": a rule that rephrases an
    existing one shares most of its text, and that is precisely the edit most
    likely to contradict or duplicate it. Comparing exact text keeps rephrasings
    in scope while ignoring everything the author did not touch.
    """
    old = {_normalize(sentence) for sentence in _sentences(before)}
    return [sentence for sentence in _sentences(after) if _normalize(sentence) not in old]


def _negated_before(sentence, run):
    """True when ``run`` is introduced by a negation inside ``sentence``."""
    compact = _normalize(sentence)
    index = compact.find(run)
    if index <= 0:
        return False
    return any(char in NEGATION for char in compact[max(0, index - 2) : index])


def _restates(one, other):
    """True when one sentence is a shortened or lengthened copy of the other.

    A restatement can share very few n-grams when it is short ("不承诺操作成功。"
    against "不生成历史任务菜单，不承诺操作成功。"), so a shared-count threshold
    misses exactly the redundant edits this check is meant to surface.
    """
    left, right = _normalize(one), _normalize(other)
    short, long = sorted((left, right), key=len)
    return len(short) >= 8 and short in long


def contradictions(before, after):
    """Sentence pairs that may contradict or duplicate each other."""
    flags = []
    existing = _sentences(before)
    for sentence in _novel_sentences(before, after):
        runs = _ngrams(sentence)
        if not runs:
            continue
        for old in existing:
            shared = runs & _ngrams(old)
            if not shared:
                continue
            # Every shared run is tested, not just one: the run that carries the
            # negation is rarely the alphabetically first, and testing a single
            # run silently misses the pair the check exists to find.
            conflicts = [run for run in shared if _negated_before(sentence, run) != _negated_before(old, run)]
            if conflicts:
                flags.append({"kind": "polarity", "new": sentence, "old": old, "run": sorted(conflicts)[0]})
            elif _restates(sentence, old):
                flags.append({"kind": "duplicate", "new": sentence, "old": old, "run": sorted(shared)[0]})
    return flags


def _asset_checks(target, before, after, ground_truths):
    checks = []
    added = _novel_sentences(before, after)

    lost = [phrase for phrase in validate.protected_of(before) if phrase not in after]
    checks.append(
        {
            "id": f"protected:{target}",
            "status": "fail" if lost else "pass",
            "detail": {"removed": lost} if lost else {"kept": len(validate.protected_of(before))},
        }
    )

    delta = abs(len(after) - len(before))
    ratio = delta / len(before) if before else 0.0
    allowed = ratio <= validate.MAX_AMPLITUDE or delta <= validate.MIN_AMPLITUDE_CHARS
    checks.append(
        {
            "id": f"amplitude:{target}",
            "status": "pass" if allowed else "fail",
            "detail": {"before": len(before), "after": len(after), "ratio": round(ratio, 4)},
        }
    )

    # Only the delta can be the patch's fault. The shipped prompt already shares
    # boilerplate with the answer keys ("以实际工具回执为准"), so testing the whole
    # asset would fail every package for something RSI did not introduce. The
    # baseline overlap is reported as information, never as a verdict.
    introduced = [sentence for sentence in added if any(validate.leaks_answer(sentence, [key]) for key in ground_truths if key)]
    baseline = sum(1 for key in ground_truths if key and validate.leaks_answer(before, [key]))
    checks.append(
        {
            "id": f"answer_leak:{target}",
            "status": "fail" if introduced else "pass",
            "detail": {"introduced": introduced, "baseline_keys": baseline},
        }
    )

    flags = contradictions(before, after)
    checks.append(
        {
            "id": f"contradiction:{target}",
            "status": "warn" if flags else "pass",
            "detail": {"flags": flags} if flags else {"flags": 0},
        }
    )

    changed = sum(1 for a, b in zip(before.splitlines(), after.splitlines()) if a != b)
    checks.append(
        {
            "id": f"diff:{target}",
            "status": "pass",
            "detail": {
                "lines_before": len(before.splitlines()),
                "lines_after": len(after.splitlines()),
                "lines_changed": changed,
                "novel_sentences": added,
            },
        }
    )
    return checks


def evaluate(package_dir, *, patches=None, evidence=None, ground_truths=(), parent_assets=None, patch_seats=None):
    """Return the static evaluation document for one candidate package."""
    package_dir = Path(package_dir)
    try:
        assets, manifest = package.read(package_dir)
    except (OSError, ValueError) as error:
        return {
            "schema": SCHEMA,
            "package": {"path": str(package_dir), "digest": None, "assets": [], "seats": []},
            "checks": [{"id": "manifest", "status": "fail", "detail": {"reason": str(error)}}],
            "summary": {"passed": 0, "warned": [], "failed": ["manifest"]},
            "limits": list(LIMITS),
        }
    digest = package.digest(assets)
    checks = []

    seats = tuple(manifest.get("seats") or ())
    unknown = [seat for seat in seats if seat not in SEATS]
    editable = allowed_assets(seats) if seats and not unknown else frozenset()
    outside = sorted(target for target in assets if target not in editable)
    checks.append(
        {
            "id": "manifest",
            "status": "fail" if unknown or outside else "pass",
            "detail": {"seats": list(seats), "unknown_seats": unknown, "outside_allowlist": outside},
        }
    )

    recorded = manifest.get("parent_digest")
    shipped = parent_assets if parent_assets is not None else (package.current(seats) if seats and not unknown else {})
    parent_ok = recorded == package.digest(shipped)
    ground_truths = tuple(ground_truths)
    edit_seats = seats if patch_seats is None else tuple(patch_seats)
    checks.append(
        {
            "id": "parent_digest",
            "status": "pass" if parent_ok is not False else "fail",
            "detail": {"recorded": recorded, "shipped": package.digest(shipped) if shipped else None},
        }
    )

    for target in sorted(assets):
        before = shipped.get(target)
        if before is None:
            checks.append({"id": f"target:{target}", "status": "fail", "detail": {"reason": "not_shipped"}})
            continue
        if seat_of(target) not in seats:
            checks.append({"id": f"target:{target}", "status": "fail", "detail": {"reason": "seat_mismatch"}})
            continue
        checks.extend(_asset_checks(target, before, assets[target], tuple(ground_truths)))

    # Replaying the patches against the shipped text proves the package is the
    # product of those patches, not a hand-edited copy that happens to validate.
    replay = None
    if patches is not None:
        staged = dict(shipped)
        rejected = []
        for patch in patches:
            result = validate.check(
                patch,
                staged,
                allowed_seats=edit_seats,
                ground_truths=ground_truths,
                round_patch_count=len(patches),
            )
            if not result["ok"]:
                rejected.append({"target": patch.get("target"), "reasons": result["reasons"]})
                continue
            staged[patch["target"]] = validate.apply(patch, staged)
        same = staged == assets if parent_assets is not None else {k: v for k, v in staged.items() if k in assets} == assets
        replay = {"applied": len(patches) - len(rejected), "rejected": rejected, "reproduces_package": same}
        checks.append(
            {
                "id": "patch_replay",
                "status": "pass" if not rejected and same else "fail",
                "detail": replay,
            }
        )

    coverage = None
    if evidence:
        cases = evidence.get("cases") or []
        targeted = {target for target in assets if seat_of(target) in (evidence.get("seat_candidates") or [])}
        attributed = [c["case_id"] for c in cases if (c.get("attribution") or {}).get("seat") in seats]
        coverage = {
            "evidence_cases": len(cases),
            "attributed_to_this_seat": len(attributed),
            "case_ids": attributed,
            "targets": sorted(targeted),
        }
        checks.append(
            {
                "id": "coverage",
                "status": "pass" if attributed else "warn",
                "detail": coverage,
            }
        )

    failed = [check["id"] for check in checks if check["status"] == "fail"]
    warned = [check["id"] for check in checks if check["status"] == "warn"]
    return {
        "schema": SCHEMA,
        "package": {"path": str(package_dir), "digest": digest, "assets": sorted(assets), "seats": list(seats)},
        "checks": checks,
        "summary": {"passed": len(checks) - len(failed) - len(warned), "warned": warned, "failed": failed},
        "limits": list(LIMITS),
    }


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True, help="候选包目录")
    parser.add_argument("--patches", type=Path, default=None, help="产生该包的补丁文件，用于回放校验")
    parser.add_argument("--evidence", type=Path, default=None, help="证据文件，用于统计覆盖度")
    parser.add_argument("--json", type=Path, default=None, help="把报告写到该路径")
    parser.add_argument("--parent", type=Path, default=None, help="非首轮候选的父包目录")
    parser.add_argument("--cases", type=Path, default=None, help="场景定义，默认 app/evaluation/agent/customer_scenarios.json")
    args = parser.parse_args(argv)

    from app.evaluation.agent.customer_scenarios import load_cases

    cases = load_cases() if args.cases is None else _load(args.cases)["scenarios"]
    truths = [case.get("ground_truth") or "" for case in cases]
    patch_doc = _load(args.patches) if args.patches else None
    patches = patch_doc.get("applied", patch_doc.get("patches")) if patch_doc is not None else None
    evidence = _load(args.evidence) if args.evidence else None
    parent_assets = package.read(args.parent)[0] if args.parent else None
    report = evaluate(args.package, patches=patches, evidence=evidence, ground_truths=truths, parent_assets=parent_assets)

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    for check in report["checks"]:
        mark = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}[check["status"]]
        print(f"{mark}  {check['id']}")
        if check["status"] != "pass":
            print(f"      {json.dumps(check['detail'], ensure_ascii=False)[:400]}")
    summary = report["summary"]
    print(f"\n通过 {summary['passed']} | 待确认 {len(summary['warned'])} | 失败 {len(summary['failed'])}")
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
