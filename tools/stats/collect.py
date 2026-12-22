#!/usr/bin/env python3
"""Collect download and repository stats for every module in the registry.

    python3 tools/stats/collect.py [--root .] [--now 2026-12-22T03:17:00Z]

Reads the registry (modules/*/metadata.json, modules/*/*/source.json and
site/catalog.json), asks the GitHub API about the release asset each version
points at, appends one snapshot line to stats/history.jsonl and rewrites
stats/latest.json from the whole history. It only reads from GitHub; it never
downloads an artifact, so running it does not move the counts it measures.

Standard library only, so it runs on a hosted Actions runner, which cannot build
Rattle. The site generator (tools/site, tools/render) reads stats/latest.json at
render time and is the only consumer.

A token is optional. It is read from GITHUB_TOKEN or GH_TOKEN and only raises
the rate limit (60 requests an hour without one, 1000 or 5000 with); a run makes
about three requests per module.

What a "download" is: GitHub's `download_count` for the release asset that
source.json names. For a mirrored module that asset is on this repository's
`mirror-*` releases, so the count is downloads from our mirror only, never the
upstream project's.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SCHEMA = 1
WINDOW_DAYS = 30
DEFAULT_REGISTRY = "papaonlegs/rattle-registry"
API_ROOT = "https://api.github.com"

RELEASE_URL = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
    r"/releases/download/(?P<tag>[^/]+)/(?P<asset>[^/]+)$"
)


# ---- time --------------------------------------------------------------------

def parse_time(text: str) -> dt.datetime:
    """An RFC 3339 UTC timestamp as GitHub writes it (`...Z`)."""
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def format_time(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- the GitHub API ------------------------------------------------------------

class Api:
    """Read-only GET against api.github.com. Returns parsed JSON, or None on 404."""

    def __init__(self, token: str | None = None, root: str = API_ROOT):
        self.token = token
        self.root = root
        self.requests = 0

    def get(self, path: str):
        req = urllib.request.Request(self.root + path)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "rattle-registry-stats")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        self.requests += 1
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise


class FixtureApi:
    """Recorded responses, for tests: one JSON file per request path.

    The file name is the path with every character outside [A-Za-z0-9._-]
    replaced by `_`, so `/repos/o/r/releases/tags/v1` is
    `_repos_o_r_releases_tags_v1.json`. A missing file is a 404.
    """

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.requests = 0
        self.seen: list[str] = []

    @staticmethod
    def file_for(path: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]", "_", path) + ".json"

    def get(self, path: str):
        self.requests += 1
        self.seen.append(path)
        f = self.directory / self.file_for(path)
        if not f.exists():
            return None
        return json.loads(f.read_text())


# ---- the registry --------------------------------------------------------------

def read_registry(root: Path) -> list[dict]:
    """Every module with its versions in published order, plus catalogue fields."""
    catalog = {}
    cat_file = root / "site" / "catalog.json"
    if cat_file.exists():
        catalog = json.loads(cat_file.read_text()).get("modules", {})

    out = []
    for mdir in sorted(p for p in (root / "modules").iterdir() if p.is_dir()):
        meta = json.loads((mdir / "metadata.json").read_text())
        entry = catalog.get(mdir.name, {})
        versions = []
        for v in meta.get("versions", []):
            src_file = mdir / v / "source.json"
            if not src_file.exists():
                continue
            src = json.loads(src_file.read_text())
            versions.append({"version": v, "url": src.get("url", ""),
                             "integrity": src.get("integrity", "")})
        out.append({
            "name": mdir.name,
            "repo": entry.get("repo", ""),
            "mirror": bool(entry.get("mirror_pin") or entry.get("mirror")),
            "versions": versions,
        })
    return out


def integrity_hex(integrity: str) -> str | None:
    """`sha256-<base64>` as lowercase hex, or None if it is not that shape."""
    if not integrity.startswith("sha256-"):
        return None
    try:
        raw = base64.b64decode(integrity[len("sha256-"):], validate=True)
    except ValueError:
        return None
    return raw.hex() if len(raw) == 32 else None


def digest_verdict(integrity: str, digest: str | None) -> str:
    """Whether GitHub's own sha256 of the asset agrees with the recorded integrity.

    "match", "mismatch", or "unknown" when GitHub reports no digest (assets
    uploaded before it started computing them) or the integrity is malformed.
    """
    want = integrity_hex(integrity)
    if not digest or not digest.startswith("sha256:") or want is None:
        return "unknown"
    return "match" if digest[len("sha256:"):].lower() == want else "mismatch"


# ---- one snapshot ---------------------------------------------------------------

def first_party(module: dict, registry_owner: str) -> bool:
    """Ours: the upstream repo is under this registry's owner and is not a mirror."""
    repo = module["repo"]
    return bool(repo) and not module["mirror"] and repo.split("/")[0] == registry_owner


