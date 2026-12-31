"""Objectif choisi par situation (bot/situations.py) et lives Twitch (bot/lives.py), 2026.12.31-3."""
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider as D, kols as K, lives as L, situations as T  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.profiles import ProfileStore  # noqa: E402

CONF = Path(__file__).resolve().parents[1] / "conf"
DECU = "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"
MINT = "4errj9sAKgpxWwmdY1HeZRF57gby4fFVQsStxBdrpump"
NEW = "So11111111111111111111111111111111111111112"


def fit(groups, days=12, predict=None):
    """groups : [(nombre, photo, contexte, base, {objectif: gain(i)})]"""
    f, n, c, d = [], [], [], []
    for count, photo, ctx, base, gains in groups:
        for i in range(count):
            f.append(photo)
            c.append(ctx)
            n.append({"standard": base, **{t: base + (gains[t](i) if t in gains else -5.0) for t in T.TARGETS}})
            d.append(f"2026-12-{10 + i % days} 10:00:00")
    return T.fit(f, n, c, d, predict)


class SituationTest(unittest.TestCase):
    def test_most_precise_situation_first(self):
        lim = [80, 300]
        self.assertEqual(T.matches({"kol_n": 2, "kol_live": 1}, {}, lim), ["connu_live", "connus_2", "connu"])
        self.assertEqual(T.matches({"kol_n": 1, "mcap_usd": 9000}, {"trades_min": 500}, lim), ["connu"])
        self.assertEqual(T.matches({"kol_n": 0, "mcap_usd": 9000}, {"trades_min": 500}, lim), ["gros"])
        self.assertEqual([T.matches({}, {"trades_min": t}, lim)[0] for t in (10, 100, 500)], ["calme", "normal", "actif"])
        self.assertEqual(T.matches({}, None, None), ["normal"])

    def test_each_situation_gets_its_own_target(self):
        r = fit([(200, {}, {"trades_min": 10}, -10.0, {}), (210, {}, {"trades_min": 100}, -10.0, {}),
                 (190, {}, {"trades_min": 900}, -10.0, {"x2,5": lambda i: 3.0, "x3": lambda i: 60.0 if i % 12 == 0 else -4.0})])
        s = r["situations"]
        self.assertEqual((s["calme"]["cible"], s["normal"]["cible"]), ("standard", "standard"))
        self.assertEqual(s["actif"]["cible"], "x2,5")       # le gain sûr, pas le plus gros en moyenne dû à un seul jour

    def test_rare_situation_follows_the_wider_one_then_its_own(self):
        known = (40, {"kol_n": 1}, {}, -15.0, {"x1,7": lambda i: 6.0})
        s = fit([known, (10, {"kol_n": 1, "kol_live": 1}, {}, -15.0, {"x2": lambda i: 9.0})])["situations"]
        self.assertEqual((s["connu"]["cible"], s["connu_live"]["cible"], s["connu_live"]["assez"]), ("x1,7", "x1,7", False))
        s = fit([known, (40, {"kol_n": 1, "kol_live": 1}, {}, -15.0, {"x2": lambda i: 9.0})])["situations"]
        self.assertEqual(s["connu_live"]["cible"], "x2")
        s = fit([(80, {"kol_n": 1}, {}, -15.0, {"x1,7": lambda i: 6.0}),
                 (30, {"kol_n": 1, "kol_live": 1}, {}, -15.0, {"x1,7": lambda i: -3.0})])["situations"]
        self.assertEqual((s["connu"]["cible"], s["connu_live"]["cible"]), ("x1,7", "standard"))    # contredit : retour au profil

    def test_few_days_change_nothing(self):
        s = fit([(300, {}, {}, -10.0, {"x1,7": lambda i: 5.0}), (40, {"kol_n": 1}, {}, -10.0, {"x1,7": lambda i: 5.0})], days=7)
        self.assertEqual((s["situations"]["normal"]["cible"], s["situations"]["connu"]["cible"]), ("standard", "x1,7"))
        s = fit([(40, {"kol_n": 1}, {}, -10.0, {"x1,7": lambda i: 5.0})], days=4)
        self.assertEqual(s["situations"]["connu"]["cible"], "standard")

    def test_bonus_only_with_a_known_trader_and_both_ways(self):
        for base, sign in ((0.0, 1), (-40.0, -1)):
            s = fit([(60, {}, {}, base, {}), (60, {"kol_n": 1}, {}, base, {})],
                    predict=lambda day, idx: [-20.0] * len(idx))["situations"]
            self.assertEqual(s["normal"]["bonus"], 0.0)
            self.assertTrue(0 < s["connu"]["bonus"] * sign < 20, s["connu"])


