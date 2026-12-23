"""Améliorations simples du décideur IA (demande du 14/12), en fantôme. Rien n'est adopté : data/selection_essai.json.

Constat : la market cap seule classe mieux les coins que le décideur à 15 variables (il sur-apprend). Trois essais,
tous jugés comme tools/variables.py : chaque jour, modèle entraîné sur les jours d'avant seulement, « achat » des
10 % / 20 % de coins les mieux classés du jour, résultat NET de frais avec la sortie choisie par le modèle.

1. `--etape 1` Moins de variables : sélection pas à pas en partant de la market cap seule. Une variable n'entre que
   si elle améliore le top 20 % sur les jours jamais vus ET sur chaque moitié de la période. Pour juger la méthode
   honnêtement, la sélection est refaite chaque jour avec les seuls jours d'avant (sélection « emboîtée »), puis le
   modèle choisi est jugé sur le jour suivant.
2. `--etape 2` Zone de market cap : la market cap en ligne droite (log) contre un terme au carré ou des tranches
   (< 5 k$, 5–8, 8–12, 12–20, > 20 k$).
3. `--etape 3` Poids des jours : même poids pour chaque jour (le 07/12 pèse plus de la moitié des coins), puis plus de
   poids aux jours récents (demi-vie de quelques jours, choisie sur les jours d'avant).

Calcul : la régression ridge du décideur (bot/decider.fit_ridge, mêmes variables centrées-réduites, mêmes indicateurs
de valeur manquante, même pénalité) est refaite à partir de sommes précalculées par jour, ce qui permet des milliers
d'essais en Python pur. tests/test_selection.py vérifie qu'elle donne les mêmes prévisions que le décideur.

Usage : .venv\\Scripts\\python.exe tools\\selection.py --etape 1   (ou 2, 3)
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import decider  # noqa: E402
from bot.learn import _solve  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "selection_essai.json"
EXITS = list(decider.EXITS)
MIN_TRAIN = 100
MIN_INNER_DAYS = 4          # jours jugés minimum (avant le jour testé) pour faire une sélection emboîtée
TOP = 0.20
MC_EDGES = (5_000, 8_000, 12_000, 20_000)
HALF_LIVES = (1.0, 2.0, 3.0, 5.0)   # jours


def _safe(fn, f):
    try:
        v = fn(f)
    except Exception:
        return None
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


# ---------------------------------------------------------------------------- variables de market cap (étape 2)
def _mc(f):
    v = f.get("mcap_usd")
    return float(v) if v else None


def mc_square(f):
    v = _mc(f)
    return None if v is None else (math.log(max(v, 100)) - math.log(10_000)) ** 2


def mc_bin(lo, hi):
    def fn(f):
        v = _mc(f)
        return None if v is None else float(lo <= v < hi)
    return fn


MC_BINS = [(f"market cap {lo // 1000}–{hi // 1000} k$" if hi < 1e12 else f"market cap > {lo // 1000} k$", mc_bin(lo, hi))
           for lo, hi in zip(MC_EDGES, list(MC_EDGES[1:]) + [1e12])]       # référence : < 5 k$
MC_SQUARE = [("market cap au carré", mc_square)]


# ---------------------------------------------------------------------------- régression rapide
class Fast:
    """Ridge de decider.fit_ridge, refaite à partir de sommes par jour : base brute par coin [v1, p1, v2, p2, …, 1]
    (v = valeur, 0 si manquante ; p = 1 si présente). Les colonnes centrées-réduites et les indicateurs de manque sont
    des combinaisons linéaires de cette base, donc X'X du modèle = T' (somme des X'X bruts) T."""

    def __init__(self, feats: list[dict], ys: list[dict], dates: list[str], features: list):
        self.features = features
        self.names = [n for n, _ in features]
        self.days = [d[:10] for d in dates]
        self.day_list = sorted(set(self.days))
        self.ys = ys
        self.n = len(feats)
        F = len(features)
        self.D = 2 * F + 1
        self.raw = []
        for f in feats:
            b = []
            for _n, fn in features:
                v = _safe(fn, f)
                b += [0.0, 0.0] if v is None else [v, 1.0]
            b.append(1.0)
            self.raw.append(b)
        yc = [[decider._clip(y[e]) for e in EXITS] for y in ys]
        self.by_day = defaultdict(list)
        for i, d in enumerate(self.days):
            self.by_day[d].append(i)
        self.G, self.XY = {}, {}
        for d, idx in self.by_day.items():
            G = [[0.0] * self.D for _ in range(self.D)]
            XY = [[0.0] * len(EXITS) for _ in range(self.D)]
            for i in idx:
                x = self.raw[i]
                nz = [k for k in range(self.D) if x[k]]
                for a in nz:
                    xa, Ga, XYa = x[a], G[a], XY[a]
                    for b in nz:
                        Ga[b] += xa * x[b]
                    for e in range(len(EXITS)):
                        XYa[e] += xa * yc[i][e]
            self.G[d], self.XY[d] = G, XY

    def index(self, names: list[str]) -> list[int]:
        return [self.names.index(n) for n in names]

    def fit(self, sel: list[int], weights: dict[str, float], l2: float = decider.L2):
        """weights : {jour : poids de chaque coin du jour}. -> (moyennes, écarts-types, poids par sortie)."""
        D = self.D
        G = [[0.0] * D for _ in range(D)]
        XY = [[0.0] * len(EXITS) for _ in range(D)]
        for d, w in weights.items():
            if not w or d not in self.G:
                continue
            Gd, XYd = self.G[d], self.XY[d]
            for a in range(D):
                ga, gda = G[a], Gd[a]
                for b in range(D):
                    if gda[b]:
                        ga[b] += w * gda[b]
                for e in range(len(EXITS)):
                    XY[a][e] += w * XYd[a][e]
        c = D - 1
        means, stds, cols = [], [], []
        for k in sel:
            v, p = 2 * k, 2 * k + 1
            sp = G[p][c]
            m = G[v][c] / sp if sp else 0.0
            var = G[v][v] / sp - m * m if sp else 0.0
            s = math.sqrt(var) if var > 1e-18 else 1.0
            means.append(m)
            stds.append(s)
            cols.append({v: 1 / s, p: -m / s})        # valeur centrée-réduite (0 si manquante)
            cols.append({c: 1.0, p: -1.0})            # indicateur de manque
        cols.append({c: 1.0})                         # biais
        d = len(cols)
        A = [[sum(ca[a] * cb[b] * G[a][b] for a in ca for b in cb) for cb in cols] for ca in cols]
        for i in range(d - 1):
            A[i][i] += l2
        W = []
        for e in range(len(EXITS)):
            rhs = [sum(ca[a] * XY[a][e] for a in ca) for ca in cols]
            W.append(_solve([row[:] for row in A], rhs))
        return means, stds, W

    def predict(self, i: int, sel: list[int], model) -> list[float]:
        means, stds, W = model
        x = self.raw[i]
        z = []
        for k, m, s in zip(sel, means, stds):
            if x[2 * k + 1]:
                z += [(x[2 * k] - m) / s, 0.0]
            else:
                z += [0.0, 1.0]
        z.append(1.0)
        return [sum(a * b for a, b in zip(w, z)) for w in W]

    def judge(self, sel: list[int], test_days: list[str] | None = None, weight_fn=None) -> list[tuple]:
        """Jour par jour, entraîné sur les jours d'avant : [(jour, espérance, sortie, net, i)].
        weight_fn(jours d'entraînement, jour testé) -> {jour : poids par coin} (par défaut 1)."""
        out = []
        for day in (test_days if test_days is not None else self.day_list):
            train = [d for d in self.day_list if d < day]
            if sum(len(self.by_day[d]) for d in train) < MIN_TRAIN or not self.by_day.get(day):
                continue
            weights = weight_fn(train, day) if weight_fn else {d: 1.0 for d in train}
            model = self.fit(sel, weights)
            for i in self.by_day[day]:
                p = self.predict(i, sel, model)
                e = max(range(len(EXITS)), key=lambda k: p[k])
                out.append((day, p[e], EXITS[e], self.ys[i][EXITS[e]], i))
        return out

    def judged_days(self) -> list[str]:
        out, n = [], 0
        for d in self.day_list:
            if n >= MIN_TRAIN:
                out.append(d)
            n += len(self.by_day[d])
        return out


# ---------------------------------------------------------------------------- mesures
def top_by_day(j: list[tuple], q: float = TOP) -> dict[str, list[float]]:
    by = defaultdict(list)
    for d, ev, _n, y, *_r in j:
        by[d].append((ev, y))
    out = {}
    for d, lst in by.items():
        lst.sort(key=lambda x: -x[0])
        out[d] = [y for _e, y in lst[:max(1, int(round(len(lst) * q)))]]
    return out


def gain(base: list, cand: list, days: list[str], q: float = TOP) -> dict:
    """Gain du candidat (net moyen des trades du top q) sur `days`, au total et sur chaque moitié de ces jours."""
    tb, tc = top_by_day(base, q), top_by_day(cand, q)
    days = [d for d in days if d in tb and d in tc]

    def g(ds):
        b = [y for d in ds for y in tb[d]]
        c = [y for d in ds for y in tc[d]]
        return (statistics.mean(c) - statistics.mean(b)) if b and c else None
    half = len(days) // 2
    return {"total": g(days), "moitie_1": g(days[:half]), "moitie_2": g(days[half:]), "jours": len(days),
            "jours_gagnes": sum(statistics.mean(tc[d]) > statistics.mean(tb[d]) for d in days)}


def summary(j: list[tuple]) -> dict:
    import variables as V
    return V.summary([t[:4] for t in j])


def verdict(base_j: list, cand_j: list) -> dict:
    """Comparaison de tools/variables.py (top 10 % et 20 %, jours gagnés, IC 90 %) + chaque moitié de la période."""
    import variables as V
    b, c = summary(base_j), summary(cand_j)
    out = V.compare(b, c)
    days = sorted({t[0] for t in cand_j} & {t[0] for t in base_j})
    for q, lab in ((0.10, "top 10 %"), (0.20, "top 20 %")):
        g = gain(base_j, cand_j, days, q)
        out[f"moities_{lab}"] = [None if g[k] is None else round(g[k], 2) for k in ("moitie_1", "moitie_2")]
    out["net"] = {"base": {k: b.get(k, {}).get("net_moyen") for k in ("top 10 %", "top 20 %")},
                  "candidat": {k: c.get(k, {}).get("net_moyen") for k in ("top 10 %", "top 20 %")},
                  "trades_top20": c.get("top 20 %", {}).get("trades"), "coins_juges": c.get("coins_juges")}
    if str(out.get("verdict", "")).startswith("prouvé") and any(
            (x or 0) <= 0 for x in out["moities_top 20 %"] + out["moities_top 10 %"]):
        out["verdict"] = "pas prouvé (une moitié de la période perd)"
    out["par_jour_top20"] = {d: [round(statistics.mean(top_by_day(base_j)[d]), 2),
                                 round(statistics.mean(top_by_day(cand_j)[d]), 2)] for d in days}
    return out


# ---------------------------------------------------------------------------- étape 1 : sélection pas à pas
def forward(fast: Fast, start: list[str], candidates: list[str], days: list[str], weight_fn=None) -> tuple[list, list]:
    """Ajoute, une à une, la variable qui améliore le plus le top 20 % sur `days` (jugés jour par jour), à condition
    d'améliorer aussi chaque moitié de ces jours. -> (variables retenues, étapes)."""
    cur = list(start)
    steps = []
    base = fast.judge(fast.index(cur), days, weight_fn)
    while True:
        best = None
        tried = []
        for c in candidates:
            if c in cur:
                continue
            j = fast.judge(fast.index(cur + [c]), days, weight_fn)
            g = gain(base, j, days)
            tried.append((c, g))
            if g["total"] is not None and g["total"] > 0 and (g["moitie_1"] or 0) > 0 and (g["moitie_2"] or 0) > 0:
                if best is None or g["total"] > best[1]["total"]:
                    best = (c, g, j)
        steps.append({"variables": list(cur), "essais": {c: {k: (round(v, 2) if isinstance(v, float) else v)
                                                              for k, v in g.items()} for c, g in tried}})
        if best is None:
            break
        cur.append(best[0])
        base = best[2]
        steps[-1]["ajoutee"] = best[0]
    return cur, steps


def etape1(fast: Fast) -> dict:
    mc = ["market cap"]
    cands = [n for n, _ in decider.FEATURES if n != "market cap"]
    days = fast.judged_days()
    # liste finale : sélection sur toutes les données (ce qui serait proposé)
    final, steps = forward(fast, mc, cands, days)
    # jugement honnête : sélection refaite chaque jour avec les seuls jours d'avant
    nested, chosen = [], {}
    for k, day in enumerate(days):
        inner = days[:k]
        if len(inner) < MIN_INNER_DAYS:
            sel = mc
        else:
            sel, _ = forward(fast, mc, cands, inner)
        chosen[day] = sel
        nested += fast.judge(fast.index(sel), [day])
    cur_j = fast.judge(fast.index([n for n, _ in decider.FEATURES]), days)
    mc_j = fast.judge(fast.index(mc), days)
    fin_j = fast.judge(fast.index(final), days)
    return {"liste_finale": final, "etapes": steps, "choix_par_jour": chosen,
            "emboitee_vs_actuel": verdict(cur_j, nested), "market_cap_vs_actuel": verdict(cur_j, mc_j),
            "emboitee_vs_market_cap": verdict(mc_j, nested),
            "liste_finale_vs_actuel_apres_coup": verdict(cur_j, fin_j)}


# ---------------------------------------------------------------------------- étape 2 : zone de market cap
def etape2(fast: Fast, base_sets: dict[str, list[str]]) -> dict:
    days = fast.judged_days()
    out = {}
    for lab, s in base_sets.items():
        base_j = fast.judge(fast.index(s), days)
        res = {}
        for name, extra in (("+ market cap au carré", [n for n, _ in MC_SQUARE]),
                            ("+ tranches de market cap", [n for n, _ in MC_BINS])):
            res[name] = verdict(base_j, fast.judge(fast.index(s + extra), days))
        out[lab] = res
    # pour information : net moyen par tranche et par jour (tous les coins, sortie standard)
    by = defaultdict(lambda: defaultdict(list))
    for i in range(fast.n):
        v = fast.raw[i][2 * fast.names.index("market cap")]
        if not fast.raw[i][2 * fast.names.index("market cap") + 1]:
            continue
        usd = math.exp(v)
        lab = "< 5 k$" if usd < 5000 else next(n for (n, fn), lo, hi in zip(
            MC_BINS, MC_EDGES, list(MC_EDGES[1:]) + [1e12]) if lo <= usd < hi)
        by[lab][fast.days[i]].append(fast.ys[i]["standard"])
    out["tranches_par_jour"] = {lab: {d: [len(v), round(statistics.mean(v), 1)] for d, v in sorted(dd.items())}
                                for lab, dd in by.items()}
    out["tranches"] = {lab: [sum(len(v) for v in dd.values()),
                             round(statistics.mean([y for v in dd.values() for y in v]), 1)] for lab, dd in by.items()}
    return out


# ---------------------------------------------------------------------------- étape 3 : poids des jours
def equal_days(fast: Fast):
    def fn(train, _day):
        n = sum(len(fast.by_day[d]) for d in train)
        return {d: n / len(train) / len(fast.by_day[d]) for d in train}
    return fn


def recent(fast: Fast, half_life: float):
    from datetime import date

    def fn(train, day):
        t = date.fromisoformat(day)
        raw = {d: 0.5 ** ((t - date.fromisoformat(d)).days / half_life) / len(fast.by_day[d]) for d in train}
        n = sum(len(fast.by_day[d]) for d in train)
        tot = sum(raw[d] * len(fast.by_day[d]) for d in train)
        return {d: raw[d] * n / tot for d in train}
    return fn


def etape3(fast: Fast, sets: dict[str, list[str]]) -> dict:
    days = fast.judged_days()
    out = {}
    for lab, s in sets.items():
        sel = fast.index(s)
        base_j = fast.judge(sel, days)
        res = {"même poids par jour": verdict(base_j, fast.judge(sel, days, equal_days(fast)))}
        fixed = {h: fast.judge(sel, days, recent(fast, h)) for h in HALF_LIVES}
        for h, j in fixed.items():
            res[f"demi-vie {h:g} j (fixée d'avance, pour information)"] = verdict(base_j, j)
        # demi-vie choisie chaque jour sur les jours d'avant (meilleur top 20 % jugé jour par jour)
        nested, chosen = [], {}
        for k, day in enumerate(days):
            inner = days[:k]
            best = None
            if len(inner) >= MIN_INNER_DAYS:
                for h, j in fixed.items():
                    g = gain(base_j, [t for t in j if t[0] in inner], inner)
                    if g["total"] is not None and (best is None or g["total"] > best[1]):
                        best = (h, g["total"])
            chosen[day] = best[0] if best and best[1] > 0 else None
            nested += [t for t in (fixed[chosen[day]] if chosen[day] else base_j) if t[0] == day]
        res["demi-vie choisie sur les jours d'avant"] = verdict(base_j, nested)
        res["demi-vie choisie sur les jours d'avant"]["choix"] = chosen
        out[lab] = res
    return out


# ---------------------------------------------------------------------------- données et affichage
def load(profile: str = "claude") -> Fast:
    import historique as H
    import variables as V
    cfg, _p = H.load_profile(profile)
    used, _src = V.union_rows(V.load_rows(), V.load_live_rows())
    feats, ys, dates, _m = V.dataset(used, cfg, 20)
    return Fast(feats, ys, dates, decider.FEATURES + MC_SQUARE + MC_BINS)


def line(lab: str, v: dict) -> str:
    n = v.get("net", {})
    return (f"   {lab:44s} top 10 % {n.get('base', {}).get('top 10 %')} → {n.get('candidat', {}).get('top 10 %')}, "
            f"top 20 % {n.get('base', {}).get('top 20 %')} → {n.get('candidat', {}).get('top 20 %')} "
            f"({v.get('gain_top20_pts', 0):+.2f} pts, jours {v.get('jours_gagnes')}, IC 90 % {v.get('ic90_gain_par_jour')}, "
            f"moitiés top 20 % {v.get('moities_top 20 %')}) — {v.get('verdict')}")


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--etape", type=int, choices=(1, 2, 3), required=True)
    ap.add_argument("--variables", default="", help="étapes 2 et 3 : liste de variables (séparées par ;) à essayer "
                                                    "en plus de la market cap seule et du décideur actuel")
    a = ap.parse_args(argv)
    t0 = time.time()
    fast = load()
    try:
        res = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        res = {}
    days = fast.judged_days()
    print(f"{fast.n} coins de courbe (dont morts), {len(fast.day_list)} jours, {len(days)} jours jugés "
          f"({sum(len(fast.by_day[d]) for d in days)} coins).")
    sets = {"market cap seule": ["market cap"], "décideur actuel": [n for n, _ in decider.FEATURES]}
    if a.variables:
        sets["liste choisie"] = [s.strip() for s in a.variables.split(";") if s.strip()]
    if a.etape == 1:
        r = etape1(fast)
        res["etape1"] = r
        print(f"\nListe finale (sélection sur toutes les données) : {r['liste_finale']}")
        for s in r["etapes"]:
            if "ajoutee" in s:
                g = s["essais"][s["ajoutee"]]
                print(f"   + {s['ajoutee']} : {g['total']:+.2f} pts (moitiés {g['moitie_1']:+.2f} / {g['moitie_2']:+.2f}, "
                      f"jours {g['jours_gagnes']}/{g['jours']})")
        print("\nChoix de la sélection emboîtée, jour par jour :")
        for d, s in r["choix_par_jour"].items():
            print(f"   {d} : {', '.join(s)}")
        print()
        print(line("market cap seule vs décideur actuel", r["market_cap_vs_actuel"]))
        print(line("sélection emboîtée vs décideur actuel", r["emboitee_vs_actuel"]))
        print(line("sélection emboîtée vs market cap seule", r["emboitee_vs_market_cap"]))
        print(line("liste finale vs actuel (après coup)", r["liste_finale_vs_actuel_apres_coup"]))
    elif a.etape == 2:
        r = etape2(fast, sets)
        res["etape2"] = r
        for lab, v in r.items():
            if lab.startswith("tranches"):
                continue
            print(f"\nBase : {lab}")
            for k, x in v.items():
                print(line(k, x))
        print("\nNet moyen par tranche (sortie standard, tous les coins jugeables) : "
              + ", ".join(f"{k} {n} coins {m:+.1f} %" for k, (n, m) in sorted(r["tranches"].items())))
        print("Tranche 8–12 k$ par jour : " + ", ".join(f"{d} {n} coins {m:+.1f} %" for d, (n, m)
                                                    in r["tranches_par_jour"].get("market cap 8–12 k$", {}).items()))
    else:
        r = etape3(fast, sets)
        res["etape3"] = r
        for lab, v in r.items():
            print(f"\nModèle : {lab}")
            for k, x in v.items():
                print(line(k, x))
            print("   demi-vie choisie : " + ", ".join(f"{d} {h}" for d, h in
                                                     v["demi-vie choisie sur les jours d'avant"]["choix"].items()))
    res["date"] = time.strftime("%Y-%m-%d %H:%M")
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nDétail : {OUT} ({time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
