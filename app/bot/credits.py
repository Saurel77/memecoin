"""Compteur de crédits Helius (offre gratuite : 1 000 000 crédits par cycle d'un mois).

Barème Helius (docs « Helius Credits », relevé le 07/12/2026) :
- appel RPC standard (getTransaction, getSignaturesForAddress, getAccountInfo, getMultipleAccounts…) : 1 crédit ;
- API DAS (getAsset…) : 10 crédits ;
- WebSocket : 2 crédits par 0,1 Mo de données reçues (non compressées).

Le bot ne voit pas le compteur de Helius : il compte ce qu'il envoie lui-même, par usage (pré-analyse,
portefeuilles liés, prix des courbes…) et par heure (`data/credits.jsonl`). Le total du cycle part d'un
« calage » : la valeur lue sur le tableau de bord Helius à un moment donné (modifiable dans l'interface),
plus ce que le bot a compté depuis. Ce qui passe par Helius hors du bot (autre programme, autre PC) n'est vu
qu'au calage suivant.

Collecteur d'historique (tools/historique.py) : réserve de HISTORY_HELIUS_RESERVE crédits Helius par cycle
(`HistoryBudget`), comptée à part (il tourne hors du bot) ; une fois vide, RPC public gratuit.
"""
from __future__ import annotations

import calendar
import json
import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

QUOTA = 1_000_000
# Décidé le 07/12/2026 : Helius sert au bot en direct ; le collecteur d'historique n'a droit qu'à cette réserve par
# cycle (historique groupé Helius depuis le 08/12, ≈ 30 à 60 crédits par coin), ensuite RPC public gratuit.
HISTORY_HELIUS_RESERVE = 30_000
WS_BYTES_PER_UNIT = 100_000        # 0,1 Mo
WS_CREDITS_PER_UNIT = 2
METHOD_COSTS = {                   # le reste : 1 crédit
    "getAsset": 10, "getAssetBatch": 10, "getAssetsByOwner": 10, "getAssetsByCreator": 10,
    "getAssetsByAuthority": 10, "getAssetsByGroup": 10, "searchAssets": 10, "getAssetProof": 10,
    "getAssetProofBatch": 10, "getTransactionsForAddress": 10, "getSignaturesForAsset": 10, "getTokenAccounts": 10, "getNftEditions": 10,
}
# Valeur lue sur le tableau de bord Helius (A_FAIRE_CLAUDE_CODE.md) : point de départ par défaut
DEFAULT_CALAGE = {"credits": 402_743, "date": "2026-12-07 18:00:00", "fin_cycle": "2026-12-28 18:00:00"}
SAVE_EVERY_SEC = 300

# Usage déduit du fil qui fait l'appel (nom des fils du moteur), sauf si un usage est donné explicitement
THREAD_USAGE = [
    ("prescreen", "pré-analyse (bundlers, snipers, insiders)"),
    ("lies", "portefeuilles liés"),
    ("neufs", "portefeuilles neufs (20 premiers acheteurs)"),
    ("courbes", "prix des courbes (positions, trajectoire fine)"),
    ("metadata", "noms et liens des tokens"),
    ("engine", "moteur (sécurité du token, prix)"),
    ("chain-trades", "flux des trades (WebSocket)"),
    ("historique", "collecteur d'historique"),
    ("rattrapage", "rattrapage des copies (bot éteint)"),
]

# Économies possibles, par usage (proposées dans l'interface, jamais appliquées sans accord) :
# (part de cet usage économisée, ce qu'il faudrait changer, ce qu'on y perd)
SAVINGS = {
    "market cap des décisions affichées": (
        0.8, "relire la market cap des décisions affichées toutes les 15 s au lieu de 3 s (affichage seulement)",
        "les chiffres de la liste des décisions bougent moins vite ; aucun effet sur le trading"),
    "prix des courbes (coins observés, positions)": (
        0.65, "hors position, relire les courbes des coins observés toutes les 10 s au lieu de 3 s (le flux des "
        "trades donne déjà le prix à chaque trade ; la relecture n'est qu'un filet de sécurité)",
        "un coin sans trade voit son prix mis à jour moins souvent ; positions inchangées (1 s)"),
    "portefeuilles liés": (
        0.85, "ne chercher les portefeuilles liés que pour les coins que l'IA ou les règles veulent acheter",
        "l'achat attend quelques secondes de plus le résultat ; moins de coins notés « portefeuilles liés » "
        "dans les données"),
    "pré-analyse (bundlers, snipers, insiders)": (
        0.25, "vérifier l'historique de 4 premiers acheteurs au lieu de 8 (réglage « Premiers acheteurs vérifiés »)",
        "insiders un peu moins bien repérés"),
    "noms des tokens migrés (getAsset)": (
        1.0, "lire le nom des tokens migrés sur DexScreener (gratuit) au lieu de l'API DAS de Helius (10 crédits)",
        "nom parfois affiché quelques secondes plus tard"),
    "trajectoire fine (suivi après coup)": (
        0.5, "prix des coins suivis toutes les 10 s au lieu de 5 s",
        "le rejeu des stops est moins précis : à n'envisager qu'en dernier"),
    "coins rejetés morts (suivi)": (0.0, "", ""),
}

