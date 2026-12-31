"""Pause automatique des coins migrés (31/12/2026) : pas d'achat tant que les derniers auraient perdu."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot.outcomes import BRAKE_COINS, OutcomeTracker  # noqa: E402


def ligne(i, net, source="migré", decision="ACHAT", fine=True):
    return {"mint": f"M{i}", "source": source, "decision": decision, "net": {"pnl_pct": net},
            "fine_path": [[0, 1, 1, 1]] if fine else None}


class TestFrein(unittest.TestCase):
    def tracker(self, rows):
        d = Path(tempfile.mkdtemp())
        (d / "outcomes.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                          encoding="utf-8")
        return OutcomeTracker(d)

    def test_pause_quand_ils_perdent_puis_reprise(self):
        t = self.tracker([ligne(i, -5.0) for i in range(BRAKE_COINS)])
        self.assertEqual(t.migrated_brake(), (BRAKE_COINS, -5.0))
        for i in range(BRAKE_COINS):
            t._note_migrated(ligne(100 + i, 3.0, decision="non acheté"))
        self.assertIsNone(t.migrated_brake())

    def test_seuls_les_migres_fiables_comptent(self):
        rows = [ligne(i, -5.0) for i in range(BRAKE_COINS - 1)]
        rows += [ligne(50, -5.0, source="courbe"), ligne(51, -5.0, decision="rejeté"), ligne(52, -5.0, fine=False)]
        self.assertIsNone(self.tracker(rows).migrated_brake())        # pas assez de coins : rien ne change


if __name__ == "__main__":
    unittest.main()
