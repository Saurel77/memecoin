"""Créateur de chaque coin connu, et son passé parmi les coins déjà vus (étape 3b, point 2).

Le compte « bonding curve » d'un coin pump.fun (adresse dérivée du mint : PDA ["bonding-curve", mint] du programme
pump.fun) contient l'adresse du créateur (octets 49 à 81, depuis la mise à jour « creator fee » de 2025). Il reste
lisible après la migration. Lecture groupée : getMultipleAccounts, 100 comptes par appel (RPC public, gratuit).

Passé du créateur au moment d'une décision (sans fuite du futur) :
- lancements = coins connus du même créateur, créés avant celui-ci (7 et 30 derniers jours) ;
- issues = seulement les coins dont le suivi de 30 min était fini avant la décision : « mort vite » (verdict mort, ou
  pic < x1,1 et fin < x0,5), « x2 » (pic ≥ x2) ou migré.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path

from .chainstream import b58decode, b58encode

log = logging.getLogger(__name__)

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
CREATOR_OFFSET = 49

# ---------------------------------------------------------------------------- ed25519 : un point est-il sur la courbe ?
_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(b: bytes) -> bool:
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    y %= _P
    u, v = (y * y - 1) % _P, (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    if x2 == 0:
        return not (b[31] >> 7)          # x = 0 : seul le signe positif est valide
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds: list[bytes], program: str) -> str:
    prog = b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + prog + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h)
    raise ValueError("aucune adresse dérivée")


def curve_address(mint: str) -> str:
    return find_pda([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM)


def creator_from_curve(raw: bytes) -> str | None:
    if len(raw) < CREATOR_OFFSET + 32:
        return None
    key = raw[CREATOR_OFFSET:CREATOR_OFFSET + 32]
    return None if key == bytes(32) else b58encode(key)


def fetch_creators(rpc, mints: list[str]) -> dict[str, str | None]:
    """mint -> créateur (None si le compte est absent ou trop ancien). rpc.call(méthode, params)."""
    import base64
    out: dict[str, str | None] = {}
    pairs = []
    for m in mints:
        try:
            pairs.append((m, curve_address(m)))
        except (ValueError, KeyError):
            out[m] = None
    for i in range(0, len(pairs), 100):
        chunk = pairs[i:i + 100]
        res = rpc.call("getMultipleAccounts", [[c for _m, c in chunk], {"encoding": "base64"}]) or {}
        for (m, _c), value in zip(chunk, res.get("value") or []):
            raw = base64.b64decode((value.get("data") or [""])[0]) if value else b""
            out[m] = creator_from_curve(raw) if value else None
    return out


# ---------------------------------------------------------------------------- passé du créateur
DAY = 86400.0


def _fate(r: dict) -> dict:
    """Issue d'un coin suivi : mort vite, x2, migré."""
    peak = r.get("peak_x")
    fin = str((r.get("historique") or {}).get("fin") or "")
    verdict = r.get("verdict")
    migrated = fin == "migré" or bool((r.get("historique") or {}).get("migre")) or verdict == "migré"
    dead = verdict == "mort" or fin == "mort" or (peak is not None and peak < 1.1 and (r.get("final_x") or 1) < 0.5)
    return {"dead": bool(dead), "x2": bool(peak is not None and peak >= 2), "migrated": migrated}


class CreatorIndex:
    """launches : créateur -> [(heure de création, mint)] ; fates : mint -> (heure où l'issue est connue, issue)."""

    def __init__(self):
        self.launches: dict[str, list[tuple[float, str]]] = {}
        self.fates: dict[str, tuple[float, dict]] = {}

    def add_launch(self, creator: str | None, created: float, mint: str):
        if creator:
            self.launches.setdefault(creator, []).append((created, mint))

    def add_fate(self, mint: str, known_at: float, row: dict):
        self.fates[mint] = (known_at, _fate(row))

    def finish(self):
        for v in self.launches.values():
            v.sort()

    def features(self, creator: str | None, mint: str, created: float, decided: float) -> dict:
        """Variables du créateur pour un coin créé à `created`, décidé à `decided` (epoch)."""
        if not creator:
            return {}
        before = [(t, m) for t, m in self.launches.get(creator, []) if t < created - 1 and m != mint]
        n7 = sum(1 for t, _m in before if t >= created - 7 * DAY)
        n30 = sum(1 for t, _m in before if t >= created - 30 * DAY)
        known = [self.fates[m][1] for _t, m in before if m in self.fates and self.fates[m][0] <= decided]
        return {"createur_lances_7j": n7, "createur_lances_30j": n30, "createur_issues_connues": len(known),
                "createur_morts": sum(f["dead"] for f in known), "createur_x2": sum(f["x2"] for f in known),
                "createur_migres": sum(f["migrated"] for f in known),
                "createur_x2_ou_migres": sum(f["x2"] or f["migrated"] for f in known)}


