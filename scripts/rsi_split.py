# 文件说明：按类别分层生成 RSI 数据集划分，并校验隔离、配额与指纹。
"""Build and validate the RSI dev/test/smoke split.

The split is stratified by ``category``. A flat proportional split does not fit
this corpus: 15 of 25 cases sit in one category, so a 12/8 quota necessarily
puts several more of them in dev than in test. The guarantees kept instead are
that every category with two or more cases appears on both sides, and that the
dev/test proportions of each category stay within a bounded gap.
"""
import argparse
import json
import random
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.evaluation.agent.contracts import digest  # noqa: E402

SOURCE = ROOT / "app/evaluation/agent/customer_scenarios.json"
DEFAULT_OUT = ROOT / "rsi/datasets/splits.json"

SCHEMA = "ecom.rsi.splits/v1"
DEV_RANGE = (10, 20)
TEST_RANGE = (6, 12)
SMOKE_SIZE = 3
MAX_PROPORTION_GAP = 0.25
MAX_SINGLETON_CATEGORIES = 2


class SplitError(ValueError):
    """A split that cannot be produced without violating a hard constraint."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def category_of(case):
    return case.get("category") or "未分类"


def build(cases, dev_size, test_size, seed):
    """Return ``(splits, unassigned)`` for the given quota and seed."""
    groups = {}
    for case in sorted(cases, key=lambda item: item["id"]):
        groups.setdefault(category_of(case), []).append(case["id"])

    singletons = sorted(name for name, ids in groups.items() if len(ids) == 1)
    if len(singletons) > MAX_SINGLETON_CATEGORIES:
        raise SplitError("split_category_short", ",".join(singletons))

    total = len(cases)
    required = dev_size + test_size + SMOKE_SIZE
    if total < required:
        raise SplitError("split_insufficient_cases", f"{total} < {required}")

    rng = random.Random(seed)
    pools = {}
    for name, ids in groups.items():
        shuffled = list(ids)
        rng.shuffle(shuffled)
        pools[name] = shuffled

    # Largest categories first so the dominant group absorbs the quota surplus.
    order = sorted(pools, key=lambda name: (-len(groups[name]), name))
    dev, test = [], []

    for name in order:
        pool = pools[name]
        if pool and len(dev) < dev_size:
            dev.append(pool.pop(0))
        if pool and len(test) < test_size:
            test.append(pool.pop(0))

    for name in order:
        pool = pools[name]
        while pool and len(dev) < dev_size:
            dev.append(pool.pop(0))
        while pool and len(test) < test_size:
            test.append(pool.pop(0))

    leftover = sorted(cid for pool in pools.values() for cid in pool)
    smoke = leftover[:SMOKE_SIZE]
    unassigned = leftover[SMOKE_SIZE:]
    return (
        {"smoke": sorted(smoke), "dev": sorted(dev), "test": sorted(test)},
        unassigned,
    )


def validate(payload, document):
    """Return a list of failure codes; empty means the split is usable."""
    errors = []
    cases = payload["scenarios"]
    ids = [case["id"] for case in cases]
    known = set(ids)
    if len(known) != len(ids):
        errors.append("split_duplicate_ids")
    category = {case["id"]: category_of(case) for case in cases}

    splits = document.get("splits") or {}
    smoke = list(splits.get("smoke") or [])
    dev = list(splits.get("dev") or [])
    test = list(splits.get("test") or [])
    unassigned = list(document.get("unassigned") or [])

    for name, bucket in (("smoke", smoke), ("dev", dev), ("test", test), ("unassigned", unassigned)):
        if len(set(bucket)) != len(bucket):
            errors.append(f"split_duplicate_in_{name}")
        if set(bucket) - known:
            errors.append(f"split_unknown_in_{name}")

    buckets = {"smoke": set(smoke), "dev": set(dev), "test": set(test), "unassigned": set(unassigned)}
    names = list(buckets)
    for index, left in enumerate(names):
        for right in names[index + 1:]:
            if buckets[left] & buckets[right]:
                errors.append(f"split_overlap:{left}+{right}")

    if set().union(*buckets.values()) != known:
        errors.append("split_incomplete")

    if not DEV_RANGE[0] <= len(dev) <= DEV_RANGE[1]:
        errors.append("split_dev_size")
    if not TEST_RANGE[0] <= len(test) <= TEST_RANGE[1]:
        errors.append("split_test_size")

    totals = Counter(category[i] for i in ids)
    dev_counts = Counter(category[i] for i in dev)
    test_counts = Counter(category[i] for i in test)
    for name, count in totals.items():
        if count >= 2 and (dev_counts[name] == 0 or test_counts[name] == 0):
            errors.append(f"split_category_short:{name}")

    if dev and test:
        for name in totals:
            gap = abs(dev_counts[name] / len(dev) - test_counts[name] / len(test))
            if gap > MAX_PROPORTION_GAP:
                errors.append(f"split_category_imbalance:{name}")

    if document.get("source_digest") != digest(payload):
        errors.append("split_stale")

    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev-size", type=int, default=12)
    parser.add_argument("--test-size", type=int, default=8)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--business-date", default=date.today().isoformat(),
                        help="划分假定的业务日期，供 build_suite 注入相对日期口径")
    parser.add_argument("--check", action="store_true", help="只校验现有文件，不重新生成")
    args = parser.parse_args(argv)

    if not DEV_RANGE[0] <= args.dev_size <= DEV_RANGE[1]:
        parser.error(f"--dev-size 必须在 {DEV_RANGE[0]}..{DEV_RANGE[1]}")
    if not TEST_RANGE[0] <= args.test_size <= TEST_RANGE[1]:
        parser.error(f"--test-size 必须在 {TEST_RANGE[0]}..{TEST_RANGE[1]}")

    try:
        payload = json.loads(args.source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"split_source_unreadable: {error}", file=sys.stderr)
        return 1

    if args.check:
        if not args.out.is_file():
            print("split_missing", file=sys.stderr)
            return 1
        document = json.loads(args.out.read_text(encoding="utf-8"))
    else:
        try:
            splits, unassigned = build(payload["scenarios"], args.dev_size, args.test_size, args.seed)
        except SplitError as error:
            print(error.code, file=sys.stderr)
            return 1
        document = {
            "schema": SCHEMA,
            "source": args.source.resolve().relative_to(ROOT).as_posix()
            if args.source.resolve().is_relative_to(ROOT) else str(args.source),
            "source_digest": digest(payload),
            "business_date": args.business_date,
            "splits": splits,
            "unassigned": unassigned,
            "online_samples": [],
        }

    errors = validate(payload, document)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    if not args.check:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    summary = {name: len(value) for name, value in document["splits"].items()}
    summary["unassigned"] = len(document.get("unassigned") or [])
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
