#!/usr/bin/env python3
"""Count how many times this repository's own CI fetched each artifact.

    python3 tools/stats/own_ci.py [--root .] [--cutoff 2026-12-22] > stats/own-traffic.json

Before the integrity job cached artifacts, every run of it downloaded every
artifact listed at the commit it ran on, and each of those downloads raised the
public download count. This lists the repository's workflow runs created before
the cutoff, skips the ones that never ran (`action_required`, `skipped`,
`cancelled` before starting), and for each remaining run counts the source.json
entries present at its head commit — read from git, so the checkout must have
every run's commit (`git fetch origin '+refs/pull/*/head:refs/remotes/pr/*'`).

It is a measurement of CI only. Downloads by the maintainers' own Bazel builds,
`tools/validate --artifacts` runs and manual curl fetches are not in any log
this script can read, and are not counted here.

Read-only: GitHub API GETs and `git show`. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collect import Api, DEFAULT_REGISTRY  # noqa: E402

NEVER_RAN = {"action_required", "skipped", "cancelled", "startup_failure"}


def entries_at(root: Path, sha: str) -> list[tuple[str, str]] | None:
    got = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "--name-only", sha, "modules"],
        capture_output=True, text=True)
    if got.returncode != 0:
        return None
    names = got.stdout.split()
    out = []
    for path in names:
        if path.endswith("/source.json"):
            parts = path.split("/")
            out.append((parts[1], parts[2]))
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--root", default=".")
    p.add_argument("--registry", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REGISTRY))
    p.add_argument("--cutoff", required=True, help="YYYY-MM-DD; runs created before it count")
    p.add_argument("--workflow", default="ci.yml")
    args = p.parse_args(argv)

    api = Api(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    runs, page = [], 1
    while True:
        r = api.get("/repos/{}/actions/workflows/{}/runs?per_page=100&page={}".format(
            args.registry, args.workflow, page))
        batch = (r or {}).get("workflow_runs", [])
        runs += batch
        if len(batch) < 100:
            break
        page += 1

    fetches: dict[str, int] = {}
    counted = 0
    missing: list[str] = []
    for run in runs:
        if run["created_at"][:10] >= args.cutoff or run.get("conclusion") in NEVER_RAN:
            continue
        found = entries_at(Path(args.root), run["head_sha"])
        if found is None:
            missing.append(run["head_sha"])
            continue
        counted += 1
        for name, version in found:
            key = name + "@" + version
            fetches[key] = fetches.get(key, 0) + 1

    json.dump({
        "cutoff": args.cutoff,
        "runs_counted": counted,
        "method": "CI runs of {} created before the cutoff that started, times the "
                  "source.json entries at each run's head commit. CI only: the "
                  "maintainers' own builds and test fetches are not included.".format(args.workflow),
        "fetches": dict(sorted(fetches.items())),
    }, sys.stdout, indent=2)
    if missing:
        print("warning: {} run(s) skipped, commit not in this checkout: {}".format(
            len(missing), " ".join(sorted(set(missing)))), file=sys.stderr)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