def collect(api, modules: list[dict], registry: str) -> dict:
    """Ask the API about every artifact and every first-party repo.

    Returns {"assets": {"name@version": {...}}, "repos": {"owner/repo": {...}}}.
    Anything the API cannot answer is recorded as absent, never guessed.
    """
    owner = registry.split("/")[0]
    releases: dict[tuple, object] = {}
    assets: dict[str, dict] = {}
    repos: dict[str, dict] = {}

    for m in modules:
        for v in m["versions"]:
            key = m["name"] + "@" + v["version"]
            rec = {"url": v["url"], "downloads": None, "size": None, "created": None,
                   "published": None, "digest": "unknown"}
            hit = RELEASE_URL.match(v["url"])
            if hit:
                rkey = (hit["owner"], hit["repo"], hit["tag"])
                if rkey not in releases:
                    releases[rkey] = api.get("/repos/{}/{}/releases/tags/{}".format(
                        hit["owner"], hit["repo"], urllib.parse.quote(hit["tag"], safe="")))
                rel = releases[rkey]
                if isinstance(rel, dict):
                    rec["published"] = rel.get("published_at")
                    name = urllib.parse.unquote(hit["asset"])
                    for a in rel.get("assets", []):
                        if a.get("name") == name:
                            rec["downloads"] = a.get("download_count")
                            rec["size"] = a.get("size")
                            rec["created"] = a.get("created_at")
                            rec["digest"] = digest_verdict(v["integrity"], a.get("digest"))
                            break
            assets[key] = rec

        if first_party(m, owner) and m["repo"] not in repos:
            r = api.get("/repos/" + m["repo"])
            info = {"stars": None, "open_issues": None, "last_commit": None}
            if isinstance(r, dict):
                info["stars"] = r.get("stargazers_count")
                # open_issues_count counts pull requests too, so count issues alone.
                issues = api.get("/repos/{}/issues?state=open&per_page=100".format(m["repo"]))
                if isinstance(issues, list):
                    info["open_issues"] = sum(1 for i in issues if "pull_request" not in i)
                commits = api.get("/repos/{}/commits?per_page=1".format(m["repo"]))
                if isinstance(commits, list) and commits:
                    info["last_commit"] = commits[0].get("commit", {}).get("committer", {}).get("date")
            repos[m["repo"]] = info

    return {"assets": assets, "repos": repos}


def snapshot_line(now: dt.datetime, collected: dict) -> dict:
    """The line appended to history.jsonl: the counts, and nothing that is derivable."""
    return {
        "t": format_time(now),
        "downloads": {k: a["downloads"] for k, a in sorted(collected["assets"].items())
                      if a["downloads"] is not None},
    }


# ---- deriving latest.json from the history ----------------------------------------

def count_at(history: list[dict], key: str, at: dt.datetime, created: str | None):
    """The asset's count as of `at`: the last snapshot at or before it.

    Before the first snapshot that has it, the count is 0 if the asset did not
    exist yet, and unknown (None) otherwise.
    """
    best = None
    for snap in history:
        if parse_time(snap["t"]) <= at and key in snap["downloads"]:
            best = snap["downloads"][key]
    if best is not None:
        return best
    if created is not None and parse_time(created) > at:
        return 0
    return None


def earliest(history: list[dict], key: str):
    for snap in history:
        if key in snap["downloads"]:
            return snap["downloads"][key]
    return None


def day_ends(now: dt.datetime, days: int) -> list[dt.datetime]:
    """The end of each of the last `days` UTC days, oldest first; today ends now."""
    today = dt.datetime(now.year, now.month, now.day, tzinfo=dt.timezone.utc)
    ends = [today + dt.timedelta(days=1) - dt.timedelta(days=days - 1 - i) for i in range(days)]
    ends[-1] = now
    return ends


