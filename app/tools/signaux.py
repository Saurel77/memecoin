"""Essaie chaque signal candidat (tweet, répétition, tendances, traders connus) sur les coins où il a été mesuré en direct.
Lancé par bot/signals.py : `signaux.py <dossier data>`, réglages du profil en JSON sur l'entrée standard.
Dernière ligne écrite : {nom: {"prouve", "gain_top20_pts", "gain_top10_pts", "coins_juges", "verdict"}}."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import variables as V  # noqa: E402
from bot import decider  # noqa: E402
from bot.config import Config  # noqa: E402


def evaluate(rows: list[dict], cfg) -> dict:
    used, src = V.union_rows([], rows)
    out = {}
    for key, variables in (("tw_type", decider.TWEET_FEATURES), ("tend_terme", decider.TREND_FEATURES),
                           ("kol_n", decider.KOL_FEATURES), ("dev_lances", decider.DEV_FEATURES)):
        def measured(r, age, key=key):
            return {} if key in ((r.get("snapshots") or {}).get(str(age)) or {}) else None
        res = V.test_singles(used, src, cfg, measured, variables)
        for name, v in res["variables"].items():
            c = (v.get("tous") or {}).get("comparaison") or {}
            out[name] = {"prouve": str(c.get("verdict", "")).startswith("prouvé"),
                         "gain_top20_pts": c.get("gain_top20_pts"), "gain_top10_pts": c.get("gain_top10_pts"),
                         "coins_juges": (v.get("tous") or {}).get("juges"), "verdict": c.get("verdict")}
    return out


if __name__ == "__main__":
    cfg = Config(json.loads(sys.stdin.read()))
    cfg.warnings = []
    rows = decider.Decider._read(Path(sys.argv[1]) / "outcomes.jsonl")
    print(json.dumps(evaluate(rows, cfg), ensure_ascii=False))
