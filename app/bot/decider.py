"""Décideur par token : l'IA choisit, coin par coin, s'il faut acheter et avec quelle façon de sortir.

Remplace, pour les coins de la bonding curve, les seuils fixes de l'observation (acheteurs, achats, volume, ratio,
market cap min/max, top 10…). Ce qui reste fixe, devant lui : pré-filtres on-chain (bundlers, insiders, snipers),
lien X, Mayhem, portefeuilles liés, créateur qui vend, mint/freeze authority, et tous les garde-fous de
bot/guardrails.py (mise, stop max, perte max du jour, mode réel).

Comment il décide (à 20 s d'âge, l'âge de la « photo standard ») :
1. il estime, pour chaque façon de sortir (EXITS), le résultat NET qu'aurait un achat maintenant ;
2. il garde la meilleure ; il achète seulement si elle dépasse une marge (choisie sur les jours passés) ;
3. si AUCUNE marge n'a été rentable sur les jours passés (cas au 07/12/2026 : tout est négatif une fois les frais
   comptés), il passe en EXPLORATION : il achète seulement les coins qu'il classe dans ses 10 % meilleurs, pour
   mesurer ses choix en simulation réelle. Ces achats sont marqués « exploration ».

Comment il apprend : chaque coin suivi après coup (acheté ou non) a une photo à 20 s et une trajectoire ; le
rejeu (bot/replay.py) donne son résultat net pour CHAQUE façon de sortir. Une régression linéaire (ridge,
pur Python) par façon de sortir apprend à prédire ce résultat. Réentraînement toutes les 3 h.

Évaluation honnête : jour par jour, entraîné uniquement sur les jours précédents (validation glissante).
Il ne décide qu'en SIMULATION (jamais en mode réel tant qu'il n'est pas validé).
"""
from __future__ import annotations

import json
import statistics
import logging
import math
import threading
import time
from collections import defaultdict
from pathlib import Path

from . import guardrails, replay

log = logging.getLogger(__name__)

DECISION_AGE = 20                 # s : âge de la décision (= première « photo standard »)
MIN_ROWS = 300                    # coins d'entraînement minimum
MIN_DAYS = 2                      # jours de données minimum
RETRAIN_SEC = 3 * 3600
PNL_CLIP = (-100.0, 150.0)        # résultats extrêmes ramenés (un x20 isolé ne doit pas tout dicter)
L2 = 8.0                          # pénalité ridge (forte : peu de données)
MARGINS = (0.0, 5.0, 10.0, 20.0)  # marges candidates (espérance nette minimale, %)
MIN_TRADES_FOR_MARGIN = 10        # une marge n'est retenue que si elle a fait assez de trades en validation
EXPLORE_TOP = 0.10                # exploration : part des coins les mieux classés achetés quand rien n'est rentable

# Expérience réelle (23/12/2026) : les achats de l'IA en simulation, comparés au résultat rejoué des mêmes coins.
# Sur ses 40 premiers achats : prévu −4,8 %, rejoué −9,7 %, réel −13,9 % en moyenne. Le rejeu est donc un peu trop
# beau ; dès qu'il y a assez de trades comparables, l'écart moyen (réel − rejoué) est retiré des résultats de
# validation avant de choisir une marge. Seulement s'il est négatif : l'expérience ne peut que rendre l'IA plus prudente.
EXPERIENCE_SINCE = "2026-12-15"   # sans sortie enregistrée avec le trade : seulement les réglages de sortie actuels
                                  # (profil « claude » changé le 14/12 ; coûts simulés corrigés le 08/12)
EXPERIENCE_MIN = 30               # trades comparables minimum pour corriger
EXPERIENCE_CAP = 15.0             # correction maximale (points)

# Façons de sortir proposées à l'IA : changements par rapport aux sorties du profil. Choisies a priori (pas
# ajustées sur les données, pour ne pas sur-apprendre). Le stop passe par les garde-fous : jamais plus large
# que celui du profil.
EXITS: dict[str, dict] = {
    "rapide": {"take_profit_multiple": 1.3, "take_profit_mode": "tout", "stop_loss_pct": 20.0,
               "no_takeoff_exit": True, "no_takeoff_minutes": 5.0},
    "standard": {},
    "coureur": {"take_profit_multiple": 2.0, "take_profit_mode": "mise", "stop_loss_pct": 25.0,
                "trailing_stop_pct": 35.0},
}

# Coins où un trader connu est présent (bot/kols.py), 2026.12.31-2 : l'IA règle SEULE deux choses à chaque
# réentraînement, à partir de ces coins-là (demande de l'utilisateur : « c'est à elle de gérer toute seule »).
# 1. L'objectif de la sortie « standard » : celui du profil, sauf si un objectif plus haut a fait mieux sur les MÊMES coins
#    (écart moyen, IC 95 % par jours entiers au-dessus de zéro). Elle revient d'elle-même à celui du profil sinon.
# 2. Un bonus (ou malus) sur l'espérance : écart moyen entre leur vrai résultat et ce que l'IA prévoyait sur des jours jamais
#    vus, réduit tant qu'il y a peu de coins (n / (n + KOL_SHRINK)).
# Le stop, la mise et les contrôles de sécurité ne bougent pas.
KOL_EXITS: dict[str, dict] = {"connu x1,7": {"take_profit_multiple": 1.7}, "connu x2": {"take_profit_multiple": 2.0}}
KOL_MIN = 30                      # coins avec un trader connu avant tout réglage
KOL_MIN_DAYS = 5
KOL_SHRINK = 30
KOL_BONUS_CAP = 15.0