def derive(history: list[dict], collected: dict, modules: list[dict], registry: str,
           now: dt.datetime, own_traffic: dict) -> dict:
    owner = registry.split("/")[0]
    since = now - dt.timedelta(days=WINDOW_DAYS)
    ends = day_ends(now, WINDOW_DAYS)
    starts = [e - dt.timedelta(days=1) for e in ends]
    starts[-1] = ends[-2]
    own = own_traffic.get("fetches", {})

    out_mods = {}
    for m in modules:
        versions = {}
        total = 0
        total_known = False
        recent = 0
        recent_complete = True
        daily = [0] * WINDOW_DAYS
        daily_known = [True] * WINDOW_DAYS
        own_sum = 0
        for v in m["versions"]:
            key = m["name"] + "@" + v["version"]
            a = collected["assets"].get(key, {})
            n = a.get("downloads")
            own_sum += own.get(key, 0)
            v_recent = None
            if n is not None:
                total += n
                total_known = True
                base = count_at(history, key, since, a.get("created"))
                if base is None:
                    recent_complete = False
                    base = earliest(history, key) or 0
                v_recent = max(0, n - base)
                recent += v_recent
            else:
                recent_complete = False
            for i in range(WINDOW_DAYS):
                hi = count_at(history, key, ends[i], a.get("created"))
                lo = count_at(history, key, starts[i], a.get("created"))
                if hi is None or lo is None:
                    daily_known[i] = False
                else:
                    daily[i] += max(0, hi - lo)
            versions[v["version"]] = {
                "downloads": n,
                "downloads_30d": v_recent,
                "size": a.get("size"),
                "published": a.get("published"),
                "digest": a.get("digest", "unknown"),
            }

        latest_v = m["versions"][-1]["version"] if m["versions"] else None
        latest_asset = collected["assets"].get(m["name"] + "@" + latest_v, {}) if latest_v else {}
        repo = collected["repos"].get(m["repo"], {}) if first_party(m, owner) else {}
        out_mods[m["name"]] = {
            "mirror": m["mirror"],
            "first_party": first_party(m, owner),
            "downloads": total if total_known else None,
            "downloads_30d": recent if total_known else None,
            "downloads_30d_complete": recent_complete and total_known,
            "daily": [daily[i] if daily_known[i] else None for i in range(WINDOW_DAYS)],
            "own_ci_fetches": own_sum,
            "latest_version": latest_v,
            "latest_release": latest_asset.get("published"),
            "version_count": len(m["versions"]),
            "stars": repo.get("stars"),
            "open_issues": repo.get("open_issues"),
            "last_commit": repo.get("last_commit"),
            "versions": versions,
        }

    return {
        "schema": SCHEMA,
        "generated_at": format_time(now),
        "window_days": WINDOW_DAYS,
        "first_snapshot": history[0]["t"] if history else format_time(now),
        "own_traffic_cutoff": own_traffic.get("cutoff"),
        "modules": out_mods,
    }


# ---- files -------------------------------------------------------------------------

def read_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    out.sort(key=lambda s: s["t"])
    return out


def run(root: Path, api, now: dt.datetime, registry: str, write: bool = True) -> dict:
    modules = read_registry(root)
    collected = collect(api, modules, registry)
    stats_dir = root / "stats"
    history_file = stats_dir / "history.jsonl"
    history = read_history(history_file)
    line = snapshot_line(now, collected)
    history.append(line)
    history.sort(key=lambda s: s["t"])

    own_file = stats_dir / "own-traffic.json"
    own_traffic = json.loads(own_file.read_text()) if own_file.exists() else {}
    latest = derive(history, collected, modules, registry, now, own_traffic)

    if write:
        stats_dir.mkdir(exist_ok=True)
        with history_file.open("a") as f:
            f.write(json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n")
        (stats_dir / "latest.json").write_text(json.dumps(latest, indent=2, sort_keys=True) + "\n")
    return latest


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--root", default=".", help="registry checkout (default: .)")
    p.add_argument("--registry", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REGISTRY),
                   help="owner/repo of this registry; its owner's repos count as first-party")
    p.add_argument("--now", help="timestamp to record, RFC 3339 UTC (default: the clock)")
    p.add_argument("--dry-run", action="store_true", help="print latest.json, write nothing")
    args = p.parse_args(argv)

    now = parse_time(args.now) if args.now else dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    api = Api(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    latest = run(Path(args.root), api, now, args.registry, write=not args.dry_run)

    bad = [f"{name}@{v}" for name, m in latest["modules"].items()
           for v, rec in m["versions"].items() if rec["digest"] == "mismatch"]
    if args.dry_run:
        print(json.dumps(latest, indent=2, sort_keys=True))
    for name, m in sorted(latest["modules"].items()):
        print(f"  {name:14} {m['downloads']!s:>6} all-time  {m['downloads_30d']!s:>6} in 30 days",
              file=sys.stderr)
    print(f"  {api.requests} API requests", file=sys.stderr)
    if bad:
        # GitHub's own sha256 of an asset disagrees with the integrity we serve:
        # the asset was replaced after publishing. Say so loudly; the snapshot is
        # still written, because the counts are still true.
        print("error: GitHub's digest disagrees with the recorded integrity for: " + ", ".join(bad),
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
