"""Réévaluation automatique des signaux candidats (tweet, répétition, tendances), 2026.12.28-1.

À 300, 600, 1200 coins mesurés (hors premier jour), puis tous les 1200 : chaque candidat est ajouté seul au décideur
et jugé sur des jours jamais vus, résultat net (tools/signaux.py, dans un processus à part pour ne pas ralentir le
bot). Comme beaucoup de signaux sont essayés, un signal n'est PROPOSÉ que s'il est prouvé à deux paliers de suite.
L'IA ne l'utilise que si l'utilisateur clique sur « Accepter » (data/signaux.json, « acceptes »).
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
CHECK_SEC = 1800


def next_level(done: int) -> int:
    for lv in (300, 600, 1200):
        if done < lv:
            return lv
    return done + 1200


def read_state(data_dir: Path) -> dict:
    try:
        return json.loads((Path(data_dir) / "signaux.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def count_measured(path: Path) -> int:
    """Coins qui ont les mesures du tweet ou des tendances, sans compter le premier jour (jamais jugé)."""
    days: dict[str, set] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if '"tw_type"' not in line and '"tend_terme"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    days.setdefault(r["date"][:10], set()).add(r["mint"])
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        return 0
    return sum(len(days[d]) for d in sorted(days)[1:])


class SignalWatch:
    def __init__(self, data_dir: Path, cfg_getter, run=None):
        self.data = Path(data_dir)
        self.cfg_getter = cfg_getter
        self.run_eval = run or self._subprocess
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.state = read_state(self.data)
        self.coins = 0

    def _save(self):
        try:
            (self.data / "signaux.json").write_text(json.dumps(self.state, ensure_ascii=False, indent=1),
                                                    encoding="utf-8")
        except OSError as exc:
            log.debug("signaux.json : %s", exc)

    def _subprocess(self) -> dict:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "signaux.py"), str(self.data)], cwd=ROOT,
                           input=json.dumps(self.cfg_getter().to_dict()), capture_output=True, text=True,
                           encoding="utf-8", timeout=3 * 3600, creationflags=flags)
        if p.returncode:
            raise RuntimeError((p.stderr or "")[-400:])
        return json.loads(p.stdout.strip().splitlines()[-1])

    def check(self):
        self.coins = count_measured(self.data / "outcomes.jsonl")
        level = next_level(int(self.state.get("palier") or 0))
        if self.coins < level:
            return
        res = self.run_eval()                       # {nom: {"prouve": bool, "gain_top20_pts": …}}
        with self.lock:
            before = {n for n, r in (self.state.get("resultats") or {}).items() if r.get("prouve")}
            proven = [n for n, r in res.items() if r.get("prouve") and n in before
                      and n not in (self.state.get("acceptes") or [])]
            reached = level
            while next_level(reached) <= self.coins:
                reached = next_level(reached)
            self.state.update({"palier": reached, "le": time.strftime("%Y-%m-%d %H:%M"), "resultats": res,
                               "proposes": proven})
            self._save()
        if proven:
            log.warning("🔔 Signaux prouvés deux fois de suite (à accepter dans l'onglet Analyse) : %s",
                        ", ".join(proven))

    def accept(self, name: str, on: bool = True) -> bool:
        with self.lock:
            acc = [n for n in self.state.get("acceptes") or [] if n != name]
            if on:
                if name not in (self.state.get("proposes") or []):
                    return False
                acc.append(name)
                self.state["proposes"] = [n for n in self.state["proposes"] if n != name]
            self.state["acceptes"] = acc
            self._save()
        log.info("Signal « %s » %s", name, "accepté : l'IA l'utilisera au prochain entraînement" if on else "retiré")
        return True

    def status(self) -> dict:
        with self.lock:
            s = dict(self.state)
        res = s.get("resultats") or {}
        best = sorted(res.items(), key=lambda kv: -(kv[1].get("gain_top20_pts") or -1e9))[:5]
        return {"coins": self.coins, "prochain": next_level(int(s.get("palier") or 0)), "le": s.get("le"),
                "proposes": [{"nom": n, **res.get(n, {})} for n in s.get("proposes") or []],
                "acceptes": s.get("acceptes") or [], "meilleurs": [{"nom": n, **r} for n, r in best]}

    def start(self):
        threading.Thread(target=self._run, name="signaux", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(120)
        while not self._stop.is_set():
            try:
                self.check()
            except Exception as exc:
                log.warning("Réévaluation des signaux impossible : %s", exc)
            self._stop.wait(CHECK_SEC)
