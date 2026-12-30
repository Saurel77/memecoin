"""Coins noyés de transactions (30/12/2026) : la création est retrouvée en lisant l'historique dans l'ordre."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import prescreen as P  # noqa: E402

DATA = P.EarlyData(mint="M", creator="C", create_sig="CREATE", curve_key="K")


class Flooded:
    """5 pages pleines de transactions échouées : la création n'est jamais atteinte."""
    metered = True

    def __init__(self, first=None):
        self.first = first

    def get_signatures(self, address, limit=100, before=None):
        return [{"signature": f"spam{i}", "slot": 900, "err": {"x": 1}} for i in range(limit)]

    def get_first_signatures(self, address, limit=100):
        return self.first


class TestCoinNoye(unittest.TestCase):
    def test_lecture_dans_l_ordre(self):
        rpc = Flooded([{"signature": "CREATE", "slot": 10}, {"signature": "A", "slot": 10},
                       {"signature": "B", "slot": 12}, {"signature": "tard", "slot": 500}])
        slot, early = P._find_early_signatures(rpc, DATA, 25)
        self.assertEqual(slot, 10)
        self.assertEqual([s["signature"] for s in early], ["CREATE", "A", "B"])

    def test_creation_absente_reste_une_verification_impossible(self):
        for rpc in (Flooded([{"signature": "autre", "slot": 3}]), Flooded([])):
            with self.assertRaises(RuntimeError):
                P._find_early_signatures(rpc, DATA, 25)


if __name__ == "__main__":
    unittest.main()
