#!/usr/bin/env python3
"""Check the pinned Opengrep release against what GitHub says it published.

The agent installs Opengrep itself when it is not on ``PATH``
(``src/verinfast2/scanners/engine.py``), and trusts a download only if its
SHA-256 matches the pin in that file. This script is how a pin is checked —
run it whenever ``OPENGREP_VERSION`` or ``ASSETS`` changes, and in review:

    python scripts/check_opengrep_pins.py            # exit 1 on any mismatch
    python scripts/check_opengrep_pins.py --print    # print GitHub's values

It compares each pinned asset's size and digest with the ``size`` and
``digest`` GitHub's releases API reports for that tag. GitHub computes those
digests itself when the asset is uploaded, so they are an independent check
on pins taken by hashing a download. Set ``GITHUB_TOKEN`` to avoid the
unauthenticated rate limit.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from verinfast2.scanners.engine import ASSETS, OPENGREP_VERSION  # noqa: E402

API = "https://api.github.com/repos/opengrep/opengrep/releases/tags/{tag}"


def published_assets(tag: str) -> dict[str, dict]:
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    response = httpx.get(API.format(tag=tag), headers=headers, timeout=30.0)
    response.raise_for_status()
    return {a["name"]: a for a in response.json()["assets"]}


def mismatches(published: dict[str, dict]) -> list[str]:
    """Every way the pins disagree with *published*, for a human."""
    problems = []
    for key, asset in ASSETS.items():
        found = published.get(asset.name)
        if found is None:
            problems.append(f"{key}: {asset.name} is not on release {OPENGREP_VERSION}")
            continue
        if found.get("size") != asset.size:
            problems.append(
                f"{asset.name}: pinned size {asset.size}, published {found.get('size')}"
            )
        digest = found.get("digest") or ""
        if digest != f"sha256:{asset.sha256}":
            problems.append(
                f"{asset.name}: pinned sha256:{asset.sha256}, "
                f"published {digest or 'no digest'}"
            )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--print", action="store_true", help="print GitHub's values")
    args = parser.parse_args()

    published = published_assets(OPENGREP_VERSION)
    if args.print:
        for name, asset in sorted(published.items()):
            print(f"{name}\t{asset.get('size')}\t{asset.get('digest')}")
    problems = mismatches(published)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"all {len(ASSETS)} Opengrep {OPENGREP_VERSION} pins match GitHub")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