# ---------------------------------------------------------------------------- données (direct + historique)
HORIZON_SEC = 30 * 60
LATENCE_SEC = 1.0
SIGNAL_DEAD = 2               # signal fantôme : le créateur a déjà au moins 2 coins morts vite (étude du 08/12/2026)
TARGET_JUDGED = 300           # réévaluation automatique à partir de 300 coins signalés jugés
REFRESH_SEC = 30 * 60


def _ts(date: str) -> float:
    return time.mktime(time.strptime(date, "%Y-%m-%d %H:%M:%S"))


def _jsonl(path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def known_coins(data: Path) -> dict[str, float]:
    """mint -> heure de création (≈ décision − âge) de tous les coins vus en direct ou dans l'historique."""
    out: dict[str, float] = {}
    for r in _jsonl(data / "decisions.jsonl"):
        try:
            if r.get("source") == "courbe":
                out.setdefault(r["mint"], _ts(r["date"]) - float(r.get("age") or 0))
        except (KeyError, ValueError, TypeError):
            continue
    for r in _jsonl(data / "outcomes.jsonl"):
        try:
            out.setdefault(r["mint"], _ts(r["date"]) - float((r.get("features") or {}).get("age") or 0))
        except (KeyError, ValueError, TypeError):
            continue
    for r in _jsonl(data / "historique.jsonl"):
        try:
            out[r["mint"]] = _ts(r["historique"]["creation"])
        except (KeyError, ValueError, TypeError):
            continue
    return out


def load_creators(data: Path) -> dict:
    try:
        return json.loads((data / "createurs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def build_index(data: Path, creators: dict, coins: dict[str, float]) -> CreatorIndex:
    """Lancements de chaque créateur, et issues des coins suivis (connues 30 min après la décision)."""
    idx = CreatorIndex()
    for m, created in coins.items():
        idx.add_launch(creators.get(m), created, m)
    for r in _jsonl(data / "outcomes.jsonl"):
        if r.get("verdict") in (None, "aberrant", "introuvable"):
            continue
        try:
            idx.add_fate(r["mint"], _ts(r["date"]) + float(r.get("horizon_min") or 30) * 60, r)
        except (KeyError, ValueError):
            continue
    for r in _jsonl(data / "historique.jsonl"):
        try:
            idx.add_fate(r["mint"], _ts(r["historique"]["creation"]) + LATENCE_SEC + 20 + HORIZON_SEC, r)
        except (KeyError, ValueError):
            continue
    idx.finish()
    return idx


# ---------------------------------------------------------------------------- réévaluation du signal fantôme
def evaluate(rows: list[dict], idx: CreatorIndex, creators: dict, coins: dict, cfg, since: float) -> dict:
    """Coins jugés depuis `since` (jamais vus lors de l'étude) : résultat net à 20 s (sortie standard de l'IA) des
    coins signalés (créateur avec ≥ SIGNAL_DEAD coins morts vite) et des autres, et ce qu'aurait donné le fait de les
    éviter, jour par jour (intervalle de confiance à 90 %)."""
    from collections import defaultdict
    from . import decider, replay
    pol, costs = decider.policies(cfg)["standard"], replay.costs_from_cfg(cfg)
    flagged, others = [], []
    by_day: dict[str, list] = defaultdict(list)
    for r in decider.training_rows(rows):
        if float(r.get("checked_at") or 0) < since:
            continue
        f = r.get("features") or {}
        flag = f.get("fantome_createur")
        if flag is None:
            created = coins.get(r["mint"])
            if created is None:
                continue
            flag = idx.features(creators.get(r["mint"]), r["mint"], created, created + LATENCE_SEC + 20).get(
                "createur_morts", 0) >= SIGNAL_DEAD
        pts = decider.aligned_points(r, 20)
        s = replay.simulate(pts, pol, costs) if pts else None
        if s is None:
            continue
        (flagged if flag else others).append(s["pnl_pct"])
        by_day[r["date"][:10]].append((bool(flag), s["pnl_pct"]))
    out = {"coins_signales_juges": len(flagged), "autres_coins_juges": len(others), "objectif": TARGET_JUDGED}

    def stats(v):
        return {"coins": len(v), "net_moyen": round(sum(v) / len(v), 2) if v else None,
                "gagnants_pct": round(sum(x > 0 for x in v) / len(v) * 100, 1) if v else None}
    out["signales"], out["autres"] = stats(flagged), stats(others)
    if len(flagged) >= TARGET_JUDGED:
        gain = {d: (sum(y for fl, y in v if not fl) / max(1, sum(1 for fl, _y in v if not fl)))
                - sum(y for _fl, y in v) / len(v) for d, v in by_day.items() if any(not fl for fl, _y in v)}
        ci = replay.bootstrap_ci({d: [g] for d, g in gain.items()})
        mean_gain = sum(gain.values()) / len(gain) if gain else 0.0
        out["gain_en_les_evitant_pts"] = round(mean_gain, 2)
        out["ic90"] = [round(ci[0], 2), round(ci[1], 2)]
        out["jours"] = len(gain)
        out["verdict"] = ("utile : éviter ces coins améliore le résultat net" if ci[0] > 0 else
                          "nuisible : ces coins font mieux que les autres" if ci[1] < 0 else
                          "pas d'effet prouvé sur le résultat net")
    return out


class CreatorWatch:
    """En tâche de fond : index des créateurs (rafraîchi toutes les 30 min), signal fantôme pour chaque coin décidé,
    et réévaluation automatique du signal quand TARGET_JUDGED coins signalés ont été jugés (résultat dans
    data/fantome_createur.json, message dans le journal et bandeau dans l'interface)."""

    def __init__(self, data_dir: Path, rpc=None, cfg_getter=None):
        self.data = Path(data_dir)
        self.rpc, self.cfg_getter = rpc, cfg_getter
        self.idx: CreatorIndex | None = None
        self.creators: dict = {}
        self.coins: dict = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self.state_path = self.data / "fantome_createur.json"
        self.state = self._load_state()

    def _load_state(self) -> dict:
        try:
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        if not st.get("debut"):
            st["debut"] = time.time()
            st["signal"] = f"créateur avec au moins {SIGNAL_DEAD} coins morts vite (mode fantôme, sans effet)"
            self._save(st)
        return st

    def _save(self, st: dict):
        try:
            self.state_path.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            log.debug("fantome_createur.json : %s", exc)

    # -------- utilisé par le moteur
    def note_launch(self, mint: str, creator: str | None, created: float):
        if not creator:
            return
        with self.lock:
            self.creators.setdefault(mint, creator)
            if self.idx is not None and mint not in self.coins:
                self.coins[mint] = created
                self.idx.launches.setdefault(creator, []).append((created, mint))
                self.idx.launches[creator].sort()

    def features(self, creator: str | None, mint: str, created: float, now: float) -> dict:
        with self.lock:
            if self.idx is None or not creator:
                return {}
            f = self.idx.features(creator, mint, created, now)
        f["fantome_createur"] = f.get("createur_morts", 0) >= SIGNAL_DEAD
        return f

    def status(self) -> dict:
        return {k: self.state.get(k) for k in ("debut", "suivi", "evaluation", "alerte_le")}

    # -------- tâche de fond
    def start(self):
        threading.Thread(target=self._run, name="createurs", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(5)
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:
                log.warning("Index des créateurs impossible : %s", exc)
            self._stop.wait(REFRESH_SEC)

    def refresh(self):
        coins = known_coins(self.data)
        creators = load_creators(self.data)
        for r in _jsonl(self.data / "outcomes.jsonl"):        # créateurs notés par le moteur depuis 2026.12.08-2
            c = (r.get("features") or {}).get("createur_courbe")
            if c:
                creators.setdefault(r["mint"], c)
        with self.lock:
            creators.update({m: c for m, c in self.creators.items() if c})
        missing = [m for m in coins if m not in creators]
        if missing and self.rpc is not None and hasattr(self.rpc, "call"):
            from . import credits
            try:
                creators.update(credits.tagged("créateurs des coins (fantôme)", fetch_creators)(self.rpc, missing))
            except Exception as exc:
                log.debug("créateurs illisibles : %s", exc)
        try:
            (self.data / "createurs.json").write_text(json.dumps(creators), encoding="utf-8")
        except OSError:
            pass
        idx = build_index(self.data, creators, coins)
        with self.lock:
            self.idx, self.creators, self.coins = idx, creators, coins
        self._evaluate()

    def _evaluate(self):
        if self.cfg_getter is None or self.state.get("evaluation"):
            return
        rows = list(_jsonl(self.data / "outcomes.jsonl"))
        hist = {r["mint"]: r for r in _jsonl(self.data / "historique.jsonl")}
        rows = list(hist.values()) + [r for r in rows if r.get("mint") not in hist]
        with self.lock:
            idx, creators, coins = self.idx, dict(self.creators), dict(self.coins)
        ev = evaluate(rows, idx, creators, coins, self.cfg_getter(), self.state["debut"])
        self.state["suivi"] = {k: ev[k] for k in ("coins_signales_juges", "autres_coins_juges", "objectif")}
        if "verdict" in ev:
            self.state["evaluation"] = ev
            self.state["alerte_le"] = time.strftime("%Y-%m-%d %H:%M")
            log.warning("🔔 Signal fantôme « créateur avec ≥ %d coins morts vite » : %d coins signalés jugés → %s "
                        "(éviter ces coins : %+.1f pts de résultat net, IC 90 %% %s). Détail : %s",
                        SIGNAL_DEAD, ev["coins_signales_juges"], ev["verdict"], ev["gain_en_les_evitant_pts"],
                        ev["ic90"], self.state_path)
        self._save(self.state)
