"""Objectif de vente choisi par l'IA selon la situation (2026.12.31-3, demande de l'utilisateur : « que ça soit elle qui
choisisse, pour être préparée à toute éventualité »).

Une situation = ce qui se passe autour du coin à 20 s : trader connu présent (et en live, ou plusieurs), coin déjà gros,
marché actif ou calme. À chaque réentraînement, pour chaque situation, l'IA compare sur les MÊMES coins l'objectif du
profil et des objectifs plus hauts (TARGETS), frais compris. Elle ne monte que si le gain est sûr (intervalle de
confiance par jours entiers au-dessus de zéro) et prend le gain le plus sûr, pas le plus gros. Sinon : objectif du profil.
Une situation précise encore trop rare suit la situation plus large (`parent`).

Avec un trader connu, l'espérance reçoit aussi un bonus ou un malus : écart moyen entre le vrai résultat de ces coins et ce
que l'IA prévoyait sur des jours jamais vus, réduit tant qu'il y a peu de coins.
2026.12.31-4 : le passé du créateur (DEVS, bot/devs.py) s'ajoute à la situation, avec son propre objectif et son propre
bonus / malus ; ce dernier seulement s'il est net (IC 90 % par jours qui exclut zéro), car il touche tous les coins.
Le stop, la mise et les contrôles de sécurité ne bougent pas ; simulation seulement (comme tout le décideur).
"""
from __future__ import annotations

from collections import defaultdict

from . import replay

TARGETS: dict[str, dict] = {f"x{v:g}".replace(".", ","): {"take_profit_multiple": v} for v in (1.7, 2.0, 2.5, 3.0)}
MIN_COINS = 30
MIN_DAYS = 5
WIDE = {"gros", "actif", "calme", "normal", "dev_nouveau"}
MIN_DAYS_WIDE = 10              # sans trader connu : avec 5 à 7 jours, le rejeu montait à x1,7 à tort (31/12)
SHRINK = 30
BONUS_CAP = 15.0
BIG_MCAP = 8_000.0

# De la plus précise à la plus large : la première qui correspond décide. (clé, nom affiché, parent, confiance exigée)
# 99 % quand il n'y a pas de trader connu : beaucoup de coins concernés, beaucoup d'essais.
SITUATIONS = [
    ("connu_live", "trader connu en live", "connu", 0.95),
    ("connus_2", "plusieurs traders connus", "connu", 0.95),
    ("connu", "trader connu présent", None, 0.95),
    ("gros", "coin déjà au-dessus de 8 000 $", None, 0.99),
    ("actif", "marché actif", None, 0.99),
    ("calme", "marché calme", None, 0.99),
    ("normal", "le reste", None, 0.99),
]
# Passé du créateur : une seule classe par coin, sans parent (rien n'est supposé tant qu'il n'y a pas assez de coins).
DEVS = [
    ("dev_usine", "créateur qui fait migrer presque tout (10 coins et plus)", None, 0.95),
    ("dev_migre", "créateur : au moins 10 % de coins migrés", None, 0.95),
    ("dev_rare", "créateur : moins de 10 % de coins migrés", None, 0.95),
    ("dev_serie", "créateur : 5 coins ou plus, aucun migré", None, 0.95),
    ("dev_peu", "créateur : 1 à 4 coins, aucun migré", None, 0.95),
    ("dev_nouveau", "créateur : premier coin", None, 0.99),
]
NAMES = {k: n for k, n, _p, _l in SITUATIONS + DEVS}


def dev_class(f: dict) -> str | None:
    n, mig = f.get("dev_lances"), f.get("dev_migres") or 0
    if n is None:
        return None
    if not n:
        return "dev_nouveau"
    pct = 100 * mig / n
    if n >= 10 and pct >= 50:                       # probable auto-achat de toute la courbe (65 migrés sur 65 vus le 31/12)
        return "dev_usine"
    if mig:
        return "dev_migre" if pct >= 10 else "dev_rare"
    return "dev_serie" if n >= 5 else "dev_peu"


def matches(f: dict, ctx: dict | None, limits: list | None) -> list[str]:
    """Situations d'un coin, de la plus précise à la plus large."""
    n = f.get("kol_n") or 0
    if n:
        return [k for k, ok in (("connu_live", f.get("kol_live")), ("connus_2", n >= 2), ("connu", True)) if ok]
    if (f.get("mcap_usd") or 0) >= BIG_MCAP:
        return ["gros"]
    t = (ctx or {}).get("trades_min")
    if t is not None and limits:
        if t > limits[1]:
            return ["actif"]
        if t < limits[0]:
            return ["calme"]
    return ["normal"]


