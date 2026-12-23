"""Onglet Analyse : à partir du suivi après coup (data/outcomes.jsonl), mesure ce que chaque filtre
a fait gagner ou rater, et propose des réglages.

Vocabulaire :
- « gagnant » : après la décision du bot, le coin a atteint l'objectif (x1,5 par défaut) AVANT de toucher le stop.
  C'est le pic qui compte (on aurait pu vendre là), pas le prix à la fin du suivi.
- « taux de gagnants » d'un groupe : part des coins du groupe qui étaient gagnants.
Les propositions comparent un groupe au taux moyen de tous les coins suivis. Avec peu de coins, le hasard
domine : aucune proposition n'est faite sous un nombre minimum de coins.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median

MIN_GROUP = 10          # coins minimum pour juger un filtre
MIN_AFFECTED = 6        # coins minimum touchés par un changement de réglage pour le proposer


@dataclass
class Param:
    path: str            # section.clé dans les réglages
    label: str
    feature: str         # valeur mesurée au moment de la décision
    op: str              # "max" : le coin passe si valeur <= seuil ; "min" : si valeur >= seuil
    family: str          # regex qui reconnaît la raison de rejet liée à ce réglage
    when: str = ""       # "snipe" | "observe" | "" : quels coins ce réglage concerne


PARAMS = [
    Param("prefilter.max_dev_initial_buy_pct", "Achat initial du créateur max (%)", "dev_pct", "max",
          r"le créateur a acheté"),
    Param("prefilter.max_bundle_pct", "Bundlers max (%)", "bundle_pct", "max", r"^bundlers :"),
    Param("prefilter.max_insider_pct", "Insiders max (%)", "insider_pct", "max", r"^insiders :"),
    Param("bonding.min_unique_buyers", "Acheteurs uniques min", "buyers", "min", r"^\d+ acheteurs <", "observe"),
    Param("bonding.min_buys", "Achats min", "buys", "min", r"^\d+ achats <", "observe"),
    Param("bonding.min_volume_sol", "Volume min (SOL)", "volume", "min", r"^volume .* SOL <", "observe"),
    Param("bonding.min_buy_sell_ratio", "Ratio achats/ventes min", "ratio", "min", r"^ratio achats/ventes", "observe"),
    Param("bonding.min_mcap_usd", "Market cap min ($)", "mcap_usd", "min", r"^market cap .* \$ < ", "observe"),
    Param("bonding.max_mcap_usd", "Market cap max ($)", "mcap_usd", "max", r"trop tard", "observe"),
    Param("snipe.max_entry_mcap_usd", "Snipe : market cap max à l'entrée ($)", "mcap_usd", "max",
          r"déjà trop monté", "snipe"),
    Param("snipe.min_first_buys", "Snipe : acheteurs minimum", "buyers", "min", r"acheteur\(s\) en", "snipe"),
]


def family(reason: str) -> str:
    """Raison de rejet sans les nombres : « bundlers : 14.2 % de l'offre > 10 % » → « bundlers : # % de l'offre > # % »."""
    r = re.sub(r"^snipe : ", "snipe · ", reason or "?")
    r = re.sub(r"\(lien X vers un profil seulement.*", "", r)
    r = re.sub(r"https?://\S+", "…", r)
    return re.sub(r"[+-]?\d[\d.,]*", "#", r).strip()[:90]


def load(path: Path, profile: str | None = None, days: float | None = None) -> list[dict]:
    import time
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("verdict") not in ("gagnant", "perdant", "incertain") or (r.get("peak_x") or 0) > 500:
                    continue
                if profile and r.get("profile") != profile:
                    continue
                if days:
                    try:
                        if time.mktime(time.strptime(r["date"], "%Y-%m-%d %H:%M:%S")) < time.time() - days * 86400:
                            continue
                    except (KeyError, ValueError):
                        pass
                out.append(r)
    except OSError:
        pass
    return out


def stats(rows: list[dict]) -> dict:
    n = len(rows)
    if not n:
        return {"n": 0}
    peaks = [r["peak_x"] for r in rows]
    wins = sum(r["verdict"] == "gagnant" for r in rows)
    return {"n": n, "gagnants": wins, "taux": round(wins / n * 100, 1),
            "x2": round(sum(p >= 2 for p in peaks) / n * 100, 1), "x5": round(sum(p >= 5 for p in peaks) / n * 100, 1),
            "pic_median": round(median(peaks), 2),
            "stop_avant_pic": round(sum(bool(r.get("stop_before_peak")) for r in rows) / n * 100, 1)}


def _passes(value, op: str, threshold: float) -> bool:
    return value <= threshold if op == "max" else value >= threshold


def _candidates(current, op: str) -> list:
    is_int = isinstance(current, int) and not isinstance(current, bool)
    base = current if current else 1.0
    factors = (1.25, 1.5, 2.0) if op == "max" else (0.8, 0.6, 0.4)
    tighter = (0.75, 0.5) if op == "max" else (1.25, 1.5)
    vals = {round(base * f, 2) for f in factors + tighter}
    if current == 0 and op == "min":
        vals = {1, 2, 3}
    if is_int:
        vals = {int(round(v)) for v in vals}
    return sorted(v for v in vals if v >= 0 and v != current)


def _concerned(r: dict, p: Param) -> bool:
    f = r.get("features") or {}
    if p.when == "snipe":
        return bool(f.get("snipe"))
    if p.when == "observe":
        return not f.get("snipe") and not f.get("migrated")
    return True


