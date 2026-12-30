"""Rattrapage des copies (bot/rattrapage.py, 2026.12.31-2) : trades d'un trader connu faits bot éteint."""
import base64
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import chainstream as C, kols as K, rattrapage as R  # noqa: E402
from bot.creators import curve_address  # noqa: E402

DECU = "4vw54BmAogeRV3vPKWyFet5yf8DTLcREzdSzx4rw9Ud9"
OTHER = "So11111111111111111111111111111111111111112"
COSTS = {"buy_pct": 2.54, "sell_pct": 2.54, "fixed_sol": 0.000105, "rent_sol": 0.00203928, "size_sol": 0.1}
NOW = 1_798_700_000.0
SLOT0 = 400_000_000


def mint(i: int) -> str:
    return C.b58encode(bytes([7]) * 31 + bytes([i]))


def slot_at(t: float) -> int:
    return SLOT0 + round((t - NOW) / R.SLOT_SEC)


class Chain:
    """Fausse blockchain : répond à getTransactionsForAddress comme Helius (filtres, ordre, pages)."""
    url = "https://mainnet.helius-rpc.com/?api-key=x"

    def __init__(self):
        self.txs, self.calls = [], []

    def trade(self, t, m, wallet, buy, sol, tok, vsol, vtok):
        raw = C.TRADE_EVENT_DISC + C._LAYOUT.pack(C.b58decode(m), int(sol * 1e9), int(tok * 1e6), int(buy),
                                                  C.b58decode(wallet), int(t), int(vsol * 1e9), int(vtok * 1e6))
        self.txs.append({"slot": slot_at(t), "blockTime": int(t), "n": len(self.txs), "adr": {wallet, curve_address(m)},
                         "meta": {"err": None, "logMessages": ["Program data: " + base64.b64encode(raw).decode()]}})

    def noise(self, t, m):
        self.txs.append({"slot": slot_at(t), "blockTime": int(t), "n": len(self.txs), "adr": {curve_address(m)},
                         "meta": {"err": None, "logMessages": ["Program log: rien"]}})

    def call(self, method, params):
        assert method == "getTransactionsForAddress"
        adr, o = params
        self.calls.append(adr)
        ops = {"gte": lambda a, b: a >= b, "lte": lambda a, b: a <= b}
        ok = [x for x in self.txs if adr in x["adr"]
              and all(ops[k](x[f], v) for f in ("slot", "blockTime") for k, v in o["filters"].get(f, {}).items())]
        ok.sort(key=lambda x: (x["slot"], x["n"]), reverse=o["sortOrder"] == "desc")
        i = int(o.get("paginationToken") or 0)
        nxt = i + o["limit"]
        return {"data": ok[i:nxt], "paginationToken": str(nxt) if nxt < len(ok) else None}

    def round_trip(self, i, t, hold=20.0):
        """decu achète à 3,0e-8 ; son achat fait monter à 4e-8, sa vente fait retomber à 3,2e-8 deux secondes après."""
        m = mint(i)
        self.trade(t - 5, m, OTHER, True, 1, 33e6, 30.0, 1.0e9)
        self.trade(t, m, DECU, True, 2.0, 60e6, 32.0, 0.94e9)
        self.trade(t + 1.2, m, OTHER, True, 2.0, 55e6, 36.0, 0.9e9)
        self.noise(t + 1.6, m)
        self.trade(t + 10, m, OTHER, True, 1.0, 20e6, 40.0, 0.88e9)
        self.trade(t + hold, m, DECU, False, 2.4, 60e6, 36.0, 0.92e9)
        self.trade(t + hold + 1.2, m, OTHER, False, 1.0, 30e6, 32.0, 1.0e9)
        self.trade(t + hold + 30, m, OTHER, False, 1.0, 30e6, 31.0, 1.03e9)
        return m


class CatchUpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir, self.chain = Path(self.tmp.name), Chain()
        self.k = self.kols()
        self.c = self.catchup(self.k)

    def kols(self):
        return K.KolWatch(self.dir, self.chain, costs=lambda: COSTS)

    def catchup(self, k):
        c = R.CatchUp(k, self.chain)
        c._stop.wait = lambda *_a: False                # pas d'attente dans les tests
        k.catchup = c
        return c

    def test_price_two_seconds_after_him_both_ways(self):
        m = self.chain.round_trip(1, NOW - 7200)
        self.assertEqual(self.c.run_once(NOW), 1)
        r = self.k.rows[0]
        self.assertEqual((r["mint"], r["sortie"], r["rattrapage"]), (m, "revente", True))
        self.assertAlmostEqual(r["copie_x"], 0.8, places=3)         # payé 4e-8, revendu 3,2e-8
        self.assertAlmostEqual(r["eux_pct"], 20.0, places=1)        # lui gagne
        self.assertEqual(r["copie_pct"], round(K.round_trip(0.8, COSTS), 1))
        self.assertAlmostEqual(r["tenue_s"], 20.0, delta=0.5)
        self.assertEqual(self.c.state["credits"], 30)               # 1 page du wallet + 2 prix

    def test_same_as_live_copy(self):
        """Mêmes trades vus en direct : même résultat."""
        self.chain.round_trip(1, NOW - 7200)
        self.c.run_once(NOW)
        with tempfile.TemporaryDirectory() as d:
            class Rpc:
                r = (36.0, 0.9e9, False)

                def get_curves(self, keys):
                    return {k: self.r for k in keys}
            rpc = Rpc()
            live = K.KolWatch(Path(d), rpc, costs=lambda: COSTS)

            def ev(side, sol, tok):
                return {"txType": side, "mint": mint(1), "traderPublicKey": DECU, "solAmount": sol, "tokenAmount": tok,
                        "source": "chain"}
            live.on_trade(ev("buy", 2.0, 60e6), 1000)
            live.tick(1001.6)
            live.on_trade(ev("sell", 2.4, 60e6), 1020)
            rpc.r = (32.0, 1.0e9, False)
            live.tick(1021.6)
            for key in ("copie_x", "copie_pct", "eux_pct", "sortie", "mise_sol", "tenue_s"):
                self.assertEqual(live.rows[0][key], self.k.rows[0][key], key)

    def test_never_twice_and_restart_resumes(self):
        self.chain.round_trip(1, NOW - 7200)
        live = self.chain.round_trip(2, NOW - 7000)
        self.k.done[("decu", live)] = NOW                           # déjà copié en direct
        self.assertEqual(self.c.run_once(NOW), 1)
        k2 = self.kols()
        c2 = self.catchup(k2)
        self.assertEqual(len(k2.rows), 1)
        self.chain.round_trip(3, NOW + 60)
        self.assertEqual(c2.run_once(NOW + 7200), 1)                # seulement le nouveau
        self.assertEqual([r["mint"] for r in k2.rows], [mint(1), mint(3)])

    def test_two_pcs_same_coin_counted_once(self):
        self.chain.round_trip(1, NOW - 7200)
        self.c.run_once(NOW)
        p = self.dir / "copies_wallets.jsonl"
        p.write_text(p.read_text(encoding="utf-8") * 2, encoding="utf-8")
        self.assertEqual(len(self.kols().rows), 1)

    def test_recent_coin_waits_for_next_pass(self):
        self.chain.round_trip(1, NOW - 600)
        self.assertEqual(self.c.run_once(NOW), 0)
        self.assertEqual(self.c.run_once(NOW + 3600), 1)

    def test_bought_before_the_period_is_not_a_new_copy(self):
        m, start = mint(1), NOW - R.LOOKBACK_SEC
        self.chain.trade(start - 300, m, DECU, True, 1.0, 30e6, 31, 1e9)
        self.chain.trade(start + 60, m, DECU, True, 1.0, 30e6, 32, 0.98e9)
        self.chain.trade(start + 90, m, DECU, False, 3.0, 60e6, 31, 1e9)
        self.chain.trade(NOW - 9000, mint(2), DECU, False, 3.0, 60e6, 31, 1e9)      # vente seule
        self.assertEqual(self.c.run_once(NOW), 0)

    def test_sold_within_a_second_never_sold_before_our_buy(self):
        self.chain.round_trip(1, NOW - 7200, hold=0.4)
        self.assertEqual(self.c.run_once(NOW), 1)
        self.assertGreater(self.k.rows[0]["copie_x"], 0)

    def test_unsold_coin_closed_after_30_min_and_migration(self):
        t = NOW - 9000
        for i, (vs, vt) in ((1, (31.0, 1.03e9)), (2, (115.005, 279.9e6))):
            self.chain.trade(t, mint(i), DECU, True, 2.0, 60e6, 32.0, 1e9)
            self.chain.trade(t + 600, mint(i), OTHER, True, 1.0, 1e6, vs, vt)
            self.chain.trade(t + 2500, mint(i), OTHER, False, 1.0, 1e6, 30.0, 1.07e9)    # après nos 30 min : ignoré
        self.assertEqual(self.c.run_once(NOW), 2)
        by = {r["mint"]: r for r in self.k.rows}
        self.assertEqual((by[mint(1)]["sortie"], by[mint(1)]["eux_pct"]), ("30 min", None))
        self.assertEqual(by[mint(2)]["sortie"], "migré")
        self.assertGreater(by[mint(2)]["copie_x"], 10)

    def test_daily_budget_is_a_ceiling_and_coins_are_drawn_at_random(self):
        for i in range(120):
            self.chain.round_trip(i, NOW - 60_000 + i * 400)
        n = self.c.run_once(NOW)
        self.assertLessEqual(self.c.state["credits"], R.CATCHUP_CREDITS)
        self.assertGreater(n, 60)
        order = sorted(r["date"] for r in self.k.rows)
        self.assertNotEqual(order, [r["date"] for r in self.k.rows])
        self.assertEqual(self.c.run_once(NOW + 60), 0)
        self.assertEqual(self.catchup(self.kols()).state["credits"], self.c.state["credits"])    # gardé au redémarrage

    def test_long_wallet_history_read_in_several_days(self):
        old = R.CATCHUP_CREDITS
        R.CATCHUP_CREDITS = 80                                      # 4 pages du wallet au plus par jour
        self.addCleanup(setattr, R, "CATCHUP_CREDITS", old)
        self.chain.round_trip(1, NOW - 200_000)
        for i in range(600):
            self.chain.trade(NOW - 190_000 + i * 200, mint(200), DECU, True, 0.05, 1e6, 32, 1e9)
        self.c.run_once(NOW)
        first = self.c.state["jusqua"]["decu"]
        self.assertLess(first, NOW - 7200)                          # pas tout lu : la suite n'est pas sautée
        self.c.run_once(NOW + 86400)
        self.assertGreater(self.c.state["jusqua"]["decu"], first)

    def test_removed_trader_and_network_error(self):
        self.chain.round_trip(1, NOW - 7200)
        ok, self.chain.call = self.chain.call, lambda *_a: (_ for _ in ()).throw(RuntimeError("panne"))
        with self.assertRaises(RuntimeError):
            self.c.run_once(NOW)
        self.assertEqual(self.c.state["jusqua"], {})                # la période sera relue
        self.chain.call = ok
        self.k.remove("decu")
        self.assertEqual(self.c.run_once(NOW), 0)

    def test_report_in_sol(self):
        self.chain.round_trip(1, NOW - 7200)
        self.c.run_once(NOW)
        d = self.k.report()["focus"]["traders"][0]
        self.assertEqual((d["nom"], d["copies"], d["rattrapes"], len(d["jours"])), ("decu", 1, 1, 1))
        self.assertAlmostEqual(d["sol"], self.k.rows[0]["copie_pct"] / 100 * 0.10214, places=3)
        self.assertEqual(K.KolWatch(costs=lambda: COSTS).report()["focus"], None)

    def test_key_never_logged(self):
        def boom(*_a):
            self.c._stop.set()
            raise RuntimeError("url: /?api-key=SECRET-123 (panne)")
        self.chain.call = boom
        with self.assertLogs(R.log, "WARNING") as got:
            self.c._stop.clear()
            self.c._run()
        self.assertNotIn("SECRET", " ".join(got.output))
        self.assertEqual(self.c.state["credits"], 0)                # appel en échec : pas compté

    def test_not_started_without_helius(self):
        self.chain.url = "https://api.mainnet-beta.solana.com"
        import threading
        self.c.start()
        self.assertFalse(any(t.name == "rattrapage" for t in threading.enumerate()))


if __name__ == "__main__":
    unittest.main()
