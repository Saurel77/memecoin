"""Piste « juger la chart », étape 2 (2026.12.13-2) : variables de forme de la chart d'avant la décision.

Variables tirées de la chart (bot/chart.py) jusqu'à l'âge de décision (20 s), jamais après :
multiple depuis le lancement et depuis le plus bas, écart au plus haut, temps depuis le plus haut, vitesse sur 5 / 15 /
30 s et accélération, replis (nombre, profondeur), part du plus gros acheteur dans les 5 dernières secondes, volume et
part des achats des 10 dernières secondes comparés à avant.

Deux mesures, sur des jours jamais vus (entraîné sur les jours d'avant, jugé sur le jour suivant) :
1. AUC du score appris (régression logistique, gagnant contre perdant, SANS les coins morts) : market cap seule,
   market cap + variation 30 s, score appris actuel, avec / sans les variables de forme, forme seule.
2. Résultat net du décideur IA avec / sans les variables de forme (même banc que tools/variables.py : top 10 % et
   20 % des coins de chaque jour, jours gagnés, IC 90 %, et chaque moitié de la période).
Rien n'est adopté : résultat écrit dans data/forme_essai.json.

Usage : .venv\\Scripts\\python.exe tools\\forme.py
"""
from __future__ import annotations

import json
import math
import random
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import chart, decider, learn  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "forme_essai.json"
AGE = 20
MIN_TRAIN = 100
PULLBACK = 0.10           # repli compté s'il descend d'au moins 10 % sous le plus haut atteint


# ---------------------------------------------------------------------------- variables de forme
def shape(c: dict | None, age: int = AGE) -> dict | None:
    """Variables de forme à `age` s, calculées sur la chart jusqu'à cet âge seulement. None si la chart ne le couvre pas."""
    if not c or (c.get("age_fin") or 0) < age:
        return None
    ser = chart.series(c)[:age]
    if len(ser) < age or min(ser) <= 0:
        return None
    o = c.get("ouverture") or chart.start_mcap()
    cur, hi, lo = ser[-1], max(ser), min(ser)
    i_hi = max(i for i, v in enumerate(ser) if v == hi)
    while i_hi > 0 and ser[i_hi - 1] == hi:           # moment où ce plus haut a été atteint (pas sa dernière seconde)
        i_hi -= 1

    def back(k):
        return ser[-1 - k] if k < len(ser) else o
    v5, v15, v30 = (math.log(cur / back(k)) for k in (5, 15, 30))
    # replis : une baisse d'au moins 10 % sous le plus haut atteint, comptée une fois jusqu'au plus haut suivant
    n_pb, depth, run_hi, in_pb = 0, 0.0, o, False
    for v in ser:
        if v > run_hi:
            run_hi, in_pb = v, False
        dd = 1 - v / run_hi
        depth = max(depth, dd)
        if dd >= PULLBACK and not in_pb:
            n_pb, in_pb = n_pb + 1, True
    rows = [r for r in c.get("s") or [] if r[0] < age]
    last5 = [r for r in rows if r[0] >= age - 5]
    last10 = [r for r in rows if r[0] >= age - 10]
    before = [r for r in rows if r[0] < age - 10]
    buy5 = sum(r[4] for r in last5)
    b10, s10 = sum(r[4] for r in last10), sum(r[5] for r in last10)
    bb, sb = sum(r[4] for r in before), sum(r[5] for r in before)
    rate10, rate_before = (b10 + s10) / 10, (bb + sb) / max(age - 10, 1)
    return {
        "forme_mult_lancement": math.log(cur / o),
        "forme_mult_plus_bas": math.log(cur / lo),
        "forme_ecart_plus_haut": math.log(cur / hi),
        "forme_depuis_plus_haut": age - 1 - i_hi,
        "forme_vitesse_5": v5, "forme_vitesse_15": v15, "forme_vitesse_30": v30,
        "forme_acceleration": v5 - v15 / 3,
        "forme_replis": n_pb, "forme_repli_max": depth,
        "forme_part_plus_gros": (max(r[9] for r in last5) / buy5) if buy5 > 0 else None,
        "forme_volume_10": b10 + s10,
        "forme_volume_10_relatif": math.log((rate10 + 0.01) / (rate_before + 0.01)),
        "forme_achats_10": b10 / (b10 + s10) if b10 + s10 > 0 else None,
        "forme_achats_10_relatif": (b10 / (b10 + s10) - bb / (bb + sb)) if b10 + s10 > 0 and bb + sb > 0 else None,
    }


