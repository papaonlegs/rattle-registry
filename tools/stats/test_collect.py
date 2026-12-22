"""Tests for collect.py against recorded GitHub API responses.

    python3 -m unittest discover -s tools/stats -v

testdata/api holds real responses recorded from api.github.com on 2026-12-22
(uploader, author and committer details stripped). testdata/registry is a
three-module registry: rattle_crypto (first party, three versions), coilson
(mirrored) and brand_new (first party, no release yet, so every request about
it is a 404).
"""

import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import collect  # noqa: E402

API = HERE / "testdata" / "api"
REGISTRY = HERE / "testdata" / "registry"
NOW = collect.parse_time("2026-12-22T09:00:00Z")
REG = "papaonlegs/rattle-registry"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "registry"
        shutil.copytree(REGISTRY, self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_once(self, now=NOW, api=None):
        return collect.run(self.root, api or collect.FixtureApi(API), now, REG)


class Collect(Fixture):
    def test_counts_come_from_the_named_asset(self):
        latest = self.run_once()
        crypto = latest["modules"]["rattle_crypto"]
        self.assertEqual(crypto["versions"]["0.1.0"]["downloads"], 39)
        self.assertEqual(crypto["versions"]["0.2.0"]["downloads"], 43)
        self.assertEqual(crypto["versions"]["0.3.0"]["downloads"], 38)
        self.assertEqual(crypto["downloads"], 39 + 43 + 38)
        self.assertEqual(crypto["versions"]["0.3.0"]["size"], 11884)

    def test_the_mirror_counts_only_its_own_asset(self):
        # mirror-2026.12.21 carries coilson and curdle; coilson must not pick up
        # curdle's count.
        latest = self.run_once()
        coilson = latest["modules"]["coilson"]
        self.assertTrue(coilson["mirror"])
        self.assertFalse(coilson["first_party"])
        self.assertEqual(coilson["downloads"], 29)
        # Repository stats are for first-party modules only.
        self.assertIsNone(coilson["stars"])
        self.assertIsNone(coilson["last_commit"])

    def test_first_party_repo_stats(self):
        crypto = self.run_once()["modules"]["rattle_crypto"]
        self.assertTrue(crypto["first_party"])
        self.assertEqual(crypto["stars"], 0)
        self.assertEqual(crypto["open_issues"], 0)
        self.assertEqual(crypto["last_commit"], "2026-12-21T16:14:48Z")
        self.assertEqual(crypto["latest_version"], "0.3.0")
        self.assertEqual(crypto["latest_release"], "2026-12-21T15:49:32Z")
        self.assertEqual(crypto["version_count"], 3)

    def test_a_module_with_no_release_is_unknown_not_zero(self):
        new = self.run_once()["modules"]["brand_new"]
        self.assertIsNone(new["downloads"])
        self.assertIsNone(new["downloads_30d"])
        self.assertFalse(new["downloads_30d_complete"])
        self.assertIsNone(new["versions"]["0.1.0"]["downloads"])
        self.assertIsNone(new["stars"])  # the repo 404s too

    def test_digest_is_checked_against_integrity(self):
        latest = self.run_once()
        for v in ("0.1.0", "0.2.0", "0.3.0"):
            self.assertEqual(latest["modules"]["rattle_crypto"]["versions"][v]["digest"], "match")
        self.assertEqual(latest["modules"]["coilson"]["versions"]["0.1.2"]["digest"], "match")

    def test_a_replaced_asset_is_a_mismatch(self):
        src = self.root / "modules/coilson/0.1.2/source.json"
        s = json.loads(src.read_text())
        s["integrity"] = "sha256-" + "A" * 43 + "="
        src.write_text(json.dumps(s))
        latest = self.run_once()
        self.assertEqual(latest["modules"]["coilson"]["versions"]["0.1.2"]["digest"], "mismatch")

    def test_each_release_is_asked_for_once(self):
        api = collect.FixtureApi(API)
        self.run_once(api=api)
        self.assertEqual(len(api.seen), len(set(api.seen)))

    def test_requests_are_read_only_paths(self):
        api = collect.FixtureApi(API)
        self.run_once(api=api)
        for path in api.seen:
            self.assertTrue(path.startswith("/repos/"), path)


class History(Fixture):
    def test_first_run_attributes_young_assets_to_the_window(self):
        # Every asset was created after NOW - 30 days, so its whole count falls
        # inside the window, and the 30-day figure is complete on day one.
        crypto = self.run_once()["modules"]["rattle_crypto"]
        self.assertEqual(crypto["downloads_30d"], crypto["downloads"])
        self.assertTrue(crypto["downloads_30d_complete"])

    def test_snapshots_append(self):
        self.run_once()
        self.run_once(now=NOW + dt.timedelta(days=1))
        lines = (self.root / "stats/history.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        first = json.loads(lines[0])
        self.assertEqual(first["t"], "2026-12-22T09:00:00Z")
        self.assertEqual(first["downloads"]["rattle_crypto@0.3.0"], 38)
        self.assertNotIn("brand_new@0.1.0", first["downloads"])

    def test_daily_deltas_and_the_window(self):
        later = NOW + dt.timedelta(days=40)
        history = [
            {"t": "2026-12-22T09:00:00Z", "downloads": {"m@1": 10}},
            {"t": "2027-01-15T09:00:00Z", "downloads": {"m@1": 50}},
            {"t": "2027-01-30T09:00:00Z", "downloads": {"m@1": 58}},
            {"t": "2027-01-31T09:00:00Z", "downloads": {"m@1": 70}},
        ]
        modules = [{"name": "m", "repo": "", "mirror": False,
                    "versions": [{"version": "1", "url": "", "integrity": ""}]}]
        collected = {"assets": {"m@1": {"downloads": 70, "created": "2026-12-21T00:00:00Z"}},
                     "repos": {}}
        out = collect.derive(history, collected, modules, REG, later, {})
        m = out["modules"]["m"]
        self.assertEqual(m["downloads"], 70)
        # The window opens 2027-01-01T09:00; the last snapshot before it says 10.
        self.assertEqual(m["downloads_30d"], 60)
        self.assertTrue(m["downloads_30d_complete"])
        daily = m["daily"]
        self.assertEqual(len(daily), 30)
        self.assertEqual(daily[-1], 12)   # 2027-01-31: 58 -> 70
        self.assertEqual(daily[-2], 8)    # 2027-01-30: 50 -> 58
        self.assertEqual(daily[-3], 0)    # 2027-01-29: no new snapshot, carried forward
        self.assertEqual(daily[-17], 40)  # 2027-01-15: 10 -> 50

    def test_unknown_baseline_marks_the_window_incomplete(self):
        # An asset older than the window and a history younger than it: the
        # 30-day count is a lower bound, and must say so.
        history = [{"t": "2027-01-20T00:00:00Z", "downloads": {"m@1": 100}}]
        modules = [{"name": "m", "repo": "", "mirror": False,
                    "versions": [{"version": "1", "url": "", "integrity": ""}]}]
        collected = {"assets": {"m@1": {"downloads": 130, "created": "2026-06-01T00:00:00Z"}},
                     "repos": {}}
        out = collect.derive(history, collected, modules, REG,
                             collect.parse_time("2027-01-31T00:00:00Z"), {})
        self.assertEqual(out["modules"]["m"]["downloads_30d"], 30)
        self.assertFalse(out["modules"]["m"]["downloads_30d_complete"])
        self.assertIsNone(out["modules"]["m"]["daily"][0])

    def test_counts_never_go_negative(self):
        # A re-uploaded asset starts again at 0; that is not -40 downloads.
        history = [{"t": "2027-01-01T00:00:00Z", "downloads": {"m@1": 40}},
                   {"t": "2027-01-02T00:00:00Z", "downloads": {"m@1": 0}}]
        modules = [{"name": "m", "repo": "", "mirror": False,
                    "versions": [{"version": "1", "url": "", "integrity": ""}]}]
        collected = {"assets": {"m@1": {"downloads": 0, "created": "2027-01-01T12:00:00Z"}},
                     "repos": {}}
        out = collect.derive(history, collected, modules, REG,
                             collect.parse_time("2027-01-02T00:00:00Z"), {})
        self.assertGreaterEqual(min(d for d in out["modules"]["m"]["daily"] if d is not None), 0)
        self.assertEqual(out["modules"]["m"]["downloads_30d"], 0)

    def test_own_traffic_is_summed_per_module(self):
        (self.root / "stats").mkdir()
        (self.root / "stats/own-traffic.json").write_text(json.dumps(
            {"cutoff": "2026-12-23", "fetches": {"rattle_crypto@0.1.0": 5, "rattle_crypto@0.2.0": 4,
                                                 "coilson@0.1.2": 7, "gone@1.0.0": 99}}))
        latest = self.run_once()
        self.assertEqual(latest["own_traffic_cutoff"], "2026-12-23")
        self.assertEqual(latest["modules"]["rattle_crypto"]["own_ci_fetches"], 9)
        self.assertEqual(latest["modules"]["coilson"]["own_ci_fetches"], 7)
        self.assertEqual(latest["modules"]["brand_new"]["own_ci_fetches"], 0)


class Pieces(unittest.TestCase):
    def test_release_url_pattern(self):
        hit = collect.RELEASE_URL.match(
            "https://github.com/papaonlegs/rattle-registry/releases/download/mirror-2026.12.21/coilson-0.1.2.tar.gz")
        self.assertEqual((hit["owner"], hit["repo"], hit["tag"], hit["asset"]),
                         ("papaonlegs", "rattle-registry", "mirror-2026.12.21", "coilson-0.1.2.tar.gz"))
        self.assertIsNone(collect.RELEASE_URL.match("https://example.com/x.tar.gz"))
        self.assertIsNone(collect.RELEASE_URL.match(
            "https://github.com/o/r/archive/refs/tags/v1.tar.gz"))

    def test_integrity_hex(self):
        self.assertEqual(collect.integrity_hex("sha256-" + "A" * 43 + "="), "00" * 32)
        self.assertIsNone(collect.integrity_hex("sha256:abc"))
        self.assertIsNone(collect.integrity_hex("sha256-!!!"))
        self.assertIsNone(collect.integrity_hex("sha256-AAAA"))  # 3 bytes, not 32

    def test_digest_verdicts(self):
        i = "sha256-" + "A" * 43 + "="
        self.assertEqual(collect.digest_verdict(i, "sha256:" + "00" * 32), "match")
        self.assertEqual(collect.digest_verdict(i, "sha256:" + "11" * 32), "mismatch")
        self.assertEqual(collect.digest_verdict(i, None), "unknown")

    def test_day_ends(self):
        ends = collect.day_ends(NOW, 3)
        self.assertEqual([collect.format_time(e) for e in ends],
                         ["2026-12-21T00:00:00Z", "2026-12-22T00:00:00Z", "2026-12-22T09:00:00Z"])

    def test_snapshot_omits_unknowns(self):
        line = collect.snapshot_line(NOW, {"assets": {"a@1": {"downloads": None},
                                                      "b@1": {"downloads": 3}}})
        self.assertEqual(line["downloads"], {"b@1": 3})


if __name__ == "__main__":
    unittest.main()
