"""Vente propre aux coins migrés en simulation (02/01/2027) ; la pause ne joue plus qu'en réel."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from bot import engine as E  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.strategy import MIGRATED_EXIT, migrated_exit_cfg  # noqa: E402
from bot.tracker import TokenState  # noqa: E402


def engine(mode="paper", cfg=None):
    e = E.Engine.__new__(E.Engine)
    e.cfg = cfg or Config()
    e.executor = SimpleNamespace(name=mode)
    e.outcomes = SimpleNamespace(migrated_brake=lambda: (30, -6.0))
    e._exit_cfgs = {}
    return e


MIGRE = TokenState(mint="M", source="migrated", symbol="MIG")
COURBE = TokenState(mint="C", source="bonding", symbol="CRB")


class TestVenteMigres(unittest.TestCase):
    def test_sorties_des_migres(self):
        cfg = Config()
        x = migrated_exit_cfg(cfg).exit
        self.assertEqual((x.take_profit_multiple, x.take_profit_mode, x.stop_loss_pct, x.max_hold_minutes),
                         (1.3, "tout", 20.0, 15.0))
        self.assertFalse(x.no_takeoff_exit)
        self.assertEqual(x.dev_sell_exit, cfg.exit.dev_sell_exit)          # sécurité inchangée

    def test_stop_jamais_plus_large_que_le_profil(self):
        cfg = Config({"exit": {"stop_loss_pct": 10.0}})
        self.assertEqual(migrated_exit_cfg(cfg).exit.stop_loss_pct, 10.0)

    def test_simulation_seulement(self):
        self.assertEqual(engine()._migrated_exit_name(MIGRE), MIGRATED_EXIT)
        self.assertEqual(engine()._migrated_exit_name(COURBE), "")
        self.assertEqual(engine("live")._migrated_exit_name(MIGRE), "")
        self.assertEqual(engine(cfg=Config({"migrated": {"own_exit": False}}))._migrated_exit_name(MIGRE), "")
        pos = SimpleNamespace(exit_name=MIGRATED_EXIT)
        self.assertEqual(engine().exit_cfg_for(pos).exit.take_profit_multiple, 1.3)

    def test_pause_en_reel_seulement(self):
        self.assertIsNone(engine()._migrated_brake())
        self.assertEqual(engine("live")._migrated_brake(), (30, -6.0))


if __name__ == "__main__":
    unittest.main()
