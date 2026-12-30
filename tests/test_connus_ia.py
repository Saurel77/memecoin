"""Traders connus : ce que l'IA en fait toute seule (decider.fit_known, 2026.12.31-2)."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider as D  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.kols import of_row  # noqa: E402
from bot.profiles import ProfileStore  # noqa: E402

CONF = Path(__file__).resolve().parents[1] / "conf"
DECU = "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"


def data(gain, n=40, days=8, base=-20.0):
    """n coins avec un trader connu (« standard » = base, x1,7 = base + gain(i)) parmi 400 autres à −20 %."""
    feats, ys, known, dates = [], [], [], []
    for i in range(400 + n):
        k = i >= 400
        feats.append({"mcap_usd": 4000 + i % 7 * 500, "buyers": 10 + i % 5})
        y = base if k else -20.0
        ys.append({e: y for e in D.EXITS})
        known.append({"standard": y, "connu x1,7": y + gain(i), "connu x2": y - 5} if k else None)
        dates.append(f"2026-12-{10 + i % days} 10:00:00")
    return feats, ys, known, dates


class FitTest(unittest.TestCase):
    def test_higher_target_only_when_clearly_better(self):
        self.assertEqual(D.fit_known(*data(lambda i: 8.0))["sortie"], "connu x1,7")
        self.assertEqual(D.fit_known(*data(lambda i: 40.0 if i % 8 == 0 else -5.0))["sortie"], "standard")
        self.assertEqual(D.fit_known(*data(lambda i: -3.0))["sortie"], "standard")

    def test_bonus_can_be_negative_and_is_reduced(self):
        good = D.fit_known(*data(lambda i: -1.0, base=0.0))["bonus"]
        bad = D.fit_known(*data(lambda i: -1.0, base=-40.0))["bonus"]
        self.assertTrue(0 < good < 20 and -20 < bad < 0, (good, bad))

    def test_too_few_coins_changes_nothing(self):
        for r in (D.fit_known(*data(lambda i: 8.0, n=20)), D.fit_known(*data(lambda i: 8.0, days=4))):
            self.assertEqual((r["sortie"], r["bonus"]), ("standard", 0.0))


class DecideTest(unittest.TestCase):
    def decider(self, d, **known):
        x = D.Decider(Path(d))
        flat = {"mean": [0.0] * len(D.FEATURES), "std": [1.0] * len(D.FEATURES)}

        def model(v):
            return D.Linear({**flat, "w": [0.0] * (2 * len(D.FEATURES)) + [v]})
        x.models = {"rapide": model(-9.0), "standard": model(-10.0), "coureur": model(-12.0)}
        x.explore, x.known = -5.0, known
        return x

    def test_only_coins_with_a_known_trader_change(self):
        with tempfile.TemporaryDirectory() as d:
            x = self.decider(d, sortie="connu x1,7", bonus=6.0)
            self.assertEqual((x.decide({"kol_n": 0})["sortie"], x.decide({})["buy"]), ("rapide", False))
            r = x.decide({"kol_n": 1, "kol_noms": ["decu"]})
            self.assertEqual((r["sortie"], r["esperance"], r["buy"], r["mode"]), ("connu x1,7", -4.0, True, "exploration"))
            x.known = {"sortie": "standard", "bonus": -8.0}
            self.assertFalse(x.decide({"kol_n": 1})["buy"])

    def test_exit_changes_target_never_the_stop(self):
        with tempfile.TemporaryDirectory() as d:              # copie : ProfileStore peut réécrire les réglages
            shutil.copytree(CONF, Path(d) / "conf")
            cfg = ProfileStore(Path(d) / "conf").load(5)
        a, b = D.exit_cfg(cfg, "standard"), D.exit_cfg(cfg, "connu x1,7")
        self.assertEqual(b.exit.take_profit_multiple, 1.7)
        self.assertEqual({k: v for k, v in a.to_dict()["exit"].items() if k != "take_profit_multiple"},
                         {k: v for k, v in b.to_dict()["exit"].items() if k != "take_profit_multiple"})
        high = cfg.to_dict()
        high["exit"]["take_profit_multiple"] = 1.8           # profil déjà à x1,8 : jamais ramené à x1,7
        self.assertEqual(set(D.kol_policies(Config(high))), {"connu x2"})

    def test_accepted_known_trader_signal_reloads(self):
        with tempfile.TemporaryDirectory() as d:
            name = D.KOL_FEATURES[0][0]
            for feats in ([name], ["signal supprimé"]):
                (Path(d) / "decider.json").write_text(json.dumps({"features": feats, "models": {}}), encoding="utf-8")
                self.assertFalse(D.Decider(Path(d)).ready)


class RowTest(unittest.TestCase):
    def test_old_coins_read_from_raw_trades(self):
        names = {DECU: "decu"}
        r = {"brut": {"age_fin": 45, "portefeuilles": ["x", DECU], "debut": [],
                      "trades": [[1, 0, 1, 1.0, 5], [12, 1, 1, 2.0, 5], [30, 1, -1, 1.0, 5]]}}
        self.assertEqual(of_row(r, names), {"kol_n": 1, "kol_sol": 2.0, "kol_vendu": 0})     # vente à 30 s : pas encore vue
        self.assertEqual(of_row({"snapshots": {"20": {"kol_n": 2}}, **r}, names)["kol_n"], 2)
        self.assertIsNone(of_row({}, names))


if __name__ == "__main__":
    unittest.main()
