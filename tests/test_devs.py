"""Passé du créateur : lecture pump.fun, classes, effet sur l'IA (bot/devs.py, 2026.12.31-4)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider as D, devs as V, situations as T  # noqa: E402

T0 = 1_798_000_000.0
DAY = 86400


def coin(age, migrated=False, mint="m", program="pump"):
    return {"created_timestamp": (T0 - age) * 1000, "complete": migrated, "mint": mint, "program": program}


def pump(coins, count=None):
    return lambda c, off: (200, {"count": len(coins) if count is None else count, "coins": coins[off:off + 50]})


class ComputeTest(unittest.TestCase):
    def rec(self, *coins, n=None):
        return {"n": len(coins) if n is None else n, "coins": [list(c) for c in coins]}

    def test_only_the_past_counts(self):
        r = self.rec((T0, 0, "moi"), (T0 - DAY, 1, "a"), (T0 - 2 * DAY, 0, "b"), (T0 + 500, 1, "futur"), (T0 - 600, 1, "recent"))
        self.assertEqual(V.compute(r, T0, "moi"), {"dev_lances": 3, "dev_migres": 1, "dev_migres_pct": 33.3})

    def test_first_coin_and_unknown(self):
        self.assertEqual(V.compute(self.rec((T0, 0, "moi")), T0, "moi"), {"dev_lances": 0, "dev_migres": 0})
        self.assertEqual(V.compute(self.rec(), T0, "moi"), {})                            # pas encore listé : on ne sait pas
        self.assertEqual(V.compute(self.rec(), T0, "moi", backfill=True)["dev_lances"], 0)  # coins morts retirés depuis

    def test_more_than_200_coins(self):
        r = {"n": 4000, "coins": [[T0 - DAY, 1]] * 2 + [[T0 - DAY, 0]] * 98 + [[T0 + DAY, 0]] * 100}
        f = V.compute(r, T0)
        self.assertEqual((f["dev_lances"], f["dev_migres"], f["dev_migres_pct"]), (2000, 2, 0.1))

    def test_classes(self):
        c = [T.dev_class({"dev_lances": n, "dev_migres": m}) for n, m in ((0, 0), (3, 0), (40, 0), (40, 2), (40, 5), (65, 65), (1, 1))]
        self.assertEqual(c, ["dev_nouveau", "dev_peu", "dev_serie", "dev_rare", "dev_migre", "dev_usine", "dev_migre"])
        self.assertIsNone(T.dev_class({}))


class ReadTest(unittest.TestCase):
    def test_live_read_then_features(self):
        w = V.DevWatch(None, fetch=pump([coin(0, mint="moi"), coin(DAY, True, "a"), coin(DAY, mint="b", program="meteora_dbc")]))
        self.assertEqual(w.features("dev", "moi", T0, T0 + 1), {})
        self.assertTrue(w.step(T0 + 2))
        self.assertEqual(w.features("dev", "moi", T0, T0 + 3), {"dev_lances": 1, "dev_migres": 1, "dev_migres_pct": 100.0})
        self.assertFalse(w.step(T0 + 4))                     # pas relu tout de suite
        w.features("dev", "x", T0, T0 + 3 + V.REFRESH_SEC)
        self.assertIn("dev", w.queue)

    def test_pages(self):
        seen = []
        coins = [coin(DAY + i, mint=str(i)) for i in range(500)]
        w = V.DevWatch(None, fetch=lambda c, off: (seen.append(off), pump(coins)(c, off))[1])
        w._stop.wait = lambda s: None
        r = w.read("dev", T0)
        self.assertEqual((seen, r["n"], len(r["coins"])), ([0, 50, 100, 150], 500, 200))

    def test_failures_pause_and_stay_unknown(self):
        w = V.DevWatch(None, fetch=lambda c, off: (429, None))
        w.features("dev", "moi", T0, T0)
        w.step(T0)
        self.assertGreater(w.pause_until, T0)
        self.assertEqual(w.features("dev", "moi", T0, T0 + 1), {})
        self.assertFalse(w.step(T0 + 1))
        w = V.DevWatch(None, fetch=lambda c, off: (200, {"autre": 1}))      # format changé
        self.assertIsNone(w.read("dev", T0))

    def test_backfill_after_live_and_resumed(self):
        with tempfile.TemporaryDirectory() as d:
            order = []
            w = V.DevWatch(Path(d), fetch=lambda c, off: (order.append(c), pump([coin(DAY, True)])(c, off))[1])
            w.todo, asked = ["vieux"], []
            w.on_done = lambda: asked.append(1)
            w.features("direct", "moi", T0, T0)
            for i in range(3):
                w.step(T0 + 5 * i)
            self.assertEqual((order, asked), (["direct", "vieux"], [1]))
            idx = V.load_index(d)
            self.assertEqual((list(idx), idx["vieux"]["coins"], w.status()["reste"]), (["vieux"], [[round(T0 - DAY), 1]], 0))

    def test_old_row(self):
        date = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T0 + 20))
        r = {"mint": "moi", "date": date, "features": {"age": 20}, "snapshots": {"20": {}}}
        idx = {"dev": {"lu": T0 + DAY, "n": 2, "coins": [[T0, 0], [T0 - DAY, 1]]}}
        self.assertEqual(V.of_row(r, idx, {"moi": "dev"})["dev_migres"], 1)
        self.assertEqual(V.of_row(r, idx, {}), {})
        self.assertEqual(V.of_row({**r, "snapshots": {"20": {"dev_lances": 4}}}, idx, {"moi": "dev"}), {})


class LearnTest(unittest.TestCase):
    def fit(self, dev, base, gain=-2.0, days=12, n=60):
        f, nets, dates = [], [], []
        for photo, b, g in (({}, -10.0, -2.0), (dev, base, gain)):
            for i in range(n):
                f.append(photo)
                nets.append({"standard": b + i % 3, **{t: b + i % 3 + (g if t == "x1,7" else -5.0) for t in T.TARGETS}})
                dates.append(f"2026-12-{10 + i % days} 10:00:00")
        return T.fit(f, nets, [{}] * len(f), dates, lambda day, idx: [-9.0] * len(idx))

    def test_good_and_bad_creators(self):
        good = {"dev_lances": 10, "dev_migres": 3}
        plan = self.fit(good, 5.0, gain=4.0)
        p = T.pick(plan, good, {})
        self.assertGreater(p["bonus"], 5)
        self.assertEqual((p["dev"]["cle"], p["cible"]), ("dev_migre", "x1,7"))
        bad = {"dev_lances": 50, "dev_migres": 0}
        self.assertLess(T.pick(self.fit(bad, -30.0), bad, {})["bonus"], -5)
        self.assertEqual(T.pick(plan, bad, {})["bonus"], 0.0)       # classe sans assez de coins : aucun effet
        self.assertIsNone(T.pick(plan, {}, {})["dev"])

    def test_noise_changes_nothing(self):
        self.assertEqual(self.fit({"dev_lances": 50, "dev_migres": 0}, -10.0)["situations"]["dev_serie"]["bonus"], 0.0)
        self.assertEqual(self.fit({"dev_lances": 50, "dev_migres": 0}, -30.0, n=20)["situations"]["dev_serie"]["bonus"], 0.0)

    def test_penalty_applies_to_every_exit(self):
        with tempfile.TemporaryDirectory() as d:
            x = D.Decider(Path(d))
            flat = {"mean": [0.0] * len(D.FEATURES), "std": [1.0] * len(D.FEATURES)}
            x.models = {n: D.Linear({**flat, "w": [0.0] * (2 * len(D.FEATURES)) + [v]})
                        for n, v in (("rapide", -4.0), ("standard", -3.0), ("coureur", -4.0))}
            x.explore = -5.0
            x.plan = {"limites": None, "situations": {"normal": {"cible": "standard", "bonus": 0.0},
                                                      "dev_serie": {"cible": "standard", "bonus": -8.0}}}
            self.assertTrue(x.decide({"dev_lances": 0, "dev_migres": 0})["buy"])
            self.assertFalse(x.decide({"dev_lances": 50, "dev_migres": 0})["buy"])


if __name__ == "__main__":
    unittest.main()