def what_if(rows: list[dict], current: dict, overall_rate: float) -> list[dict]:
    """Pour chaque réglage, essaie d'autres seuils et compte les coins qui auraient changé de sort.

    Assouplir : coins bloqués UNIQUEMENT par ce réglage, qui seraient passés avec le nouveau seuil.
    Durcir    : coins qui ont passé ce réglage et qu'il aurait bloqués."""
    out = []
    for p in PARAMS:
        sec, key = p.path.split(".")
        cur = (current.get(sec) or {}).get(key)
        if cur is None:
            continue
        fam = re.compile(p.family)
        blocked_only, passed = [], []
        for r in rows:
            v = (r.get("features") or {}).get(p.feature)
            if v is None or not _concerned(r, p):
                continue
            reasons = r.get("reasons") or []
            first = re.sub(r"^snipe : ", "", reasons[0]) if reasons else ""
            if r["decision"] in ("rejeté", "écarté") and fam.search(first):
                if len(reasons) == 1:
                    blocked_only.append((v, r))
            elif r["decision"] in ("ACHAT", "rejeté", "non acheté"):
                passed.append((v, r))
        best = None
        for cand in _candidates(cur, p.op):
            looser = (cand > cur) if p.op == "max" else (cand < cur)
            if looser:
                group = [r for v, r in blocked_only if _passes(v, p.op, cand)]
            else:
                group = [r for v, r in passed if not _passes(v, p.op, cand)]
            if len(group) < MIN_AFFECTED:
                continue
            s = stats(group)
            gain = s["taux"] - overall_rate
            good = gain >= 10 if looser else gain <= -10
            if good and (best is None or abs(gain) * s["n"] > abs(best["ecart"]) * best["n"]):
                best = {"path": p.path, "label": p.label, "actuel": cur, "propose": cand,
                        "sens": "assouplir" if looser else "durcir", "n": s["n"], "gagnants": s["gagnants"],
                        "taux": s["taux"], "ecart": round(gain, 1), "pic_median": s["pic_median"]}
        if best:
            out.append(best)
    return sorted(out, key=lambda b: -abs(b["ecart"]) * b["n"])


def report(path: Path, current: dict, profile: str | None = None, days: float | None = None) -> dict:
    rows = load(path, profile, days)
    overall = stats(rows)
    by_decision = {d: stats([r for r in rows if r["decision"] == d]) for d in ("ACHAT", "rejeté", "écarté", "non acheté")}
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        if r["decision"] in ("rejeté", "écarté"):
            groups[family((r.get("reasons") or ["?"])[0])].append(r)
    filters = []
    rate = overall.get("taux", 0)
    for fam, rs in groups.items():
        s = stats(rs)
        if s["n"] < MIN_GROUP:
            verdict = "pas assez de données"
        elif s["taux"] >= rate + 10:
            verdict = "bloque des gagnants ⚠"
        elif s["taux"] <= rate * 0.6:
            verdict = "utile ✓"
        else:
            verdict = "neutre"
        filters.append({"raison": fam, **s, "verdict": verdict})
    filters.sort(key=lambda f: -f["n"])
    missed = sorted((r for r in rows if r["decision"] in ("rejeté", "écarté") and r["verdict"] == "gagnant"),
                    key=lambda r: -r["peak_x"])[:15]
    bought = sorted((r for r in rows if r["decision"] == "ACHAT"), key=lambda r: r.get("date", ""), reverse=True)[:30]
    slim = lambda r: {k: r.get(k) for k in ("date", "mint", "symbol", "decision", "reasons", "ref_mcap_usd",  # noqa: E731
                                           "peak_x", "peak_after_min", "low_before_peak_x", "verdict", "final_x",
                                           "stop_before_peak", "profile", "tp_multiple")}
    return {
        "global": overall, "par_decision": by_decision, "filtres": filters,
        "propositions": what_if(rows, current, rate) if overall.get("n", 0) >= 30 else [],
        "rates": [slim(r) for r in missed], "achats": [slim(r) for r in bought],
        "min_coins_propositions": 30,
    }


def found_at(r: dict) -> float:
    """Moment où le résultat du suivi a été connu (les anciens résultats n'ont que la date de décision)."""
    import time
    if r.get("checked_at"):
        return float(r["checked_at"])
    try:
        return time.mktime(time.strptime(r["date"], "%Y-%m-%d %H:%M:%S")) + float(r.get("horizon_min") or 30) * 60
    except (KeyError, ValueError):
        return 0.0


def missed(path: Path, period_sec: float = 0, limit: int = 60) -> dict:
    """Gagnants ratés repérés sur une période : coins rejetés/écartés qui ont atteint l'objectif avant le stop."""
    import time
    since = time.time() - period_sec if period_sec else 0
    rows = [r for r in load(path) if r["decision"] in ("rejeté", "écarté") and found_at(r) >= since]
    wins = sorted((r for r in rows if r["verdict"] == "gagnant"), key=lambda r: -r["peak_x"])
    keep = ("date", "mint", "symbol", "decision", "reasons", "ref_mcap_usd", "peak_x", "peak_after_min",
            "low_before_peak_x", "profile")
    return {"count": len(wins), "suivis": len(rows), "items": [{k: r.get(k) for k in keep} for r in wins[:limit]]}
