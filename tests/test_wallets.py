"""Traders connus (bot/kols.py, 2026.12.31-1) : liste, signal, copie fictive."""
import json
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider, kols as K  # noqa: E402
from bot.creators import curve_address  # noqa: E402

DECU = "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"
MINT = "4errj9sAKgpxWwmdY1HeZRF57gby4fFVQsStxBdrpump"
NEW = "So11111111111111111111111111111111111111112"
COSTS = {"buy_pct": 2.54, "sell_pct": 2.54, "fixed_sol": 0.000105, "rent_sol": 0.00203928, "size_sol": 0.1}


class Rpc:
    def __init__(self):
        self.r, self.calls = (30.0, 1e9, False), 0

    def get_curves(self, keys):
        self.calls += 1
        return {k: self.r for k in keys}


def ev(side, sol, tok, wallet=DECU, mint=MINT):
    return {"txType": side, "mint": mint, "traderPublicKey": wallet, "solAmount": sol, "tokenAmount": tok, "source": "chain"}


class ListTest(unittest.TestCase):
    def test_shipped_addresses_valid_and_unique(self):
        raw = json.loads(K.LIST_PATH.read_text(encoding="utf-8"))["wallets"]
        adr = [a for w in raw for a in w["adresses"]]
        self.assertEqual(len(adr), len(set(adr)))
        self.assertTrue(all(K.valid_address(a) for a in adr))
        self.assertEqual(len(raw), len({w["nom"] for w in raw}))
        self.assertTrue({"decu", "Cupsey"} <= {w["nom"] for w in raw})

    def test_add_and_remove_survive_restart(self):
        with tempfile.TemporaryDirectory() as d:
            w = K.KolWatch(Path(d))
            w.add("Moi", NEW)
            w.remove("decu")
            again = K.KolWatch(Path(d))
            self.assertEqual(again.name_of[NEW], "Moi")
            self.assertNotIn(DECU, again.name_of)
            again.add("decu", DECU)                     # remis : reprend sa fiche d'origine
            self.assertEqual(again.name_of[DECU], "decu")
            for bad in (("X", "pas une adresse"), ("", NEW), ("X", NEW)):
                with self.assertRaises(ValueError):
                    again.add(*bad)


class SignalTest(unittest.TestCase):
    def test_features_from_engine_and_stream_not_counted_twice(self):
        w = K.KolWatch()
        self.assertEqual(w.features(MINT), {"kol_n": 0, "kol_sol": 0, "kol_vendu": 0})
        w._note(MINT, "decu", True, 2.0, time.time())
        f = w.features(MINT, [(DECU, "buy", 2.0), ("inconnu", "buy", 9.0), (DECU, "sell", 1.0)])
        self.assertEqual((f["kol_n"], f["kol_sol"], f["kol_vendu"], f["kol_noms"]), (1, 2.0, 1, ["decu"]))
        for _name, fn in decider.KOL_FEATURES[:3]:      # le 4e (en live) : tests/test_situations.py
            self.assertIsNotNone(fn(f))
            self.assertIsNone(fn({}))                   # coin d'avant la mesure : inconnu, pas zéro


class CopyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rpc = Rpc()
        self.w = K.KolWatch(Path(self.tmp.name), self.rpc, costs=lambda: COSTS)

    def test_trader_wins_copy_loses(self):
        w, t = self.w, 1000.0
        w.on_trade(ev("buy", 2.0, 60e6), t)             # il paie 3,3e-8 en moyenne
        w.tick(t + 0.5)
        self.assertEqual(self.rpc.calls, 0)             # trop tôt : notre achat n'est pas encore passé
        self.rpc.r = (36.0, 0.9e9, False)               # son achat a fait monter le prix : on paie 4e-8
        w.tick(t + 1.6)
        w.on_trade(ev("sell", 0.5, 12e6), t + 15)       # petite vente : pas encore une sortie
        self.assertIsNone(w.open[("decu", MINT)].get("sortie"))
        w.on_trade(ev("sell", 1.8, 40e6), t + 17)
        self.rpc.r = (32.0, 1.0e9, False)               # et sa vente l'a fait retomber
        w.tick(t + 18.6)
        self.assertEqual(w.open, {})
        r = w.rows[0]
        self.assertGreater(r["eux_pct"], 0)
        self.assertAlmostEqual(r["copie_x"], 0.8, places=3)
        self.assertLess(r["copie_pct"], -20)
        self.assertEqual((self.rpc.calls, r["tenue_s"]), (2, 17.0))
        w.on_trade(ev("buy", 2.0, 60e6), t + 60)        # jamais deux copies du même coin, même après un redémarrage
        self.assertEqual(w.open, {})
        again = K.KolWatch(Path(self.tmp.name), self.rpc, costs=lambda: COSTS)
        again.on_trade(ev("buy", 2.0, 60e6), t + 90)
        self.assertEqual((len(again.rows), again.open), (1, {}))

    def test_sold_before_our_buy_still_measured(self):
        w = self.w
        w.on_trade(ev("buy", 2.0, 60e6), 1000)
        w.on_trade(ev("sell", 2.0, 60e6), 1001)
        w.tick(1001.6)
        w.tick(1002.7)
        self.assertEqual(len(w.rows), 1)

    def test_migrated_coin_counted_at_end_of_curve_price(self):
        w = self.w
        w.on_trade(ev("buy", 2.0, 60e6), 1000)
        w.tick(1001.6)
        self.rpc.r = (0.0, 0.0, True)
        w.tick(1000 + K.HOLD_MAX_SEC + 1)
        self.assertEqual(w.rows[0]["sortie"], "migré")
        self.assertGreater(w.rows[0]["copie_x"], 5)

    def test_late_price_drops_the_copy(self):
        self.w.on_trade(ev("buy", 2.0, 60e6), 1000)
        self.w.tick(1000 + K.COPY_DELAY_SEC + K.READ_LATE_SEC + 1)
        self.assertEqual((self.w.open, self.w.rows), ({}, []))

    def test_dust_unknown_and_daily_limit_ignored(self):
        w = self.w
        w.on_trade(ev("buy", 0.001, 1e4), 1000)
        w.on_trade(ev("buy", 2.0, 60e6, wallet=NEW), 1000)
        w._budget(1000)
        w._day_reads = K.DAY_CREDITS
        w.on_trade(ev("buy", 2.0, 60e6), 1000)
        self.assertEqual(w.open, {})

    def test_verdict_needs_enough_copies_and_days(self):
        rows = [{"date": f"2026-12-{10 + i % 4} 10:00:00", "nom": "a", "copie_pct": -12.0 + i % 3, "eux_pct": 5.0,
                 "tenue_s": 17} for i in range(40)]
        self.assertEqual(K.summarize(rows[:20])["etat"], "attente")
        self.assertEqual(K.summarize(rows)["etat"], "perd")
        self.assertEqual(K.summarize([{**r, "date": "2026-12-10 10:00:00"} for r in rows])["etat"], "attente")

    def test_curve_address(self):
        self.assertEqual(curve_address(MINT), "3sz3Fwvm9y7UQXanw12qQXjKaGD2RadF6VzNsim7C9mC")   # relevée par le bot


class StreamTest(unittest.TestCase):
    def test_blockchain_log_to_copy(self):
        import base64
        from bot import chainstream as C
        s = K.WalletStream("wss://x", queue.Queue())
        raw = C.TRADE_EVENT_DISC + C._LAYOUT.pack(C.b58decode(MINT), 2_000_000_000, 60_000_000_000_000, 1,
                                                  C.b58decode(DECU), 1, 32_000_000_000, 1_005_000_000_000_000)
        msg = {"method": "logsNotification", "params": {"subscription": 1, "result": {"value": {
            "signature": "sig", "err": None, "logs": ["Program data: " + base64.b64encode(raw).decode()]}}}}
        s.handle_message(msg)
        s.handle_message(msg)                           # même transaction reçue deux fois
        self.assertEqual(s.events.qsize(), 1)
        w = K.KolWatch(rpc=Rpc(), stream=s, costs=lambda: COSTS)
        w.on_trade(s.events.get_nowait())
        self.assertAlmostEqual(w.open[("decu", MINT)]["sol"], 2.0)
        self.assertEqual(w.features(MINT)["kol_noms"], ["decu"])

    def test_subscriptions_one_by_one_and_retried(self):
        s = K.WalletStream("wss://x", queue.Queue())
        sent = []
        s._send = lambda p: sent.append(p) or True
        s.watch(["w1", "w2"])
        self.assertEqual(sent, [])
        s.connected = True
        now = 1000.0
        for _ in range(3):
            s.pump(now)
        self.assertEqual({p["params"][0]["mentions"][0] for p in sent}, {"w1", "w2"})
        self.assertEqual(len(sent), 2)
        s.handle_message({"id": sent[0]["id"], "result": 7})
        s.pump(now + K.RESUBSCRIBE_SEC + 1)             # seul celui resté sans réponse est redemandé
        self.assertEqual((len(sent), s.subscribed()), (3, 1))
        self.assertEqual(sent[2]["params"], sent[1]["params"])


if __name__ == "__main__":
    unittest.main()
