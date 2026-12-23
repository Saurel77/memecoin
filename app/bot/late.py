"""Point 5 (décider plus tard) : comparaison automatique de l'achat à 20 s, 90 s et 3 min.

Le moteur prend des photos à 90 s et 3 min depuis 2026.12.08-2 (le collecteur d'historique aussi, en lecture
groupée). Toutes les 30 min, on compte les coins qui ont la photo à 20 s ET à l'âge tardif ; dès que chaque âge a au
moins TARGET_JUDGED coins jugés sur des jours jamais vus, on lance la comparaison (tools/variables.py,
`test_late_full` : décideur appris sur les jours d'avant à chaque âge, résultat net, direct et historique séparés),
on écrit le résultat dans data/decision_tardive.json, un message dans le journal et un bandeau dans l'interface.
Aucune décision ne change : c'est à l'utilisateur de décider.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
AGES = (90, 180)
TARGET_JUDGED = 300
CHECK_SEC = 1800


def _variables():
    tools = str(ROOT / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import variables
    return variables


def count_pairs(rows: list[dict], ages=AGES) -> dict:
    """Coins utilisables (comme le décideur) qui ont la photo à 20 s et à chaque âge tardif."""
    from . import decider
    out = {a: 0 for a in ages}
    for r in decider.training_rows(rows):
        snaps = r.get("snapshots") or {}
        if "20" not in snaps:
            continue
        for a in ages:
            if str(a) in snaps:
                out[a] += 1
    return out


def summarize(res: dict) -> dict:
    """Résumé compact du résultat de test_late_full (pour l'état et le bandeau)."""
    out = {}
    for age, r in res.items():
        key = f"a_{age.split()[0]}_s"
        per = {}
        for s in ("tous", "direct", "historique"):
            v = r.get(s) or {}
            if not v.get("coins_juges"):
                continue
            c = v.get("comparaison") or {}
            per[s] = {"coins_juges": v["coins_juges"], "jours": v["jours"],
                      "net_20s_top20": v["a_20_s"]["top 20 %"]["net_moyen"],
                      "net_tardif_top20": v[key]["top 20 %"]["net_moyen"],
                      "gain_top20_pts": c.get("gain_top20_pts"), "gain_top10_pts": c.get("gain_top10_pts"),
                      "jours_gagnes": c.get("jours_gagnes"), "ic90": c.get("ic90_gain_par_jour"),
                      "verdict": c.get("verdict")}
        out[age] = per
    return out


class LateWatch:
    def __init__(self, data_dir: Path, cfg_getter):
        self.data = Path(data_dir)
        self.cfg_getter = cfg_getter
        self._stop = threading.Event()
        self.state_path = self.data / "decision_tardive.json"
        try:
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {"debut": time.time(), "objectif": f"{TARGET_JUDGED} coins jugés à 90 s et à 3 min"}
            self._save()

    def _save(self):
        try:
            self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            log.debug("decision_tardive.json : %s", exc)

    def status(self) -> dict:
        return {k: self.state.get(k) for k in ("suivi", "evaluation", "alerte_le")}

    def start(self):
        threading.Thread(target=self._run, name="decision-tardive", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(60)
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as exc:
                log.warning("Comparaison 20 s / 90 s / 3 min impossible : %s", exc)
            self._stop.wait(CHECK_SEC)

    def check(self, variables=None):
        if self.state.get("evaluation"):
            return
        V = variables or _variables()
        rows, live = V.load_rows(), V.load_live_rows()
        used, _src = V.union_rows(rows, live)
        pairs = count_pairs(used)
        self.state["suivi"] = {"coins_avec_photo": {f"{a} s": n for a, n in pairs.items()}}
        if min(pairs.values()) < TARGET_JUDGED:          # pas la peine de lancer le calcul
            self._save()
            return
        res = V.test_late_full(rows, live, self.cfg_getter())
        judged = {age: (r.get("tous") or {}).get("coins_juges", 0) for age, r in res.items()}
        self.state["suivi"]["coins_juges"] = judged
        if min(judged.values()) >= TARGET_JUDGED:
            ev = summarize(res)
            self.state["evaluation"] = ev
            self.state["alerte_le"] = time.strftime("%Y-%m-%d %H:%M")
            parts = [f"{age} : top 20 % {v['tous']['net_20s_top20']:+.1f} % à 20 s → {v['tous']['net_tardif_top20']:+.1f} % "
                     f"({v['tous']['verdict']})" for age, v in ev.items() if "tous" in v]
            log.warning("🔔 Acheter plus tard ? Comparaison sur des jours jamais vus, résultat net : %s. Détail : %s",
                        " ; ".join(parts), self.state_path)
        self._save()