def _clip(lo, hi):
    return lambda v: None if v is None else max(lo, min(hi, v))


def _f(key, fn=lambda v: v):
    return lambda f: None if f.get(key) is None else fn(f[key])


FORME_FEATURES = [
    ("forme : multiple depuis le lancement", _f("forme_mult_lancement", _clip(-1, 4))),
    ("forme : multiple depuis le plus bas", _f("forme_mult_plus_bas", _clip(0, 4))),
    ("forme : écart au plus haut", _f("forme_ecart_plus_haut", _clip(-2, 0))),
    ("forme : secondes depuis le plus haut", _f("forme_depuis_plus_haut", math.log1p)),
    ("forme : vitesse 5 s", _f("forme_vitesse_5", _clip(-2, 2))),
    ("forme : vitesse 15 s", _f("forme_vitesse_15", _clip(-2, 3))),
    ("forme : vitesse 30 s", _f("forme_vitesse_30", _clip(-2, 4))),
    ("forme : accélération", _f("forme_acceleration", _clip(-2, 2))),
    ("forme : replis", _f("forme_replis", math.log1p)),
    ("forme : repli le plus profond", _f("forme_repli_max")),
    ("forme : part du plus gros acheteur (5 s)", _f("forme_part_plus_gros")),
    ("forme : volume 10 s", _f("forme_volume_10", math.log1p)),
    ("forme : volume 10 s / avant", _f("forme_volume_10_relatif", _clip(-5, 5))),
    ("forme : part des achats 10 s", _f("forme_achats_10")),
    ("forme : part des achats 10 s − avant", _f("forme_achats_10_relatif")),
]


# ---------------------------------------------------------------------------- données
def load(catchup: dict[str, dict]) -> list[dict]:
    """Coins de courbe du décideur (historique prime sur le direct) avec photo à 20 s et chart couvrant 20 s."""
    import charts as C
    import variables as V
    used, src = V.union_rows(V.load_rows(), V.load_live_rows())
    out = []
    for r in decider.training_rows(used):
        c = C.chart_for(r, catchup)
        s = shape(c)
        if s is None:
            continue
        r = dict(r)
        r["_forme"] = s
        r["_source"] = src.get(r["mint"], "direct")
        out.append(r)
    return out


# ---------------------------------------------------------------------------- 1. AUC du score appris
def fit_logit(xs_f: list[dict], ys: list[int], features: list, l2: float = 1.0, iters: int = 15):
    """Régression logistique (comme bot/learn.py) sur une liste de variables quelconque -> fonction de score."""
    stats = []
    for _n, fn in features:
        vals = [v for v in (fn(f) for f in xs_f) if v is not None]
        m = statistics.mean(vals) if vals else 0.0
        s = statistics.pstdev(vals) if len(vals) > 1 else 1.0
        stats.append((m, s or 1.0))

    def vec(f):
        out = []
        for (_n, fn), (m, s) in zip(features, stats):
            v = fn(f)
            out += [0.0, 1.0] if v is None else [(v - m) / s, 0.0]
        return out + [1.0]
    xs = [vec(f) for f in xs_f]
    d = len(xs[0])
    w = [0.0] * d
    base = sum(ys) / len(ys)
    w[-1] = math.log(max(base, 1e-3) / max(1 - base, 1e-3))
    for _ in range(iters):
        grad = [0.0] * d
        hess = [[0.0] * d for _ in range(d)]
        for x, y in zip(xs, ys):
            z = sum(a * b for a, b in zip(w, x))
            p = 1 / (1 + math.exp(-max(min(z, 30), -30)))
            g, h = p - y, max(p * (1 - p), 1e-6)
            for i in range(d):
                if x[i]:
                    grad[i] += g * x[i]
                    hi, hx = hess[i], h * x[i]
                    for j in range(i, d):
                        if x[j]:
                            hi[j] += hx * x[j]
        for i in range(d):
            for j in range(i):
                hess[i][j] = hess[j][i]
            if i < d - 1:
                grad[i] += l2 * w[i]
                hess[i][i] += l2
        step = learn._solve(hess, grad)
        w = [a - b for a, b in zip(w, step)]
        if max(abs(s) for s in step) < 1e-5:
            break
    return lambda f: sum(a * b for a, b in zip(w, vec(f)))