class DecideTest(unittest.TestCase):
    def decider(self, d, plan):
        x = D.Decider(Path(d))
        flat = {"mean": [0.0] * len(D.FEATURES), "std": [1.0] * len(D.FEATURES)}
        x.models = {n: D.Linear({**flat, "w": [0.0] * (2 * len(D.FEATURES)) + [v]})
                    for n, v in (("rapide", -9.0), ("standard", -10.0), ("coureur", -12.0))}
        x.explore, x.plan = -5.0, plan
        return x

    def test_target_and_bonus_follow_the_situation(self):
        with tempfile.TemporaryDirectory() as d:
            x = self.decider(d, {"limites": [80, 300], "situations": {
                "connu": {"cible": "x1,7", "bonus": 6.0}, "normal": {"cible": "standard", "bonus": 0.0}}})
            self.assertEqual((x.decide({})["sortie"], x.decide({}, {"trades_min": 100})["buy"]), ("rapide", False))
            r = x.decide({"kol_n": 1})
            self.assertEqual((r["sortie"], r["esperance"], r["buy"], r["situation"]["cle"]), ("x1,7", -4.0, True, "connu"))
            x.plan = {}                                     # pas encore réentraînée : comme avant
            self.assertEqual((x.decide({"kol_n": 1})["sortie"], x.decide({})["situation"]), ("rapide", None))

    def test_only_the_target_changes(self):
        with tempfile.TemporaryDirectory() as d:            # copie : ProfileStore peut réécrire les réglages
            shutil.copytree(CONF, Path(d) / "conf")
            cfg = ProfileStore(Path(d) / "conf").load(5)
        ref = D.exit_cfg(cfg, "standard").to_dict()["exit"]
        for name, ov in T.TARGETS.items():
            got = D.exit_cfg(cfg, name).to_dict()["exit"]
            self.assertEqual({k: v for k, v in got.items() if ref[k] != v}, ov)
        high = cfg.to_dict()
        high["exit"]["take_profit_multiple"] = 2.0          # profil déjà à x2 : jamais ramené plus bas
        self.assertEqual(set(D.target_policies(Config(high))), {"x2,5", "x3"})

    def test_accepted_known_trader_signal_reloads(self):
        with tempfile.TemporaryDirectory() as d:
            for feats in ([D.KOL_FEATURES[0][0]], ["signal supprimé"]):
                (Path(d) / "decider.json").write_text(json.dumps({"features": feats, "models": {}}), encoding="utf-8")
                self.assertFalse(D.Decider(Path(d)).ready)

    def test_old_coins_read_from_raw_trades(self):
        r = {"brut": {"age_fin": 45, "portefeuilles": ["x", DECU], "debut": [],
                      "trades": [[1, 0, 1, 1.0, 5], [12, 1, 1, 2.0, 5], [30, 1, -1, 1.0, 5]]}}
        self.assertEqual(K.of_row(r, {DECU: "decu"}), {"kol_n": 1, "kol_sol": 2.0, "kol_vendu": 0})  # vente à 30 s : pas encore vue
        self.assertIsNone(K.of_row({}, {}))


class LiveTest(unittest.TestCase):
    def test_answers(self):
        self.assertEqual([L.parse(t) for t in ("3 hours, 12 minutes", "49 seconds", "decu is offline", "", "[Error] 503", "<html>")],
                         [True, True, False, None, None, None])

    def test_unknown_is_never_taken_for_offline(self):
        ans = {"v": (200, "2 hours")}
        with tempfile.TemporaryDirectory() as d:
            w = L.LiveWatch(Path(d), lambda: {"decu": "decu"}, fetch=lambda c: ans["v"])
            self.assertIsNone(w.is_live("decu"))
            w.check("decu", "decu", 1000)
            self.assertTrue(w.is_live("decu", 1010))
            self.assertIsNone(w.is_live("decu", 1000 + L.STALE_SEC + 1))
            ans["v"] = (429, "")
            w.check("decu", "decu", 1100)
            self.assertGreater(w.pause_until, 1100)
            self.assertTrue(w.is_live("decu", 1110))        # la dernière lecture sûre reste valable un moment
            ans["v"] = (200, "decu is offline")
            w.check("decu", "decu", 1200)
            lines = [json.loads(x)["live"] for x in (Path(d) / "lives.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(lines, [True, False])

    def test_live_reaches_signal_and_copies(self):
        k = K.KolWatch()
        t = [(DECU, "buy", 2.0)]
        self.assertNotIn("kol_live", k.features(MINT, t))
        k.lives = L.LiveWatch(None, k.channels)
        self.assertNotIn("kol_live", k.features(MINT, t))    # chaîne pas encore lue
        k.lives.state["decu"] = (True, time.time())
        f = k.features(MINT, t)
        self.assertEqual((f["kol_live"], f["kol_live_noms"]), (1, ["decu"]))
        k.on_trade({"txType": "buy", "mint": MINT, "traderPublicKey": DECU, "solAmount": 2.0, "tokenAmount": 6e7, "source": "chain"})
        self.assertTrue(k.open[("decu", MINT)]["live"])

    def test_channels_and_personal_channel(self):
        with tempfile.TemporaryDirectory() as d:
            k = K.KolWatch(Path(d))
            self.assertEqual(k.channels()["decu"], "decu")
            self.assertTrue(all(L.CHANNEL.match(c) for c in k.channels().values()))
            k.add("Moi", NEW, "https://www.twitch.tv/MaChaine/")
            self.assertEqual(K.KolWatch(Path(d)).channels()["Moi"], "machaine")
            k.remove("Moi")
            with self.assertRaises(ValueError):
                k.add("Moi", NEW, "a b")


if __name__ == "__main__":
    unittest.main()
