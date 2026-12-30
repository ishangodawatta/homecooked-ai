#!/usr/bin/env python3
"""Temporary experiment: judge the probe's results for the new version, beside
those of the old one. compare.py OLD.json NEW.json"""

import json
import sys

old, new = (json.load(open(p, encoding="utf-8")) for p in sys.argv[1:3])
failed = 0
for name in old["checks"].keys() | new["checks"].keys():
    a, b = (r["checks"].get(name, [False, "missing"]) for r in (old, new))
    failed += not b[0]
    if not (a[0] and b[0]):
        print(f"{'FAIL' if not b[0] else 'OLD VERSION FAILS'} {name}\n  old {a}\n  new {b}")
for name in old["same"].keys() | new["same"].keys():
    a, b = old["same"].get(name), new["same"].get(name)
    if a != b:
        failed += 1
        print(f"FAIL not the same: {name}\n  old {a}\n  new {b}")
print("\nRecorded")
for name, a in old["notes"].items():
    b = new["notes"].get(name)
    print(f"{'same   ' if a == b else 'DIFFERS'} {name}\n  old {a}" + ("" if a == b else f"\n  new {b}"))
print(f"\n{'FAILED' if failed else 'PASSED'}: {len(new['checks'])} checks, "
      f"{len(new['same'])} comparisons, {failed} failed")
sys.exit(bool(failed))
