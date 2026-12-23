"""Décideur IA : l'expérience réelle (trades simulés) corrige le rejeu, seulement vers plus de prudence (23/12/2026)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import decider  # noqa: E402

HEAD = ("date;mode;action;symbol;mint;source;raison;sol;tokens_raw;multiple;pnl_sol;pnl_pct;cash_apres_sol;"
        "trade_ferme;estime;mcap_achat_usd;mcap_vente_usd\n")


def journal(trades):
    """trades : [(mint, date, pnl_pct)] → fichier CSV du journal (mise 0,1 SOL)."""
    lines = [HEAD]
    for m, date, pct in trades:
        lines.append(f"{date};paper;ACHAT;X;{m};bonding;IA exploration;-0,1;1;;;;1;;;5000;\n")
        pnl = str(round(0.1 * pct / 100, 6)).replace(".", ",")
        lines.append(f"{date};paper;VENTE;X;{m};bonding;stop;0,1;1;1;{pnl};{pct};1;oui;non;5000;4000\n")
    f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8")
    f.write("".join(lines))
    f.close()
    return Path(f.name)


def ai_row(m, date):
    return {"mint": m, "date": date, "decision": "ACHAT",
            "features": {"ia": {"buy": True, "sortie": "standard", "esperance": -3.0}}}


class TestExperience(unittest.TestCase):
    def setUp(self):
        # le rejeu de chaque coin vaut −10 % (on ne teste ici que la comparaison avec le réel)
        p1 = mock.patch.object(decider, "aligned_points", lambda r, age=decider.DECISION_AGE: [(0, 1, 1, 1)])
        p2 = mock.patch.object(decider.replay, "simulate", lambda pts, pol, costs: {"pnl_pct": -10.0})
        p3 = mock.patch.object(decider, "policies", lambda cfg: {n: {} for n in decider.EXITS})
        p4 = mock.patch.object(decider.replay, "costs_from_cfg", lambda cfg: None)
        for p in (p1, p2, p3, p4):
            p.start()
            self.addCleanup(p.stop)

    def run_exp(self, n, real_pct, date="2026-12-20 12:00:00"):
        mints = [f"M{i}" for i in range(n)]
        j = decider.real_trades(journal([(m, date, real_pct) for m in mints]))
        return decider.experience([ai_row(m, date) for m in mints], j, cfg=None)

    def test_correction_when_real_is_worse(self):
        e = self.run_exp(40, -18.0)
        self.assertEqual(e["trades"], 40)
        self.assertAlmostEqual(e["ecart_reel_rejoue"], -8.0)
        self.assertAlmostEqual(e["correction"], -8.0)

    def test_never_more_optimistic(self):
        e = self.run_exp(40, -2.0)                 # le réel fait mieux que le rejeu : pas d'assouplissement
        self.assertGreater(e["ecart_reel_rejoue"], 0)
        self.assertEqual(e["correction"], 0.0)

    def test_needs_enough_trades_and_caps(self):
        self.assertEqual(self.run_exp(decider.EXPERIENCE_MIN - 1, -40.0)["correction"], 0.0)
        self.assertEqual(self.run_exp(40, -60.0)["correction"], -decider.EXPERIENCE_CAP)

    def test_old_trades_ignored(self):
        self.assertEqual(self.run_exp(40, -40.0, date="2026-12-07 12:00:00")["trades"], 0)

    def test_shift_lowers_validation(self):
        trades = [("2026-12-20", "standard", 4.0), ("2026-12-21", "standard", 2.0)]
        self.assertEqual(decider._shift(trades, -5.0), [("2026-12-20", "standard", -1.0), ("2026-12-21", "standard", -3.0)])
        m, _ = decider.pick_margin({0.0: trades * 10, 5.0: [], 10.0: [], 20.0: []})
        self.assertEqual(m, 0.0)                    # rentable sans correction…
        m, _ = decider.pick_margin({0.0: decider._shift(trades * 10, -5.0), 5.0: [], 10.0: [], 20.0: []})
        self.assertIsNone(m)                        # …plus avec l'expérience réelle


if __name__ == "__main__":
    unittest.main()
