"""Partition the complete unittest discovery without dropping or duplicating cases."""

import argparse
import json
import sys
import unittest
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# These measured integration modules must not share one CI worker.
HEAVY = (
    "test_aggregate_dependencies",
    "test_aggregate_final_publication",
    "test_aggregate_refresh",
)


def cases(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        else:
            yield test


def partition(suite, count):
    groups = defaultdict(list)
    for test in cases(suite):
        groups[type(test).__module__].append(test)
    buckets = [[] for _ in range(count)]
    heavy = [name for name in HEAVY if name in groups]
    for names in (heavy, sorted(set(groups) - set(heavy))):
        for index, name in enumerate(names):
            buckets[index % count].extend(groups[name])
    return [unittest.TestSuite(bucket) for bucket in buckets]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument(
        "--list", action="store_true", help="Print selected module/case counts only"
    )
    args = parser.parse_args()
    if not 1 <= args.shards <= 16 or not 0 <= args.shard < args.shards:
        parser.error("Require 1..16 shards and a zero-based shard index within that count")
    sys.path.insert(0, str(ROOT))
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    selected = partition(suite, args.shards)[args.shard]
    if not selected.countTestCases():
        parser.error("Refusing an empty test shard")
    modules = defaultdict(int)
    for test in cases(selected):
        modules[type(test).__module__] += 1
    print(
        json.dumps(
            {
                "shard": args.shard,
                "shards": args.shards,
                "cases": selected.countTestCases(),
                "modules": dict(modules),
            }
        ),
        flush=True,
    )
    if not args.list:
        result = unittest.TextTestRunner(verbosity=2).run(selected)
        return 0 if result.wasSuccessful() else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