def market_limits(ctxs: list) -> list | None:
    """Marché calme / actif : tiers bas et haut des achats-ventes par minute vus par le bot."""
    v = sorted(c["trades_min"] for c in ctxs if (c or {}).get("trades_min") is not None)
    return [v[len(v) // 3], v[2 * len(v) // 3]] if len(v) >= 300 else None


def fit(feats: list[dict], nets: list[dict], ctxs: list, dates: list[str], predict_before=None) -> dict:
    """nets[i] : {"standard": net %, "x1,7": net %, …} du même coin. predict_before(jour, indices) -> espérances prévues
    par un modèle entraîné sur les jours d'avant (None si trop peu de données)."""
    limits = market_limits(ctxs)
    groups: dict[str, list[int]] = defaultdict(list)
    for i, f in enumerate(feats):
        for k in matches(f, ctxs[i], limits):
            groups[k].append(i)
        if dev_class(f):
            groups[dev_class(f)].append(i)
    out = {}
    for key, _name, parent, level in reversed(SITUATIONS + DEVS):           # la plus large d'abord : les précises s'y réfèrent
        idx = groups.get(key) or []
        days = {dates[i][:10] for i in idx}
        up = out.get(parent) or {}
        r = {"coins": len(idx), "jours": len(days), "cible": up.get("cible", "standard"), "bonus": up.get("bonus", 0.0),
             "assez": len(idx) >= MIN_COINS and len(days) >= (MIN_DAYS_WIDE if key in WIDE else MIN_DAYS)}
        out[key] = r
        if not r["assez"]:
            continue
        mean = {t: sum(nets[i][t] for i in idx) / len(idx) for t in nets[idx[0]]}
        r["net"] = {t: round(v, 1) for t, v in mean.items()}
        best, r["gain_ic"] = 0.0, {}
        choice = "standard" if mean.get(r["cible"], 0.0) < mean["standard"] else r["cible"]
        for t in mean:
            if t == "standard":
                continue
            gain = defaultdict(list)
            for i in idx:
                gain[dates[i][:10]].append(nets[i][t] - nets[i]["standard"])
            lo, hi = (v / len(idx) for v in replay.bootstrap_ci(gain, n=1000, level=level))
            r["gain_ic"][t] = [round(lo, 1), round(hi, 1)]
            if lo > best:
                best, choice = lo, t
        r["cible"] = choice
        if key.startswith(("connu", "dev_")) and predict_before is not None:
            gaps, by_day = [], {}
            for day in sorted(days):
                today = [i for i in idx if dates[i][:10] == day]
                pred = predict_before(day, today)
                if pred is not None:
                    by_day[day] = [_clip(nets[i][choice]) - p for i, p in zip(today, pred)]
                    gaps += by_day[day]
            clear = True
            if key.startswith("dev_") and gaps:
                lo, hi = replay.bootstrap_ci(by_day, n=1000)
                clear = len(by_day) >= MIN_DAYS and (lo > 0 or hi < 0)
            if len(gaps) >= MIN_COINS and clear:
                r["bonus"] = round(max(-BONUS_CAP, min(BONUS_CAP, sum(gaps) / (len(gaps) + SHRINK))), 1)
    return {"limites": limits, "situations": out}


def _clip(v: float) -> float:
    from .decider import PNL_CLIP
    return max(PNL_CLIP[0], min(PNL_CLIP[1], v))


def pick(plan: dict, f: dict, ctx: dict | None) -> dict | None:
    """{"cle", "nom", "cible", "bonus", "dev"} pour un coin ; None sans réglages appris. L'objectif est celui de la
    situation ; si elle garde celui du profil, celui du créateur."""
    sits = (plan or {}).get("situations")
    if not sits:
        return None
    k = next((k for k in matches(f, ctx, plan.get("limites")) if sits.get(k)), None)
    d = dev_class(f)
    d = d if sits.get(d) else None
    if k is None and d is None:
        return None
    s, dev = sits.get(k) or {"cible": "standard", "bonus": 0.0}, sits.get(d)
    out = {"cle": k, "nom": NAMES.get(k, ""), "cible": s["cible"], "bonus": s["bonus"], "dev": None}
    if dev:
        out["dev"] = {"cle": d, "nom": NAMES[d], "cible": dev["cible"], "bonus": dev["bonus"]}
        out["bonus"] = round(max(-BONUS_CAP, min(BONUS_CAP, s["bonus"] + dev["bonus"])), 1)
        if s["cible"] not in TARGETS:
            out["cible"] = dev["cible"]
    if out["cible"] not in TARGETS:
        out["cible"] = "standard"
    return out
