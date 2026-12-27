"""Simulation plus réaliste (23/12/2026) : toutes les ventes automatiques arrivent 1,5 s après la décision,
au prix relu à ce moment-là — coins de la courbe compris. La vente manuelle reste immédiate."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import engine as E  # noqa: E402
from bot.strategy import ExitDecision  # noqa: E402
from bot.tracker import TokenState  # noqa: E402


class FakeRpc:
    def __init__(self):
        self.curve = (40.0, 8e8)
        self.reads = 0

    def get_curve_reserves(self, key):
        self.reads += 1
        return self.curve

    def get_amm_reserves(self, pool):
        return (10.0, 1e8)


def make_engine(mode="paper"):
    e = E.Engine.__new__(E.Engine)
    e.executor = SimpleNamespace(name=mode)
    e.analyzer = SimpleNamespace(rpc=FakeRpc())
    e._pending_sales = {}
    e._amm_bad = set()
    return e


def curve_token():
    t = TokenState(mint="M1", source="bonding", symbol="TST")
    t.bonding_curve_key = "CURVE1"
    t.vsol, t.vtokens = 60.0, 5e8
    return t


class TestDelayedSales(unittest.TestCase):
    def test_curve_take_profit_is_delayed(self):
        e, t = make_engine(), curve_token()
        pos = SimpleNamespace(mint="M1", symbol="TST")
        for kind in ("tp", "ladder", "takeoff", "stop", "trailing", "dev"):
            e._pending_sales.clear()
            self.assertTrue(e._delay_sale(pos, t, ExitDecision(1.0, "x", kind), 100.0), kind)
            self.assertAlmostEqual(e._pending_sales["M1"][1], 100.0 + E.PAPER_SALE_DELAY_SEC)

    def test_manual_and_live_not_delayed(self):
        e, t = make_engine(), curve_token()
        pos = SimpleNamespace(mint="M1", symbol="TST")
        self.assertFalse(e._delay_sale(pos, t, ExitDecision(1.0, "x", "manual"), 100.0))
        self.assertFalse(make_engine("live")._delay_sale(pos, t, ExitDecision(1.0, "x", "stop"), 100.0))

    def test_curve_reread_at_sale(self):
        e, t = make_engine(), curve_token()
        e._reread_pool_for_sale(t)                 # la courbe a chuté pendant le délai : on vend au nouveau prix
        self.assertEqual(e.analyzer.rpc.reads, 1)
        self.assertEqual((t.vsol, t.vtokens), (40.0, 8e8))


if __name__ == "__main__":
    unittest.main()