# Communs à toutes les sorties de l'IA : seules les règles rejouables (objectif, stop, trailing, paliers, « ne décolle
# pas », durée max) et les sorties de sécurité (créateur qui vend, gros holder, liquidité) s'appliquent. La sortie
# « coin figé » du profil n'est pas rejouable : l'IA n'a jamais appris avec elle, elle ne s'applique donc pas
# (07/12 : les deux positions TESLA SI « coureur » coupées à −9 % au bout de 60 s).
AI_EXIT_COMMON = {"stall_exit": False}

# Coins écartés par un garde-fou : ils n'arriveraient jamais jusqu'à l'IA, donc pas dans son apprentissage
SAFETY_REASONS = ("portefeuilles liés", "mint authority", "freeze authority", "extensions Token-2022",
                  "créateur banni", "impossible de lire le token")


def _log1p(v):
    if v is None:
        return None
    try:
        return math.log1p(max(float(v), 0.0))
    except (TypeError, ValueError):
        return None


FEATURES = [
    ("créateur %", lambda f: _log1p(f.get("dev_pct"))),
    ("bundlers %", lambda f: _log1p(f.get("bundle_pct"))),
    ("insiders %", lambda f: _log1p(f.get("insider_pct"))),
    ("snipers %", lambda f: _log1p(f.get("snipe_pct"))),
    ("acheteurs", lambda f: _log1p(f.get("buyers"))),
    ("achats", lambda f: _log1p(f.get("buys"))),
    ("ventes", lambda f: _log1p(f.get("sells"))),
    ("volume SOL", lambda f: _log1p(f.get("volume"))),
    ("ratio achats/ventes", lambda f: None if f.get("ratio") is None else math.log(min(max(f["ratio"], 0.05), 50))),
    ("market cap", lambda f: None if not f.get("mcap_usd") else math.log(max(f["mcap_usd"], 100))),
    ("top 10 %", lambda f: _log1p(f.get("top10_pct"))),
    ("plus gros %", lambda f: _log1p(f.get("max_wallet_pct"))),
    ("variation 30 s", lambda f: None if f.get("change30") is None else max(min(f["change30"], 300), -90) / 100),
    ("créateur a vendu %", lambda f: _log1p(f.get("dev_sold_pct"))),
    ("portefeuilles gagnants", lambda f: _log1p(f.get("smart"))),
]

# Variables candidates (2026.12.08-2) : portefeuilles neufs parmi les 20 premiers acheteurs (bot/fresh.py). Pas dans
# FEATURES tant que tools/variables.py (famille « neufs ») ne les a pas prouvées en résultat net sur des jours jamais vus.
FRESH_FEATURES = [
    ("neufs (20 premiers)", lambda f: _log1p(f.get("neufs_n")) if f.get("neufs_verifies") else None),
    ("neufs % des acheteurs", lambda f: None if f.get("neufs_part_acheteurs") is None
     else f["neufs_part_acheteurs"] / 100),
    ("neufs % de l'offre", lambda f: _log1p(f.get("neufs_part_offre")) if f.get("neufs_verifies") else None),
]


def _rank(v):
    return None if v is None else _log1p(v - 1)


def _signed_log(v):
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return math.copysign(math.log1p(abs(v)), v)


def _flag(k):
    return lambda f: None if not f.get("tw_lu") else float(bool(f.get(k)))


# Variables candidates (2026.12.23-2) : tweet rattaché au coin (bot/tweets.py, collecte en mode fantôme). Pas dans
# FEATURES sans preuve (tools/variables.py, familles « tweet_repetition » et « tweet »).
# Répétition : calculable aussi pour les anciens coins (lien X des décisions passées).
TWEET_REPEAT_FEATURES = [
    ("tweet : rang du coin sur ce tweet", lambda f: _rank(f.get("tw_rang"))),
    ("tweet : coins sur ce tweet dans l'heure", lambda f: _rank(f.get("tw_rang_1h"))),
    ("tweet : âge du tweet à la création (min)", lambda f: _signed_log(f.get("tw_age_min"))),
    ("tweet : coins précédents morts vite", lambda f: _log1p(f.get("tw_prec_morts")) if f.get("tw_rang") else None),
    ("tweet : coins précédents x2 ou migrés", lambda f: _log1p(f.get("tw_prec_x2")) if f.get("tw_rang") else None),
    ("auteur : coins sur ses tweets (7 j)", lambda f: _log1p(f.get("tw_auteur_coins_7j"))),
    ("auteur : coins morts vite", lambda f: _log1p(f.get("tw_auteur_morts"))
     if f.get("tw_auteur_coins_7j") is not None else None),
    ("nom déjà lancé (24 h)", lambda f: _log1p(f.get("nom_relances_24h"))),
    ("ticker déjà lancé (24 h)", lambda f: _log1p(f.get("ticker_relances_24h"))),
]
# Lecture du tweet (FxTwitter) : seulement les coins vus depuis 2026.12.23-2.
TWEET_READ_FEATURES = [
    ("tweet : likes", lambda f: _log1p(f.get("tw_likes")) if f.get("tw_lu") else None),
    ("tweet : vues", lambda f: _log1p(f.get("tw_vues")) if f.get("tw_lu") else None),
    ("tweet : engagement par minute", lambda f: _log1p(f.get("tw_engagement_min")) if f.get("tw_lu") else None),
    ("tweet : gain de likes par minute", lambda f: _signed_log(f.get("tw_likes_gain_min"))),
    ("auteur : abonnés", lambda f: _log1p(f.get("tw_auteur_abonnes")) if f.get("tw_lu") else None),
    ("auteur : âge du compte (j)", lambda f: _log1p(f.get("tw_auteur_compte_jours")) if f.get("tw_lu") else None),
    ("auteur certifié", _flag("tw_auteur_certifie")),
    ("auteur = compte du coin", _flag("tw_auteur_nom_coin")),
    ("nom ou ticker dans le tweet", _flag("tw_nom_dans_texte")),
    ("vidéo ou photo", lambda f: None if not f.get("tw_lu") or "tw_media" not in f
     else float(f.get("tw_media") in ("video", "photo"))),
    ("tweet crypto (coin, $, pump…)", _flag("tw_crypto_dans_texte")),
    ("liens externes", lambda f: _log1p(f.get("tw_liens_externes")) if f.get("tw_lu") else None),
]
TWEET_FEATURES = TWEET_REPEAT_FEATURES + TWEET_READ_FEATURES