_local = threading.local()


@contextmanager
def usage(label: str):
    """Attribue les appels faits dans ce bloc (même fil) à `label`."""
    prev = getattr(_local, "label", None)
    _local.label = label
    try:
        yield
    finally:
        _local.label = prev


def tagged(label: str, fn):
    """Fonction qui exécute `fn` en attribuant ses appels à `label` (pour les tâches envoyées dans un pool)."""
    def run(*a, **kw):
        with usage(label):
            return fn(*a, **kw)
    return run


def current_usage() -> str:
    label = getattr(_local, "label", None)
    if label:
        return label
    name = threading.current_thread().name
    for prefix, lab in THREAD_USAGE:
        if name.startswith(prefix):
            return lab
    return "autre"


def is_helius(url: str | None) -> bool:
    return bool(url) and "helius" in url.split("?")[0].lower()


def _parse(d: str) -> datetime:
    return datetime.strptime(d, "%Y-%m-%d %H:%M:%S")


def _fmt(d: datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M:%S")


def _add_month(d: datetime) -> datetime:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


class CreditMeter:
    def __init__(self, data_dir: Path | None = None, quota: int = QUOTA):
        self.quota = quota
        self.lock = threading.Lock()
        self.path = self.state_path = None
        self.calage = dict(DEFAULT_CALAGE)
        self.started = time.time()
        self.history: list[dict] = []          # heures terminées (lues depuis credits.jsonl, 40 jours max)
        self._new_bucket(self._hour_key(time.time()))
        self._saved = 0.0
        if data_dir is not None:
            self.attach(Path(data_dir))

    # ------------------------------------------------------------------ fichiers
    def attach(self, data_dir: Path):
        """Branche le compteur sur data/ : reprend l'historique, le calage et l'heure en cours."""
        self.path = data_dir / "credits.jsonl"
        self.state_path = data_dir / "credits_state.json"
        cutoff = _fmt(datetime.now() - timedelta(days=40))
        hist = []
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        h = json.loads(line)
                    except ValueError:
                        continue
                    if h.get("heure", "") >= cutoff:
                        hist.append(h)
        except OSError:
            pass
        try:
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        with self.lock:
            self.history = hist
            if st.get("calage"):
                self.calage = st["calage"]
            if st.get("demarrage"):
                self.started = min(self.started, st["demarrage"])
            cur = st.get("heure_en_cours")
            if cur:
                if cur.get("heure") == self.bucket["heure"]:
                    self._merge(cur)
                elif not any(h.get("heure") == cur.get("heure") for h in self.history):
                    self._append(cur)                 # heure interrompue par un arrêt : on la garde
        self.save()

    def _hour_key(self, ts: float) -> str:
        return time.strftime("%Y-%m-%d %H:00:00", time.localtime(ts))

    def _new_bucket(self, key: str):
        self.bucket = {"heure": key, "credits": 0, "appels": 0, "ws_octets": 0,
                       "par_usage": defaultdict(int), "par_methode": defaultdict(int)}

    def _merge(self, h: dict):
        b = self.bucket
        for k in ("credits", "appels", "ws_octets"):
            b[k] += int(h.get(k) or 0)
        for k in ("par_usage", "par_methode"):
            for name, v in (h.get(k) or {}).items():
                b[k][name] += v

    @staticmethod
    def _plain(b: dict) -> dict:
        return {**b, "par_usage": dict(b["par_usage"]), "par_methode": dict(b["par_methode"])}

    def _append(self, h: dict):
        h = self._plain(h) if isinstance(h.get("par_usage"), defaultdict) else h
        self.history.append(h)
        if self.path is not None:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(h, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.debug("credits.jsonl illisible : %s", exc)

    def _roll(self, now: float):
        key = self._hour_key(now)
        if key != self.bucket["heure"]:
            if self.bucket["credits"] or self.bucket["appels"]:
                self._append(self.bucket)
            self._new_bucket(key)

    def save(self):
        if self.state_path is None:
            return
        with self.lock:
            st = {"calage": self.calage, "demarrage": self.started, "heure_en_cours": self._plain(self.bucket)}
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_path)
            self._saved = time.time()
        except OSError as exc:
            log.debug("credits_state.json illisible : %s", exc)

    def _maybe_save(self, now: float):
        if now - self._saved > SAVE_EVERY_SEC:
            threading.Thread(target=self.save, name="credits-save", daemon=True).start()
            self._saved = now

    # ------------------------------------------------------------------ comptage
    def note_rpc(self, method: str, label: str | None = None, now: float | None = None):
        now = now or time.time()
        cost = METHOD_COSTS.get(method, 1)
        lab = label or current_usage()
        with self.lock:
            self._roll(now)
            b = self.bucket
            b["credits"] += cost
            b["appels"] += 1
            b["par_usage"][lab] += cost
            b["par_methode"][method] += cost
        self._maybe_save(now)

    def note_ws(self, nbytes: int, label: str = "flux des trades (WebSocket)", now: float | None = None):
        """Octets reçus par WebSocket : crédits comptés par tranche entière de 0,1 Mo (le reste est gardé)."""
        now = now or time.time()
        with self.lock:
            self._roll(now)
            b = self.bucket
            before = b["ws_octets"] // WS_BYTES_PER_UNIT
            b["ws_octets"] += nbytes
            units = b["ws_octets"] // WS_BYTES_PER_UNIT - before
            if units:
                c = units * WS_CREDITS_PER_UNIT
                b["credits"] += c
                b["par_usage"][label] += c
                b["par_methode"]["websocket"] += c
        self._maybe_save(now)

    def set_calage(self, credits: int, fin_cycle: str | None = None, now: float | None = None):
        """Valeur lue sur le tableau de bord Helius maintenant (et, si connue, la date de remise à zéro)."""
        now_dt = datetime.fromtimestamp(now or time.time()).replace(microsecond=0)
        if credits < 0 or credits > self.quota * 10:
            raise ValueError("nombre de crédits invalide")
        with self.lock:
            cal = {"credits": int(credits), "date": _fmt(now_dt), "fin_cycle": self.calage.get("fin_cycle")}
            if fin_cycle:
                end = _parse(fin_cycle if len(fin_cycle) > 10 else fin_cycle + " " + now_dt.strftime("%H:%M:%S"))
                if end <= now_dt:
                    raise ValueError("la remise à zéro doit être dans le futur")
                cal["fin_cycle"] = _fmt(end)
            self.calage = cal
        self.save()

    # ------------------------------------------------------------------ lecture
    def _hours(self) -> list[dict]:
        with self.lock:
            return list(self.history) + [self._plain(self.bucket)]

    def _counted_since(self, hours: list[dict], since: str) -> int:
        """Crédits comptés depuis `since` (l'heure qui contient `since` compte au prorata)."""
        total = 0.0
        for h in hours:
            start = h["heure"]
            end = _fmt(_parse(start) + timedelta(hours=1))
            if end <= since:
                continue
            if start >= since:
                total += h["credits"]
            else:
                frac = (_parse(end) - _parse(since)).total_seconds() / 3600
                total += h["credits"] * frac
        return int(round(total))

    def _cycle(self, now_dt: datetime) -> tuple[datetime, datetime, int]:
        """(début de la période comptée, fin du cycle, crédits déjà utilisés au début de cette période)."""
        cal_at = _parse(self.calage["date"])
        end = _parse(self.calage.get("fin_cycle") or DEFAULT_CALAGE["fin_cycle"])
        base, since = int(self.calage["credits"]), cal_at
        while end <= now_dt:                          # cycle(s) écoulé(s) depuis le calage : compteur remis à zéro
            since, base = end, 0
            end = _add_month(end)
        return since, end, base

    def report(self, now: float | None = None) -> dict:
        now = now or time.time()
        now_dt = datetime.fromtimestamp(now).replace(microsecond=0)
        hours = self._hours()
        since, end, base = self._cycle(now_dt)
        used = base + self._counted_since(hours, _fmt(since))
        midnight = now_dt.replace(hour=0, minute=0, second=0)
        today = self._counted_since(hours, _fmt(midnight))
        last24 = self._counted_since(hours, _fmt(now_dt - timedelta(hours=24)))
        measured_h = max(0.0, (now - max(self.started, (now_dt - timedelta(hours=24)).timestamp())) / 3600)
        active_h = sum(1 for h in hours if h["heure"] >= _fmt(now_dt - timedelta(hours=24)) and h["credits"] > 0)
        days_left = max(0.0, (end - now_dt).total_seconds() / 86400)
        # Rythme : sur 24 h réelles dès qu'on a 24 h de recul (le bot éteint la nuit compte pour zéro) ;
        # avant, on suppose prudemment qu'il tourne en continu au rythme mesuré.
        if measured_h >= 23.5:
            per_day, basis = last24, "dernières 24 h"
        elif measured_h >= 0.25:
            per_day, basis = last24 / measured_h * 24, f"mesuré sur {measured_h:.1f} h, supposé en continu"
        else:
            per_day, basis = None, "pas encore assez de mesures"
        projection = None if per_day is None else int(used + per_day * days_left)
        by_usage = defaultdict(int)
        by_method = defaultdict(int)
        cut = _fmt(now_dt - timedelta(hours=24))
        for h in hours:
            if h["heure"] >= cut:
                for k, v in (h.get("par_usage") or {}).items():
                    by_usage[k] += v
                for k, v in (h.get("par_methode") or {}).items():
                    by_method[k] += v
        tot = sum(by_usage.values()) or 1
        return {
            "quota": self.quota, "reserve_historique": HISTORY_HELIUS_RESERVE,
            "cycle_utilise": used, "cycle_pct": round(used / self.quota * 100, 1),
            "fin_cycle": _fmt(end), "jours_restants": round(days_left, 1),
            "aujourdhui": today, "dernieres_24h": last24, "heures_actives_24h": active_h,
            "par_jour": None if per_day is None else int(per_day), "base_rythme": basis,
            "projection_fin_cycle": projection,
            "projection_pct": None if projection is None else round(projection / self.quota * 100, 1),
            "calage": dict(self.calage),
            "par_usage_24h": [{"usage": k, "credits": v, "pct": round(v / tot * 100, 1)}
                              for k, v in sorted(by_usage.items(), key=lambda kv: -kv[1])],
            "par_methode_24h": dict(sorted(by_method.items(), key=lambda kv: -kv[1])),
            "heures": [{"heure": h["heure"][11:16], "jour": h["heure"][:10], "credits": h["credits"]}
                       for h in hours[-48:]],
            "economies": self._savings(by_usage, last24, per_day),
        }

    @staticmethod
    def _savings(by_usage: dict, last24: int, per_day: float | None) -> list[dict]:
        """Propositions classées par crédits économisés par jour (d'après la répartition mesurée sur 24 h)."""
        total = sum(by_usage.values())
        if not total or not per_day:
            return []
        out = []
        for lab, v in by_usage.items():
            frac, what, cost = SAVINGS.get(lab, (0.0, "", ""))
            if frac <= 0 or not what:
                continue
            gain = per_day * v / total * frac
            out.append({"usage": lab, "proposition": what, "inconvenient": cost,
                        "credits_par_jour": int(gain), "part_pct": round(v / total * 100, 1)})
        return sorted(out, key=lambda e: -e["credits_par_jour"])

class HistoryBudget:
    """Réserve Helius du collecteur d'historique : HISTORY_HELIUS_RESERVE crédits par cycle, comptés dans son propre
    état (il tourne à part du bot). `state` : dict modifié sur place ({"fin_cycle", "credits"})."""

    def __init__(self, state: dict, fin_cycle: str | None = None, reserve: int = HISTORY_HELIUS_RESERVE):
        self.state, self.reserve = state, reserve
        state.setdefault("fin_cycle", fin_cycle or DEFAULT_CALAGE["fin_cycle"])
        state.setdefault("credits", 0)

    def _roll(self, now: float | None = None):
        now_dt = datetime.fromtimestamp(now or time.time())
        end = _parse(self.state["fin_cycle"])
        while end <= now_dt:
            end, self.state["credits"] = _add_month(end), 0
        self.state["fin_cycle"] = _fmt(end)

    def allowed(self, now: float | None = None) -> bool:
        self._roll(now)
        return self.state["credits"] < self.reserve

    def spend(self, n: int = 1, now: float | None = None):
        self._roll(now)
        self.state["credits"] += n

    def left(self, now: float | None = None) -> int:
        self._roll(now)
        return max(0, self.reserve - self.state["credits"])


METER = CreditMeter()                 # compteur du processus (main.py le branche sur data/)
