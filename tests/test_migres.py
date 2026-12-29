"""Coins migrés (29/12/2026) : trajectoire fine lue dans le pool, prix de référence = prix du pool, et réglage
« observer sans acheter »."""
import base64
import struct
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import engine as E  # noqa: E402
from bot.outcomes import OutcomeTracker, Pending  # noqa: E402
from bot.solana_rpc import WSOL_MINT, SolanaRpc  # noqa: E402
from bot.tracker import TokenState  # noqa: E402


def pending(mint, source, decision="rejeté"):
    return Pending(mint=mint, symbol="T", decision=decision, reasons=["x"], t0=time.time(), ref_mcap_usd=30000,
                   source=source)


class FakeRpc:
    def __init__(self):
        self.pool = (100.0, 5e8)

    def get_curves(self, keys):
        return {}

    def get_many_amm_reserves(self, pools):
        return {p: self.pool for p in pools}


class TestTrajectoireMigres(unittest.TestCase):
    def test_reference_et_points_lus_dans_le_pool(self):
        with tempfile.TemporaryDirectory() as d:
            out = OutcomeTracker.__new__(OutcomeTracker)
            out.pending, out.enabled, out.horizon_min = {}, True, 30.0
            out.lock = __import__("threading").RLock()
            out._save_pending = lambda: None
            out.add(pending("M1", "courbe", "ACHAT"))
            out.add(pending("M1", "migré"))
            e = E.Engine.__new__(E.Engine)
            e.outcomes, e.sol_usd, e._amm_bad = out, 100.0, set()
            e.analyzer = SimpleNamespace(rpc=FakeRpc())
            e._fine, e._fine_amm, e._fine_fut, e._fine_at = {}, {}, None, 0.0
            t = TokenState(mint="M1", source="migrated", symbol="T")
            t.migrated, t.pair_address = True, "POOL"
            with ThreadPoolExecutor(1) as pool:
                e.side_pool = pool
                e._start_fine(t)
                for price_sol in (100.0, 50.0):
                    e.analyzer.rpc.pool = (price_sol, 5e8)
                    e._fine_at = 0.0
                    e._fine_step(time.time())
                    e._fine_fut.result()
                    e._fine_step(time.time())
            e._finish_fine_amm("M1")
            migre, courbe = out.pending["M1|rejeté"], out.pending["M1|ACHAT"]
            self.assertAlmostEqual(migre.ref_mcap_usd, 100 / 5e8 * 1e9 * 100)
            self.assertEqual([p[1] for p in migre.fine_path], [1.0, 0.5])
            self.assertEqual((courbe.fine_path, courbe.ref_mcap_usd), ([], 30000))


class TestPools(unittest.TestCase):
    def test_lecture_groupee(self):
        rpc = SolanaRpc.__new__(SolanaRpc)
        rpc._amm_vaults = {"A": ("TOK", WSOL_MINT, "a1", "a2"), "B": ("TOK", WSOL_MINT, "b1", "b2")}
        amounts = {"a1": 2_000_000, "a2": 3_000_000_000, "b1": 4_000_000, "b2": 5_000_000_000}
        acc = lambda n: {"data": [base64.b64encode(bytes(64) + struct.pack("<Q", n)).decode()]}
        calls = []

        def call(method, params):
            calls.append(method)
            return {"value": [acc(amounts[k]) for k in params[0]]}
        rpc.call = call
        self.assertEqual(rpc.get_many_amm_reserves(["A", "B"]), {"A": (3.0, 2.0), "B": (5.0, 4.0)})
        self.assertEqual(len(calls), 1)


class TestObserverSansAcheter(unittest.TestCase):
    def test_migre_bloque_courbe_libre(self):
        e = E.Engine.__new__(E.Engine)
        e.cfg = SimpleNamespace(migrated=SimpleNamespace(observe_only=True),
                                position=SimpleNamespace(scan_while_in_position=False))
        e.portfolio = SimpleNamespace(buy_blockers=lambda: [], positions={})
        e._already_bought = lambda t: None
        m = TokenState(mint="M1", source="migrated", symbol="T")
        m.migrated = True
        self.assertIn("observation seulement", e._buy_blockers(m)[0])
        self.assertEqual(e._buy_blockers(TokenState(mint="M2", source="bonding", symbol="T")), [])


if __name__ == "__main__":
    unittest.main()