def _share(f, k):
    n = f.get("tend_connus") or 0
    return f.get(k, 0) / n if n >= 3 else None


# Variables candidates (2026.12.28-1) : tendances du moment (bot/trends.py). Hors FEATURES sans preuve.
TREND_FEATURES = [
    ("tendance : même terme depuis 1 h", lambda f: _log1p(f.get("tend_1h"))),
    ("tendance : même terme depuis 6 h", lambda f: _log1p(f.get("tend_6h"))),
    ("tendance : accélération", lambda f: _log1p(f.get("tend_montee"))),
    ("tendance : comptes différents (6 h)", lambda f: _log1p(f.get("tend_auteurs_6h"))),
    ("tendance : part des précédents x2 ou migrés", lambda f: _share(f, "tend_x2")),
    ("tendance : part des précédents morts", lambda f: _share(f, "tend_morts")),
]


# Variables candidates (2026.12.31-1) : traders connus présents sur le coin (bot/kols.py). Hors FEATURES sans preuve.
KOL_FEATURES = [
    ("trader connu : combien ont acheté", lambda f: _log1p(f.get("kol_n"))),
    ("trader connu : SOL achetés", lambda f: _log1p(f.get("kol_sol"))),
    ("trader connu : revend déjà", lambda f: _log1p(f.get("kol_vendu"))),
]


def accepted_features(data_dir) -> list:
    """FEATURES + les candidats que l'utilisateur a acceptés (data/signaux.json, bot/signals.py)."""
    from .signals import read_state
    names = set(read_state(data_dir).get("acceptes") or [])
    return FEATURES + [(n, fn) for n, fn in TWEET_FEATURES + TREND_FEATURES + KOL_FEATURES if n in names]


# ---------------------------------------------------------------------------- façons de sortir
def exit_overrides(cfg, name: str) -> dict:
    """Changements de sortie autorisés par les garde-fous (le stop ne peut que se resserrer)."""
    ov = {f"exit.{k}": v for k, v in {**AI_EXIT_COMMON, **{**EXITS, **KOL_EXITS}.get(name, {})}.items()}
    ok, _ = guardrails.filter_overrides(cfg, ov)
    return {k.split(".", 1)[1]: v for k, v in ok.items()}


def exit_cfg(cfg, name: str):
    """Réglages du profil avec la façon de sortir `name`."""
    from .config import Config
    ov = exit_overrides(cfg, name)
    if not ov:
        return cfg
    data = cfg.to_dict()
    data["exit"].update(ov)
    c = Config(data)
    c.warnings = []
    return c


def policies(cfg) -> dict[str, dict]:
    return {name: replay.policy_from_cfg(exit_cfg(cfg, name)) for name in EXITS}


def kol_policies(cfg) -> dict[str, dict]:
    """Objectifs plus hauts que celui du profil seulement."""
    return {n: replay.policy_from_cfg(exit_cfg(cfg, n)) for n, ov in KOL_EXITS.items()
            if ov["take_profit_multiple"] > cfg.exit.take_profit_multiple}


# ---------------------------------------------------------------------------- modèle linéaire
class Linear:
    def __init__(self, d: dict | None = None, features: list | None = None):
        d = d or {}
        self.mean, self.std, self.w = d.get("mean", []), d.get("std", []), d.get("w", [])
        self.features = features or FEATURES          # autre liste : essais de variables (tools/variables.py)

    @property
    def ready(self) -> bool:
        return len(self.w) == 2 * len(self.features) + 1

    def vector(self, f: dict) -> list[float]:
        out = []
        for i, (_, fn) in enumerate(self.features):
            try:
                v = fn(f)
            except Exception:
                v = None
            if v is None:
                out += [0.0, 1.0]
            else:
                out += [(v - self.mean[i]) / (self.std[i] or 1.0), 0.0]
        return out + [1.0]

    def predict(self, f: dict) -> float:
        return sum(a * b for a, b in zip(self.w, self.vector(f)))

    def to_dict(self) -> dict:
        return {"mean": self.mean, "std": self.std, "w": self.w}