def auc_walk_forward(rows: list[dict], models: dict[str, list], pairs: list | None = None) -> dict:
    """AUC sur les jours jamais vus, gagnant contre perdant, sans les coins morts."""
    data = [(r, learn.label(r)) for r in rows if r.get("verdict") in ("gagnant", "perdant")]
    feats = [{**(r.get("snapshots") or {}).get(str(AGE), {}), **r["_forme"]} for r, _y in data]
    ys = [y for _r, y in data]
    days = [str(r.get("date"))[:10] for r, _y in data]
    preds = {name: [] for name in models}
    test_idx = []
    for day in sorted(set(days)):
        tr = [i for i, d in enumerate(days) if d < day]
        te = [i for i, d in enumerate(days) if d == day]
        if len(tr) < MIN_TRAIN or sum(ys[i] for i in tr) < 10 or not te:
            continue
        for name, feat in models.items():
            score = fit_logit([feats[i] for i in tr], [ys[i] for i in tr], feat)
            preds[name] += [score(feats[i]) for i in te]
        test_idx += te
    yt = [ys[i] for i in test_idx]
    dt = [days[i] for i in test_idx]
    out = {"coins": len(data), "coins_juges": len(yt), "gagnants_juges": sum(yt), "jours_juges": len(set(dt)),
           "auc": {name: round(learn.auc(p, yt) or 0, 3) for name, p in preds.items() if p}}
    # intervalle de confiance de l'écart d'AUC (tirage des coins jugés)
    rng = random.Random(7)
    pairs = pairs or [("score actuel + forme", "score actuel"), ("market cap + forme", "market cap seule"),
                      ("forme seule", "market cap seule")]
    out["ecarts"] = {}
    n = len(yt)
    for a, b in pairs:
        if a not in preds or b not in preds or not preds[a]:
            continue
        diffs = []
        for _ in range(500):
            idx = [rng.randrange(n) for _ in range(n)]
            ya = [yt[i] for i in idx]
            da, db = learn.auc([preds[a][i] for i in idx], ya), learn.auc([preds[b][i] for i in idx], ya)
            if da is not None and db is not None:
                diffs.append(da - db)
        diffs.sort()
        out["ecarts"][f"{a} − {b}"] = {"ecart": round(learn.auc(preds[a], yt) - learn.auc(preds[b], yt), 3),
                                        "ic90": (round(diffs[int(0.05 * len(diffs))], 3),
                                                 round(diffs[int(0.95 * len(diffs)) - 1], 3))}
    # par moitié de la période jugée
    half = sorted(set(dt))
    cut = half[len(half) // 2] if half else None
    out["moities"] = {}
    for lab, keep in (("1re moitié", lambda d: d < cut), ("2e moitié", lambda d: d >= cut)):
        ii = [k for k, d in enumerate(dt) if keep(d)]
        y2 = [yt[k] for k in ii]
        out["moities"][lab] = {"coins": len(ii), **{name: round(learn.auc([p[k] for k in ii], y2) or 0, 3)
                                                     for name, p in preds.items() if p}}
    return out


# ---------------------------------------------------------------------------- 2. résultat net du décideur
def net_test(rows: list[dict], cfg) -> dict:
    import variables as V

    def extra(r, age):
        return r.get("_forme")
    feats, ys, dates, _m = V.dataset(rows, cfg, AGE, extra)
    base_j = V.judge(feats, ys, dates, decider.FEATURES)
    cand_j = V.judge(feats, ys, dates, decider.FEATURES + FORME_FEATURES)
    base, cand = V.summary(base_j), V.summary(cand_j)
    out = {"coins": len(feats), "jours": len({d[:10] for d in dates}), "sans": base, "avec": cand,
           "comparaison": V.compare(base, cand)}
    days = sorted(set(base.get("top 20 %", {}).get("par_jour", {})))
    if days:
        cut = days[len(days) // 2]
        out["moities_top20"] = {}
        for lab, keep in (("1re moitié", lambda d: d < cut), ("2e moitié", lambda d: d >= cut)):
            per = defaultdict(list)
            for name, j in (("sans", base_j), ("avec", cand_j)):
                by = defaultdict(list)
                for d, ev, _n, y in j:
                    if keep(d):
                        by[d].append((ev, y))
                for d, lst in by.items():
                    lst.sort(key=lambda x: -x[0])
                    per[name] += [y for _e, y in lst[:max(1, round(len(lst) * 0.2))]]
            out["moities_top20"][lab] = {k: (round(statistics.mean(v), 2) if v else None) for k, v in per.items()}
            out["moities_top20"][lab]["trades"] = len(per["sans"])
    return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    import charts as C
    import historique as H
    cfg, prof = H.load_profile("claude")
    rows = load(C.load_catchup())
    by_src = defaultdict(int)
    for r in rows:
        by_src[r["_source"]] += 1
    print(f"{len(rows)} coins de courbe avec photo à 20 s et chart (historique {by_src['historique']}, "
          f"direct {by_src['direct']}), {len({str(r.get('date'))[:10] for r in rows})} jours. Profil « {prof} ».")
    mc = [f for f in decider.FEATURES if f[0] == "market cap"]
    mc30 = [f for f in decider.FEATURES if f[0] in ("market cap", "variation 30 s")]
    models = {"market cap seule": mc, "market cap + variation 30 s": mc30, "score actuel": learn.FEATURES,
              "score actuel + forme": learn.FEATURES + FORME_FEATURES, "market cap + forme": mc + FORME_FEATURES,
              "forme seule": FORME_FEATURES}
    res = {"date": time.strftime("%Y-%m-%d %H:%M"), "auc": auc_walk_forward(rows, models)}
    a = res["auc"]
    print(f"\n1. AUC sur jours jamais vus, sans coins morts : {a['coins_juges']} coins jugés "
          f"({a['gagnants_juges']} gagnants), {a['jours_juges']} jours")
    for name, v in a["auc"].items():
        print(f"   {name:30s} {v:.3f}")
    for k, v in a["ecarts"].items():
        print(f"   écart {k} : {v['ecart']:+.3f} (IC 90 % {v['ic90'][0]:+.3f} à {v['ic90'][1]:+.3f})")
    for k, v in a["moities"].items():
        print(f"   {k} ({v['coins']} coins) : " + ", ".join(f"{n} {x:.3f}" for n, x in v.items() if n != "coins"))
    # une variable à la fois : 15 variables pour ~130 gagnants peuvent sur-apprendre ensemble
    one = {"market cap seule": mc, **{f"+ {f[0][8:]}": mc + [f] for f in FORME_FEATURES}}
    u = auc_walk_forward(rows, one)
    base = u["auc"].get("market cap seule", 0)
    res["une_par_une"] = {"market cap seule": base,
                          **{k: {"auc": v, "ecart": round(v - base, 3), **{lab: round(m[k] - m["market cap seule"], 3)
                                                                           for lab, m in u["moities"].items()}}
                             for k, v in u["auc"].items() if k != "market cap seule"}}
    print(f"\n   Une variable à la fois, ajoutée à la market cap (AUC {base:.3f}) — écart total / 1re moitié / 2e moitié :")
    for k, v in sorted(res["une_par_une"].items(), key=lambda kv: -kv[1]["ecart"] if isinstance(kv[1], dict) else 9):
        if isinstance(v, dict):
            print(f"   {k:42s} {v['ecart']:+.3f}  {v.get('1re moitié', 0):+.3f}  {v.get('2e moitié', 0):+.3f}")
    res["net"] = net_test(rows, cfg)
    n = res["net"]
    print(f"\n2. Résultat net du décideur IA, avec / sans la forme : {n['coins']} coins, {n['jours']} jours")
    for lab in ("sans", "avec"):
        s = n[lab]
        if s.get("coins_juges"):
            print(f"   {lab} : top 10 % {s['top 10 %']['net_moyen']:+.2f} %, top 20 % {s['top 20 %']['net_moyen']:+.2f} % "
                  f"({s['coins_juges']} coins jugés, {s['jours']} jours)")
    print(f"   {n['comparaison']}")
    print(f"   moitiés (top 20 %) : {n.get('moities_top20')}")
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nDétail : {OUT}")


if __name__ == "__main__":
    main()
