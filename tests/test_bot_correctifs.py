"""Correctifs du bot du 23/12/2026 : apprentissage qui plantait, comptage des trades pendant la réception."""
import math
import sys
import threading
import time
import unittest
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot.learn import _binom_tail  # noqa: E402


class TestBinomTail(unittest.TestCase):
    def test_same_result_as_exact_formula_on_small_numbers(self):
        for k, n, p in [(3, 10, 0.2), (0, 5, 0.5), (5, 5, 0.3), (7, 40, 0.11)]:
            exact = sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))
            self.assertAlmostEqual(_binom_tail(k, n, p), min(1.0, exact), places=9)

    def test_large_wallets_do_not_crash(self):
        # un portefeuille robot présent sur des milliers de coins faisait planter l'apprentissage
        self.assertLess(_binom_tail(400, 3000, 0.05), 1e-30)
        self.assertGreater(_binom_tail(100, 3000, 0.05), 0.99)
        self.assertEqual(_binom_tail(4000, 3000, 0.05), 0.0)


from bot.chainstream import ChainTradeStream  # noqa: E402
from bot.pumpportal import PumpPortalStream  # noqa: E402


class FakeStream:
    """Même code que ChainTradeStream pour compter les trades récents."""
    trades_last = ChainTradeStream.trades_last


class FakePortal:
    trades_last = PumpPortalStream.trades_last


class TestTradesLast(unittest.TestCase):
    def test_counts_recent_trades(self):
        s = FakeStream()
        now = time.time()
        s.trade_times = deque([now - 120, now - 61, now - 30, now - 1], maxlen=100)
        self.assertEqual(s.trades_last(60), 2)
        s.trade_times = deque(maxlen=100)
        self.assertEqual(s.trades_last(60), 0)

    def test_no_error_while_trades_arrive(self):
        for cls in (FakeStream, FakePortal):
            with self.subTest(cls.__name__):
                self._race(cls())

    def _race(self, s):
        s.trade_times = deque(maxlen=20000)
        stop = threading.Event()

        def feed():
            while not stop.is_set():
                s.trade_times.append(time.time())

        th = threading.Thread(target=feed, daemon=True)
        th.start()
        try:
            for _ in range(300):
                s.trades_last(60)            # levait « deque mutated during iteration »
        finally:
            stop.set()
            th.join()


if __name__ == "__main__":
    unittest.main()