def _stats(feats: list[dict], features: list | None = None):
    mean, std = [], []
    for _, fn in features or FEATURES:
        vals = []
        for f in feats:
            try:
                v = fn(f)
            except Exception:
                v = None
            if v is not None:
                vals.append(v)
        m = sum(vals) / len(vals) if vals else 0.0
        s = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)) if len(vals) > 1 else 1.0
        mean.append(m)
        std.append(s or 1.0)
    return mean, std


def fit_ridge(feats: list[dict], ys: list[float], l2: float = L2, features: list | None = None) -> Linear:
    from .learn import _solve
    mean, std = _stats(feats, features)
    m = Linear({"mean": mean, "std": std}, features)
    xs = [m.vector(f) for f in feats]
    d = len(xs[0])
    a = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for x, y in zip(xs, ys):
        for i in range(d):
            if x[i]:
                b[i] += x[i] * y
                ai = a[i]
                for j in range(d):
                    if x[j]:
                        ai[j] += x[i] * x[j]
    for i in range(d - 1):                       # pas de pénalité sur le biais
        a[i][i] += l2
    m.w = _solve(a, b)
    return m


# ---------------------------------------------------------------------------- données
def _is_migrated(r: dict) -> bool:
    return str(r.get("source", "")).startswith("migr") or bool((r.get("features") or {}).get("migrated"))


def aligned_points(r: dict, age: int = DECISION_AGE) -> list | None:
    """Trajectoire du coin en multiple du prix À `age` s (20 s : moment où l'IA décide), à partir de celle
    enregistrée depuis la décision des règles. Coin « mort » sans trajectoire : prix plat."""
    f20 = (r.get("snapshots") or {}).get(str(age)) or {}
    mc20, ref = f20.get("mcap_usd"), r.get("ref_mcap_usd")
    pts = replay.merge_paths(r.get("path"), r.get("fine_path"))
    if not pts:
        if r.get("verdict") == "mort":
            return [(0.0, 1.0, 1.0, 1.0), (30.0, 1.0, 1.0, 1.0)]
        return None
    if not mc20 or not ref or r.get("note"):
        return None
    k = ref / mc20                                 # prix à la décision des règles / prix à 20 s
    if not 0.2 <= k <= 5:
        return None
    age_dec = (r.get("features") or {}).get("age")
    shift = ((age_dec if age_dec is not None else DECISION_AGE) - age) / 60
    out = [(0.0, 1.0, 1.0, 1.0)]
    for t, hi, lo, cl in pts:
        t2 = t + shift
        if t2 <= 0:
            continue
        out.append((t2, hi * k, lo * k, cl * k))
    if len(out) == 1:
        return None
    if shift > 0:                                  # entre 20 s et la décision, on ne connaît que le prix d'arrivée
        out.insert(1, (shift, max(1.0, k), min(1.0, k), k))
    return out


