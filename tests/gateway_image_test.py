#!/usr/bin/env python3
"""Whether the gateway image holds the package versions in gateway/uv.lock.

Builds the image from gateway/ under a temporary name and lists what is
installed in it, in a container without a network. Checks that every package
has its locked version, that the gateway's own dependencies are there, and that
the dev tools and uv are not. Then removes the image; the build cache stays.

Needs Docker, and the internet for the build. Run:
    python3 tests/gateway_image_test.py [docker run options, such as --label a=b]
With DOCKER_BUILDKIT=0 in the environment it uses Docker's older builder, which
leaves the images it pulled and an untagged one from the build stage behind.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import tomllib
from pathlib import Path

GATEWAY = Path(__file__).resolve().parent.parent / "gateway"
LIST = ("import importlib.metadata as m, json, shutil;"
        "print(json.dumps({'packages': {d.name: d.version for d in m.distributions()},"
        " 'uv': shutil.which('uv'), 'command': shutil.which('homecooked-ai')}))")


def normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def problems(found: dict, lock: dict, project: dict) -> list[str]:
    """What is wrong with the packages `found` in the image; empty if nothing is."""
    installed = {normal(n): v for n, v in found["packages"].items()}
    locked = {p["name"]: p["version"] for p in lock["package"]}

    def names(requirements: list[str]) -> list[str]:
        return [normal(re.split(r"[^\w.-]", r, maxsplit=1)[0]) for r in requirements]

    out = [f"{n} {v} is installed; uv.lock has {locked.get(n, 'no such package')}"
           for n, v in installed.items() if locked.get(n) != v]
    wanted = [project["project"]["name"], *names(project["project"]["dependencies"])]
    out += [f"{n} is missing" for n in wanted if n not in installed]
    out += [f"dev tool {n} is installed" for n in names(project["dependency-groups"]["dev"])
            if n in installed]
    if found["uv"]:
        out.append("uv is in the image")
    if not found["command"]:
        out.append("the homecooked-ai command is not on PATH")
    return out


def main() -> int:
    image = f"gateway-image-test:{secrets.token_hex(4)}"
    try:
        subprocess.run(["docker", "build", "--quiet", "--tag", image, str(GATEWAY)],
                       check=True, stdout=subprocess.DEVNULL, timeout=600)
        done = subprocess.run(["docker", "run", "--rm", "--network", "none", *sys.argv[1:],
                               image, "python", "-c", LIST],
                              check=True, stdout=subprocess.PIPE, text=True, timeout=60)
    except (subprocess.SubprocessError, OSError) as e:
        print(f"cannot run: {e}", file=sys.stderr)
        return 2
    finally:
        subprocess.run(["docker", "image", "rm", "--force", image],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    found = json.loads(done.stdout)
    wrong = problems(found, tomllib.loads((GATEWAY / "uv.lock").read_text()),
                     tomllib.loads((GATEWAY / "pyproject.toml").read_text()))
    for line in wrong:
        print(f"FAIL {line}")
    print(f"{'FAIL' if wrong else 'PASS'} {len(found['packages'])} packages in the image")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
