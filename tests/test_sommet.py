"""Sommet prévu (30/12/2026) : avis de l'IA sur la hauteur qu'un coin peut atteindre. Ne change aucune décision."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider as D  # noqa: E402


class TestSommet(unittest.TestCase):
    def test_sommet_avant_le_stop(self):
        pts = [(0, 1, 1, 1), (1, 1.4, 1.1, 1.3), (2, 1.2, 0.5, 0.6), (3, 3.0, 2.0, 2.5)]
        self.assertEqual(D.peak_before_stop(pts, 35), 1.4)
        self.assertEqual(D.peak_before_stop([(0, 0.9, 0.8, 0.8)], 35), 1.0)

    def test_prevision_bornee_et_rapport(self):
        feats = [{"buyers": i % 20} for i in range(1200)]
        peaks = [2.5 if f["buyers"] >= 15 else 1.0 for f in feats]
        dates = [f"2026-12-{1 + i // 300:02d} 10:00:00" for i in range(1200)]
        m = D.fit_peak(feats, peaks)
        high, low = D.predict_peak(m, {"buyers": 19}), D.predict_peak(m, {"buyers": 0})
        self.assertGreater(high["p_x1.5"], low["p_x1.5"])
        for p in (high, low):
            self.assertTrue(1.0 <= p["x"] <= D.PEAK_CAP and 0 <= p["p_x2"] <= 100)
        r = D.peak_report(feats, peaks, dates)
        self.assertGreater(r["haut_x15_pct"], r["bas_x15_pct"])
        self.assertEqual(r["gagnants_reel_x"], 2.5)


if __name__ == "__main__":
    unittest.main()
