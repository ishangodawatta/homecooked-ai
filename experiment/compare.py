"""Temporary: a table of both results. Fails if the new version failed a check."""

import json
import sys

old, new = (json.load(open(path))["results"] for path in sys.argv[1:])
print("| Check | httpx | HTTPX2 |\n| --- | --- | --- |")
for name in {**old, **new}:
    print("|", name, "|", *(" | ".join({True: "pass", False: "FAIL", None: "not run"}[r.get(name)]
                                      for r in (old, new)),), "|")
sys.exit(not (new and all(new.values()) and new.keys() >= old.keys()))
