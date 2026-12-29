"""Tendances (bot/trends.py), réévaluation des signaux (bot/signals.py), profils FxTwitter (2026.12.28-1)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider, trends as TR, tweets as TW  # noqa: E402
from bot.signals import SignalWatch, count_measured, next_level  # noqa: E402


class TrendTest(unittest.TestCase):
    def test_counts_without_future(self):
        i = TR.TrendIndex()
        for k, (t, a) in enumerate([(1000, "a"), (1100, "b"), (9000, "c")]):
            i.add(f"m{k}", t, "Frog King", "FROG", a)
        i.fates["m0"] = (2900, {"x2": True, "migrated": False, "dead": False})
        f = i.features("m1", 1100, 1120, "Frog King", "FROG")
        self.assertEqual((f["tend_6h"], f["tend_connus"]), (1, 0))      # m2 (futur) et issue de m0 invisibles
        f = i.features("z", 9500, 9520, "frog", "X")
        self.assertEqual((f["tend_6h"], f["tend_x2"], f["tend_auteurs_6h"]), (3, 1, 3))

    def test_serial_launcher_flagged(self):
        i = TR.TrendIndex()
        now = time.time()
        for k in range(6):
            i.add(f"m{k}", now - 60 * k, "Cool Credit", "LP", "solo")
        rows = i.report(now)["termes"]
        self.assertTrue(rows and all(r["serie"] for r in rows))

    def test_build_from_files(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            (Path(d) / "decisions.jsonl").write_text(json.dumps(
                {"date": now, "mint": "A", "age": 20, "name": "Cat", "symbol": "CAT"}) + "\n", encoding="utf-8")
            (Path(d) / "outcomes.jsonl").write_text(json.dumps(
                {"date": now, "mint": "A", "verdict": "mort", "tweet": {"donnees": {
                    "id": "1", "texte": "hello moon", "auteur": {"pseudo": "u"}}}}) + "\n", encoding="utf-8")
            i = TR.build_index(Path(d))
            self.assertIn("cat", i.by_term)
            self.assertIn("1", i.tweets)


class SignalTest(unittest.TestCase):
    def test_levels(self):
        self.assertEqual([next_level(x) for x in (0, 300, 600, 1200, 2400)], [300, 600, 1200, 2400, 3600])

    def test_proposed_only_when_proven_twice_then_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            name = decider.TREND_FEATURES[0][0]

            def write(n):
                rows = [{"date": "2026-12-27 10:00:00", "mint": "first", "s": {"tw_type": 1}}]
                rows += [{"date": "2026-12-28 10:00:00", "mint": f"m{k}", "s": {"tw_type": 1}} for k in range(n)]
                (p / "outcomes.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
            w = SignalWatch(p, cfg_getter=None, run=lambda: {name: {"prouve": True, "gain_top20_pts": 1.0}})
            write(300)
            self.assertEqual(count_measured(p / "outcomes.jsonl"), 300)
            w.check()
            self.assertEqual(w.status()["proposes"], [])
            self.assertFalse(w.accept(name))
            self.assertEqual(len(decider.accepted_features(p)), len(decider.FEATURES))
            write(600)
            w.check()
            self.assertEqual([x["nom"] for x in w.status()["proposes"]], [name])
            self.assertTrue(w.accept(name))
            self.assertEqual(decider.accepted_features(p)[-1][0], name)
            w.accept(name, False)
            self.assertEqual(len(decider.accepted_features(p)), len(decider.FEATURES))


class ProfileTest(unittest.TestCase):
    def test_falls_back_to_old_profile_address(self):
        calls = []

        def fetch(path):
            calls.append(path)
            if path.startswith("/2/"):
                return 404, {"code": 404}
            return 200, {"user": {"screen_name": "Bob", "followers": 5}}
        w = TW.TweetWatch(fetch=fetch)
        w._read("@bob")
        self.assertEqual(calls, ["/2/profile/bob", "/bob"])
        self.assertEqual(w.readings["@bob"]["data"]["auteur"]["abonnes"], 5)

    def test_refused_profile_is_not_cached_as_missing(self):
        w = TW.TweetWatch(fetch=lambda p: (403, {"message": "no"}))
        w._read("@bob")
        self.assertNotIn("@bob", w.readings)
        self.assertEqual(w.stats["echecs"], 1)


if __name__ == "__main__":
    unittest.main()