def training_rows(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        if _is_migrated(r) or r.get("decision") not in ("rejeté", "ACHAT", "non acheté", "historique"):
            continue
        if r.get("verdict") in ("aberrant", "introuvable", None):
            continue
        f = r.get("features") or {}
        if f.get("snipe") or not (r.get("snapshots") or {}).get(str(DECISION_AGE)):
            continue
        first = (r.get("reasons") or [""])[0]
        if any(s in first for s in SAFETY_REASONS):
            continue
        out.append(r)
    return out


def source_of(r: dict) -> str:
    return "historique" if r.get("source") == "historique" else "direct"


def labels(rows: list[dict], cfg, with_sources: bool = False, peaks: list | None = None, known: list | None = None,
           names: dict | None = None):
    """(photos à 20 s, {sortie: résultat net %}, dates[, sources]) pour les coins dont on peut rejouer la trajectoire.
    sources : « direct » (vu par le bot) ou « historique » (reconstitué, tools/historique.py).
    known : reçoit, par coin, {sortie: résultat net %} de « standard » et des KOL_EXITS si un trader connu (`names` :
    adresse -> nom) y était à 20 s, sinon None."""
    from .kols import of_row
    pols = policies(cfg)
    kol_pols = kol_policies(cfg) if known is not None else {}
    costs = replay.costs_from_cfg(cfg)
    feats, ys, dates, srcs = [], [], [], []
    for r in rows:
        pts = aligned_points(r)
        if pts is None:
            continue
        res = {}
        for name, pol in pols.items():
            s = replay.simulate(pts, pol, costs)
            if s is None:
                break
            res[name] = s["pnl_pct"]
        if len(res) != len(pols):
            continue
        feats.append(r["snapshots"][str(DECISION_AGE)])
        if peaks is not None:
            peaks.append(peak_before_stop(pts, pols["standard"]["stop_pct"]))
        if known is not None:
            k = of_row(r, names or {}, DECISION_AGE)
            known.append({"standard": res["standard"], **{n: replay.simulate(pts, p, costs)["pnl_pct"]
                                                          for n, p in kol_pols.items()}} if k and k["kol_n"] else None)
        ys.append(res)
        dates.append(r.get("date", ""))
        srcs.append(source_of(r))
    return (feats, ys, dates, srcs) if with_sources else (feats, ys, dates)


def _clip(v: float) -> float:
    return max(PNL_CLIP[0], min(PNL_CLIP[1], v))


def fit_all(feats: list[dict], ys: list[dict], features: list | None = None) -> dict[str, Linear]:
    return {name: fit_ridge(feats, [_clip(y[name]) for y in ys], features=features) for name in EXITS}


def choose(models: dict[str, Linear], f: dict) -> tuple[str, float, dict]:
    evs = {name: m.predict(f) for name, m in models.items()}
    best = max(evs, key=evs.get)
    return best, evs[best], evs


def fit_known(feats: list[dict], ys: list[dict], known: list, dates: list[str], features: list | None = None,
              min_train: int = 100) -> dict:
    """Réglages propres aux coins où un trader connu est présent : {"coins", "jours", "sortie", "bonus", "essais"}."""
    idx = [i for i, k in enumerate(known) if k]
    days = {dates[i][:10] for i in idx}
    out = {"coins": len(idx), "jours": len(days), "min_coins": KOL_MIN, "sortie": "standard", "bonus": 0.0, "essais": {}}
    if len(idx) < KOL_MIN or len(days) < KOL_MIN_DAYS:
        return out
    mean = lambda name: round(sum(known[i][name] for i in idx) / len(idx), 1)    # noqa: E731
    out["net_standard"] = mean("standard")
    best = 0.0
    for name in [n for n in known[idx[0]] if n != "standard"]:
        gain = defaultdict(list)
        for i in idx:
            gain[dates[i][:10]].append(known[i][name] - known[i]["standard"])
        lo, hi = (round(v / len(idx), 1) for v in replay.bootstrap_ci(gain, level=0.95))
        out["essais"][name] = {"net": mean(name), "gain": round(mean(name) - out["net_standard"], 1), "ic95": [lo, hi]}
        if lo > best:                                # le gain le plus sûr, pas le plus gros
            best, out["sortie"] = lo, name
    gaps = []
    for day in sorted(days):
        train = [i for i, d in enumerate(dates) if d[:10] < day]
        if len(train) < min_train:
            continue
        m = fit_ridge([feats[i] for i in train], [_clip(ys[i]["standard"]) for i in train], features=features)
        gaps += [_clip(known[i][out["sortie"]]) - m.predict(feats[i]) for i in idx if dates[i][:10] == day]
    if len(gaps) >= KOL_MIN:
        bonus = sum(gaps) / (len(gaps) + KOL_SHRINK)
        out["bonus"] = round(max(-KOL_BONUS_CAP, min(KOL_BONUS_CAP, bonus)), 1)
    return out


def explore_threshold(models: dict[str, Linear], feats: list[dict]) -> float:
    """Espérance prévue au-dessus de laquelle un coin fait partie des EXPLORE_TOP mieux classés."""
    evs = sorted(choose(models, f)[1] for f in feats)
    if not evs:
        return float("inf")
    return evs[min(len(evs) - 1, int(len(evs) * (1 - EXPLORE_TOP)))]


# ---------------------------------------------------------------------------- sommet prévu (avis, sans effet)
# « Jusqu'où ce coin va monter ? » : plus haut atteint après 20 s, avant d'être descendu sous le stop (30 min). Affiché
# et noté, ne change ni les achats ni les ventes (essai du 30/12/2026 : vendre à ce sommet ne rapporte pas plus, et
# choisir les coins par lui donne plus de gagnants mais perd davantage).
PEAK_CAP = 10.0
PEAK_LEVELS = (1.5, 2.0)


def peak_before_stop(pts: list, stop_pct: float) -> float:
    """Plus haut (en multiple du prix à 20 s) atteint avant le premier passage sous le stop."""
    stop, best = 1 - stop_pct / 100, 1.0
    for _t, hi, lo, _cl in pts:
        if lo <= stop:
            break
        best = max(best, hi)
    return best


def fit_peak(feats: list[dict], peaks: list[float], features: list | None = None) -> dict[str, Linear]:
    models = {"x": fit_ridge(feats, [math.log(min(p, PEAK_CAP)) for p in peaks], features=features)}
    for x in PEAK_LEVELS:
        models[f"p{x:g}"] = fit_ridge(feats, [1.0 if p >= x else 0.0 for p in peaks], features=features)
    return models


def predict_peak(models: dict[str, Linear], f: dict) -> dict:
    """{"x": sommet prévu, "p_x1.5": chance en %, "p_x2": chance en %}."""
    out = {"x": round(min(max(math.exp(min(models["x"].predict(f), 5)), 1.0), PEAK_CAP), 2)}
    for level in PEAK_LEVELS:
        out[f"p_x{level:g}"] = round(100 * min(max(models[f"p{level:g}"].predict(f), 0.0), 1.0))
    return out


def peak_report(feats: list[dict], peaks: list[float], dates: list[str], features: list | None = None,
                min_train: int = 300) -> dict:
    """Ce que valent ces prévisions sur des jours jamais vus : le cinquième des coins jugés les plus prometteurs
    contre le cinquième jugé le moins prometteur, et ce qu'elle annonçait pour les coins qui ont vraiment monté."""
    pred = []                                        # (prévision, sommet réel)
    for day in sorted({d[:10] for d in dates})[1:]:
        train = [i for i, d in enumerate(dates) if d[:10] < day]
        test = [i for i, d in enumerate(dates) if d[:10] == day]
        if len(train) < min_train or not test:
            continue
        models = fit_peak([feats[i] for i in train], [peaks[i] for i in train], features)
        pred += [(predict_peak(models, feats[i]), peaks[i]) for i in test]
    if len(pred) < 100:
        return {"coins": len(pred)}
    pred.sort(key=lambda p: (p[0]["p_x1.5"], p[0]["x"]))
    fifth = len(pred) // 5
    share = lambda part: round(100 * sum(real >= 1.5 for _p, real in part) / len(part), 1)    # noqa: E731
    won = [(p, real) for p, real in pred if real >= 1.5]
    return {"coins": len(pred), "haut_x15_pct": share(pred[-fifth:]), "bas_x15_pct": share(pred[:fifth]),
            "gagnants": len(won),
            "gagnants_prevu_x": round(statistics.median(p["x"] for p, _ in won), 2) if won else None,
            "gagnants_reel_x": round(statistics.median(real for _, real in won), 2) if won else None}


def walk_forward(feats: list[dict], ys: list[dict], dates: list[str], sources: list[str] | None = None,
                 features: list | None = None, min_train: int = 100) -> dict:
    """Jour par jour : modèles entraînés sur les jours précédents seulement, décisions sur le jour suivant (jamais
    vu). Renvoie, pour chaque marge candidate (et pour l'exploration), les trades qu'aurait faits l'IA :
    [(date, sortie, résultat net %)]. Avec `sources`, aussi out["par_source"][marge][source] : mêmes trades,
    séparés entre coins vus en direct et coins de l'historique."""
    days = sorted({d[:10] for d in dates})
    out = {m: [] for m in MARGINS}
    out["exploration"] = []
    split = {m: defaultdict(list) for m in (*MARGINS, "exploration")}
    for day in days[1:]:
        train_i = [i for i, d in enumerate(dates) if d[:10] < day]
        test_i = [i for i, d in enumerate(dates) if d[:10] == day]
        if len(train_i) < min_train or not test_i:
            continue
        models = fit_all([feats[i] for i in train_i], [ys[i] for i in train_i], features)
        thr = explore_threshold(models, [feats[i] for i in train_i])
        for i in test_i:
            name, ev, _ = choose(models, feats[i])
            for m in MARGINS:
                if ev > m:
                    out[m].append((dates[i], name, ys[i][name]))
                    if sources:
                        split[m][sources[i]].append((dates[i], name, ys[i][name]))
            if ev >= thr:
                out["exploration"].append((dates[i], name, ys[i][name]))
                if sources:
                    split["exploration"][sources[i]].append((dates[i], name, ys[i][name]))
    if sources:
        out["par_source"] = {m: dict(v) for m, v in split.items()}
    return out


def _table(trades: list) -> dict:
    pnl = [p for _, _, p in trades]
    return {"trades": len(pnl), "pnl_moyen_pct": round(sum(pnl) / len(pnl), 2) if pnl else None,
            "pnl_total_pct": round(sum(pnl), 1),
            "gagnants_pct": round(sum(p > 0 for p in pnl) / len(pnl) * 100, 1) if pnl else None}


def pick_margin(wf: dict, direct: dict | None = None) -> tuple[float | None, dict]:
    """Marge qui a donné le meilleur résultat net en validation (assez de trades). None : aucune n'est rentable.
    `direct` ({marge: trades sur les coins vus en direct}) : par prudence, une marge n'est pas retenue si elle perd
    sur les coins du direct (dès qu'il y en a assez) — l'historique est rejoué, pas vécu."""
    table = {m: _table(trades) for m, trades in wf.items()}
    ok = [m for m in MARGINS if table[m]["trades"] >= MIN_TRADES_FOR_MARGIN and table[m]["pnl_total_pct"] > 0]
    if direct is not None:
        ok = [m for m in ok if len(direct.get(m) or []) < MIN_TRADES_FOR_MARGIN or _table(direct[m])["pnl_total_pct"] > 0]
    if not ok:
        return None, table
    return max(ok, key=lambda m: (table[m]["pnl_total_pct"], m)), table


def _num(v) -> float:
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def real_trades(journal_path: Path) -> dict[str, dict]:
    """{mint: {"date", "pnl_pct", "ferme"}} depuis le journal des trades simulés (achat puis ventes)."""
    import csv
    out: dict[str, dict] = {}
    try:
        with open(journal_path, encoding="utf-8", newline="") as fh:
            for t in csv.DictReader(fh, delimiter=";"):
                m = t.get("mint")
                if not m:
                    continue
                if t.get("action") == "ACHAT":
                    out[m] = {"date": t.get("date", ""), "cost": -_num(t.get("sol")), "pnl": 0.0, "ferme": False}
                elif m in out:
                    out[m]["pnl"] += _num(t.get("pnl_sol"))
                    out[m]["ferme"] = out[m]["ferme"] or t.get("trade_ferme") == "oui"
    except OSError:
        return {}
    return {m: {"date": v["date"], "pnl_pct": v["pnl"] / v["cost"] * 100, "ferme": v["ferme"]}
            for m, v in out.items() if v["cost"] > 0}


def experience(rows: list[dict], journal: dict[str, dict], cfg) -> dict:
    """Achats de l'IA : espérance prévue, résultat rejoué de la sortie choisie, résultat réel du trade simulé.
    « correction » (≤ 0, en points) : à retirer des résultats rejoués, dès EXPERIENCE_MIN trades comparables."""
    pols = policies(cfg)
    costs = replay.costs_from_cfg(cfg)
    prevu, rejoue, reel = [], [], []
    for r in rows:
        ia = (r.get("features") or {}).get("ia") or {}
        t = journal.get(r.get("mint"))
        if r.get("decision") != "ACHAT" or not ia.get("buy") or not t or not t["ferme"]:
            continue
        pol = ia.get("politique")              # sortie exacte du trade (depuis 2026.12.23-1)
        if pol is None:
            if t["date"][:10] < EXPERIENCE_SINCE or ia.get("sortie") not in pols:
                continue
            pol = pols[ia["sortie"]]
        if ia.get("esperance") is None:
            continue
        pts = aligned_points(r)
        s = replay.simulate(pts, pol, costs) if pts else None
        if s is None:
            continue
        prevu.append(float(ia["esperance"]))
        rejoue.append(_clip(s["pnl_pct"]))
        reel.append(_clip(t["pnl_pct"]))
    n = len(reel)
    mean = (lambda xs: round(sum(xs) / len(xs), 1) if xs else None)
    gap = round(sum(a - b for a, b in zip(reel, rejoue)) / n, 1) if n else None
    corr = 0.0
    if n >= EXPERIENCE_MIN and gap is not None and gap < 0:
        corr = max(-EXPERIENCE_CAP, gap)
    return {"trades": n, "min_trades": EXPERIENCE_MIN, "depuis": EXPERIENCE_SINCE, "prevu_moyen": mean(prevu),
            "rejoue_moyen": mean(rejoue), "reel_moyen": mean(reel), "ecart_reel_rejoue": gap,
            "correction": round(corr, 1)}


def _shift(trades: list, pts: float) -> list:
    return [(d, n, p + pts) for d, n, p in trades] if pts else trades


# ---------------------------------------------------------------------------- le décideur
class Decider:
    def __init__(self, data_dir: Path, cfg_getter=None):
        self.dir = Path(data_dir)
        self.path = self.dir / "decider.json"
        self.outcomes_path = self.dir / "outcomes.jsonl"
        self.history_path = self.dir / "historique.jsonl"
        self.journal_path = self.dir / "trades_paper.csv"
        self.cfg_getter = cfg_getter              # fonction qui renvoie les réglages actuels du profil
        self.models: dict[str, Linear] = {}
        self.margin: float | None = None
        self.explore: float | None = None
        self.peak: dict[str, Linear] = {}
        self.known: dict = {}                     # réglages des coins où un trader connu est présent (fit_known)
        self.status: dict = {"etat": "en attente de données"}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            by_name = dict(FEATURES + TWEET_FEATURES + TREND_FEATURES + KOL_FEATURES)
            feats = [(n, by_name[n]) for n in d["features"]] if d.get("features") else None
            self.models = {k: Linear(v, feats) for k, v in (d.get("models") or {}).items()}
            self.margin = d.get("margin")
            self.explore = d.get("explore")
            self.known = d.get("connu") or {}
            self.status = d.get("status") or self.status
            self.peak = {k: Linear(v, feats) for k, v in (d.get("sommet") or {}).items()}
            if set(self.models) != set(EXITS) or not all(m.ready for m in self.models.values()):
                self.models = {}                   # ancienne version : réentraînement
            if len(self.peak) != 1 + len(PEAK_LEVELS) or not all(m.ready for m in self.peak.values()):
                self.peak = {}
        except (OSError, ValueError, KeyError):      # KeyError : signal disparu du code → réentraînement
            pass

    @property
    def ready(self) -> bool:
        return bool(self.models)

    def decide(self, f: dict) -> dict:
        """{"buy", "mode", "sortie", "esperance", "toutes", "marge", "seuil_exploration"} pour une photo à 20 s.
        mode : « rentable » (espérance > marge validée) ou « exploration » (parmi les mieux classés)."""
        with self.lock:
            models, margin, explore, peak, known = self.models, self.margin, self.explore, self.peak, self.known
        if not models:
            return {"buy": False, "mode": None, "sortie": None, "esperance": None, "toutes": {}, "marge": margin,
                    "raison": "pas encore entraînée"}
        name, ev, evs = choose(models, f)
        kol = None
        if f.get("kol_n") and known.get("sortie"):   # trader connu présent : objectif et espérance réglés par l'IA
            target = known["sortie"] if known["sortie"] in KOL_EXITS else "standard"
            evs = {(target if k == "standard" else k): v + (known["bonus"] if k == "standard" else 0.0)
                   for k, v in evs.items()}
            name = max(evs, key=evs.get)
            ev = evs[name]
            kol = {"noms": f.get("kol_noms") or [], "sortie": target, "bonus": known["bonus"]}
        mode = None
        if margin is not None:
            mode = "rentable" if ev > margin else None
        elif explore is not None and ev >= explore:
            mode = "exploration"
        return {"buy": mode is not None, "mode": mode, "sortie": name, "esperance": round(ev, 1),
                "sommet": predict_peak(peak, f) if peak else None, "connu": kol,
                "toutes": {k: round(v, 1) for k, v in evs.items()}, "marge": margin,
                "seuil_exploration": None if explore is None else round(explore, 1)}

    @staticmethod
    def _read(path: Path) -> list[dict]:
        rows = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return rows

    def _rows(self) -> list[dict]:
        """Coins vus en direct + coins de l'historique. Un coin présent des deux côtés garde sa ligne du direct
        (sinon il compterait deux fois)."""
        rows = self._read(self.outcomes_path)
        live = {r.get("mint") for r in rows if (r.get("snapshots") or {}).get(str(DECISION_AGE))}
        seen = set()
        for r in self._read(self.history_path):
            m = r.get("mint")
            if m in live or m in seen:
                continue
            seen.add(m)
            rows.append(r)
        return rows

    def retrain(self, rows: list[dict] | None = None, cfg=None) -> dict:
        cfg = cfg or (self.cfg_getter() if self.cfg_getter else None)
        if cfg is None:
            return self.status
        rows = training_rows(rows if rows is not None else self._rows())
        exp = experience(rows, real_trades(self.journal_path), cfg)
        from .kols import load_list
        names = {a: w["nom"] for w in load_list(self.dir) for a in w["adresses"]}
        peaks: list = []
        known: list = []
        feats, ys, dates, srcs = labels(rows, cfg, with_sources=True, peaks=peaks, known=known, names=names)
        days = sorted({d[:10] for d in dates})
        st = {"coins": len(feats), "jours": len(days), "min_coins": MIN_ROWS, "min_jours": MIN_DAYS,
              "maj": time.strftime("%Y-%m-%d %H:%M"), "sorties": list(EXITS),
              "coins_par_source": {s: srcs.count(s) for s in ("direct", "historique")}}
        if len(feats) < MIN_ROWS or len(days) < MIN_DAYS:
            st["etat"] = "en apprentissage (pas assez de données)"
            self.status = st
            return st
        used = accepted_features(self.dir)
        wf = walk_forward(feats, ys, dates, srcs, features=used)
        ps = wf.get("par_source") or {}
        c = exp["correction"]                        # expérience réelle : rejeu ramené vers le réel (≤ 0)
        margin, table = pick_margin({m: _shift(wf[m], c) for m in MARGINS},
                                    {m: _shift((ps.get(m) or {}).get("direct", []), c) for m in MARGINS})
        table["exploration"] = _table(_shift(wf["exploration"], c))
        by_src = {k: {src: _table(_shift((ps.get(k) or {}).get(src, []), c)) for src in ("direct", "historique")}
                  for k in (*MARGINS, "exploration")}
        models = fit_all(feats, ys, used)
        peak = fit_peak(feats, peaks, used)
        st["sommet"] = peak_report(feats, peaks, dates, used)
        st["connu"] = kol = fit_known(feats, ys, known, dates, used)
        explore = None if margin is not None else explore_threshold(models, feats)
        best_rows = wf.get(margin if margin is not None else MARGINS[0]) or []
        by_exit = defaultdict(int)
        for _, name, _ in best_rows:
            by_exit[name] += 1
        st.update({
            "etat": "actif" if margin is not None else "exploration (aucune marge rentable sur les jours passés)",
            "marge": margin, "seuil_exploration": None if explore is None else round(explore, 1),
            "validation": {str(k): v for k, v in table.items()},
            "validation_par_source": {str(k): v for k, v in by_src.items()},
            "sorties_choisies_validation": dict(by_exit),
            "experience": exp,
            "moyenne_par_sortie_pct": {n: round(sum(y[n] for y in ys) / len(ys), 1) for n in EXITS},
            "signaux_acceptes": [n for n, _ in used[len(FEATURES):]],
            "poids": {n: {used[i][0]: round(m.w[2 * i], 2) for i in range(len(used))}
                      for n, m in models.items()},
        })
        with self.lock:
            self.models, self.margin, self.explore, self.status = models, margin, explore, st
            self.peak, self.known = peak, kol
        try:
            self.path.write_text(json.dumps({"models": {k: m.to_dict() for k, m in models.items()},
                                             "margin": margin, "explore": explore, "status": st,
                                             "features": [n for n, _ in used], "connu": kol,
                                             "sommet": {k: m.to_dict() for k, m in peak.items()}},
                                            ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
        v = table[margin] if margin is not None else table["exploration"]
        log.info("🤖 Décideur IA réentraîné : %d coins sur %d jours — %s, validation : %d trades, %s en moyenne",
                 len(feats), len(days), f"marge {margin:g} %" if margin is not None else "exploration (rien de rentable)",
                 v["trades"], "–" if v["pnl_moyen_pct"] is None else f"{v['pnl_moyen_pct']:+.1f} %")
        return st

    # -------- tâche de fond
    def start(self):
        threading.Thread(target=self._run, name="decideur", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        last = 0.0
        self._stop.wait(30)
        while not self._stop.is_set():
            if time.time() - last > RETRAIN_SEC or (not self.ready and time.time() - last > 1800):
                last = time.time()
                try:
                    self.retrain()
                except Exception as exc:
                    log.warning("Décideur IA : entraînement impossible : %s", exc)
            self._stop.wait(60)
