"""Piste « juger la chart », étape 3 (2026.12.13-4) : « charts semblables ».

Idée : pour juger un coin à la décision (20 s), regarder ce qu'ont donné les coins dont la chart des 20 premières
secondes lui ressemblait le plus. Pas de variable choisie à la main : la chart entière est comparée.

- Chart normalisée : prix de chaque seconde de 0 à 19 s divisé par le prix à 20 s (en log), plus le volume acheté
  et vendu par tranche de 5 s (variante « prix + volume »). Chaque dimension est centrée-réduite sur les coins
  d'avant.
- Pour chaque coin d'un jour, les K = 50 charts les plus proches parmi les coins des jours d'AVANT seulement (jamais
  le jour même ni après) ; prévision = résultat net médian de ces voisins, pour chaque sortie de l'IA.
- Comparé au score appris, sur des jours jamais vus :
  1. AUC (gagnant contre perdant, SANS les coins morts) : market cap seule, score actuel, semblables seuls, et
     semblables ajoutés à chacun ;
  2. résultat net : décideur IA actuel, décideur « semblables » (meilleure sortie selon les voisins), décideur IA
     avec la prévision des semblables en plus ; top 10 % / 20 % par jour, jours gagnés, IC 90 %, chaque moitié.
Rien n'est adopté : résultat écrit dans data/semblables_essai.json.

Usage : .venv\\Scripts\\python.exe tools\\semblables.py
"""
from __future__ import annotations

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

from bot import chart, decider  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "semblables_essai.json"
AGE = 20
K = 50
KS = (20, 50, 100)            # pour information : la conclusion dépend-elle du nombre de voisins ?
MIN_TRAIN = 100
BUCKET_S = 5
I_BUY, I_SELL = chart.COLUMNS.index("achat_sol"), chart.COLUMNS.index("vente_sol")


# ---------------------------------------------------------------------------- chart normalisée
def vectors(c: dict | None, age: int = AGE) -> dict | None:
    """{"prix": [log(prix à t / prix à `age`) pour t = 0..age-1], "volume": [log1p(SOL achetés), log1p(SOL vendus)]
    par tranche de 5 s} — uniquement ce qui est connu à `age`. None si la chart ne couvre pas `age`."""
    if not c or (c.get("age_fin") or 0) < age:
        return None
    s = chart.series(c)
    if len(s) < age:
        return None
    end = s[age] if len(s) > age else s[-1]
    if not end or min(s[:age]) <= 0:
        return None
    prix = [math.log(s[t] / end) for t in range(age)]
    buy = [0.0] * (age // BUCKET_S)
    sell = [0.0] * (age // BUCKET_S)
    for row in c.get("s") or []:
        a = int(row[0])
        if 0 <= a < age:
            buy[a // BUCKET_S] += row[I_BUY] or 0.0
            sell[a // BUCKET_S] += row[I_SELL] or 0.0
    return {"prix": prix, "volume": [math.log1p(v) for v in buy + sell]}


def _scale(pool: list[list[float]]) -> tuple[list[float], list[float]]:
    d = len(pool[0])
    mean = [statistics.fmean(v[i] for v in pool) for i in range(d)]
    std = [statistics.pstdev([v[i] for v in pool]) or 1.0 for i in range(d)]
    return mean, std


def neighbours(target: list[float], pool: list[list[float]], mean: list[float], std: list[float]) -> list[int]:
    """Index des coins de `pool` du plus proche au plus lointain (distance euclidienne, dimensions centrées-réduites)."""
    t = [(x - m) / s for x, m, s in zip(target, mean, std)]
    dist = []
    for j, v in enumerate(pool):
        dist.append((sum(((x - m) / s - y) ** 2 for x, m, s, y in zip(v, mean, std, t)), j))
    dist.sort()
    return [j for _d, j in dist]


def predict_walk_forward(vecs: list[list[float]], ys: list[dict], dates: list[str], ks=KS) -> list[dict | None]:
    """Pour chaque coin : {k: {sortie: net médian des k voisins}} avec des voisins des jours d'AVANT seulement."""
    days = sorted({d[:10] for d in dates})
    out: list[dict | None] = [None] * len(vecs)
    for day in days:
        pool = [i for i, d in enumerate(dates) if d[:10] < day]
        test = [i for i, d in enumerate(dates) if d[:10] == day]
        if len(pool) < MIN_TRAIN or not test:
            continue
        pv = [vecs[i] for i in pool]
        mean, std = _scale(pv)
        for i in test:
            order = neighbours(vecs[i], pv, mean, std)
            out[i] = {k: {name: statistics.median(ys[pool[j]][name] for j in order[:k]) for name in decider.EXITS}
                      for k in ks}
    return out


# ---------------------------------------------------------------------------- données
def load() -> tuple[list[dict], dict]:
    """Coins du décideur (historique prime sur le direct) dont la chart couvre 20 s, avec leurs vecteurs."""
    import charts as C
    import variables as V
    catchup = C.load_catchup()
    used, src = V.union_rows(V.load_rows(), V.load_live_rows())
    out = []
    for r in decider.training_rows(used):
        v = vectors(C.chart_for(r, catchup))
        if v is None:
            continue
        r = dict(r)
        r["_sem_vec"] = v
        out.append(r)
    return out, src


def _pred_feature(name: str, key: str):
    return (name, lambda f: f.get(key))


def _judge_knn(preds: list, ys: list, dates: list, k: int) -> list[tuple]:
    """Décideur « semblables » : sortie dont la médiane des voisins est la meilleure ; [(jour, prévu, sortie, net)]."""
    out = []
    for i, p in enumerate(preds):
        if p is None:
            continue
        name = max(p[k], key=p[k].get)
        out.append((dates[i][:10], p[k][name], name, ys[i][name]))
    return out


def _halves_top20(js: dict[str, list]) -> dict:
    days = sorted({d for j in js.values() for d, *_r in j})
    if not days:
        return {}
    cut = days[len(days) // 2]
    out = {}
    for lab, keep in (("1re moitié", lambda d: d < cut), ("2e moitié", lambda d: d >= cut)):
        res = {}
        for name, j in js.items():
            by = defaultdict(list)
            for d, ev, _n, y in j:
                if keep(d):
                    by[d].append((ev, y))
            vals = []
            for lst in by.values():
                lst.sort(key=lambda x: -x[0])
                vals += [y for _e, y in lst[:max(1, round(len(lst) * 0.2))]]
            res[name] = {"net_moyen": round(statistics.mean(vals), 2) if vals else None, "trades": len(vals)}
        out[lab] = res
    return out


def run(profile: str = "claude") -> dict:
    import forme as F
    import historique as H
    import variables as V
    from bot import learn
    cfg, prof = H.load_profile(profile)
    rows, src = load()
    res = {"date": time.strftime("%Y-%m-%d %H:%M"), "profil": prof, "k": K}
    variants = {}
    for vname, keyf in (("prix", lambda v: v["prix"]), ("prix + volume", lambda v: v["prix"] + v["volume"])):
        feats, ys, dates, mints = V.dataset(rows, cfg, AGE, lambda r, a: {"_vec": keyf(r["_sem_vec"])})
        preds = predict_walk_forward([f["_vec"] for f in feats], ys, dates)
        variants[vname] = (feats, ys, dates, mints, preds)
    feats, ys, dates, mints, _p = variants["prix"]
    res["coins"] = len(mints)
    res["par_source"] = {s: sum(src.get(m, "direct") == s for m in mints) for s in ("direct", "historique")}
    res["jours"] = len({d[:10] for d in dates})

    # 1. AUC sans les coins morts : la prévision des semblables (calculée sans regarder le jour même) devient une
    # variable du score appris, entraîné sur les jours d'avant
    by_mint = {}
    for vname, (_f, _y, _d, ms, preds) in variants.items():
        for m, p in zip(ms, preds):
            by_mint.setdefault(m, {})[vname] = p
    auc_rows = []
    for r in rows:
        p = by_mint.get(r["mint"]) or {}
        r = dict(r)
        r["_forme"] = {f"sem_{v}_{k}": (p[v][k]["standard"] if p.get(v) else None) for v in variants for k in KS}
        auc_rows.append(r)
    mc = [f for f in decider.FEATURES if f[0] == "market cap"]
    sem = [_pred_feature("semblables (prix)", f"sem_prix_{K}")]
    semv = [_pred_feature("semblables (prix + volume)", f"sem_prix + volume_{K}")]
    models = {"market cap seule": mc, "score actuel": learn.FEATURES,
              "semblables seuls (prix)": sem, "semblables seuls (prix + volume)": semv,
              "market cap + semblables": mc + sem, "score actuel + semblables": learn.FEATURES + sem}
    for k in KS:
        if k != K:
            models[f"semblables seuls (prix, {k} voisins)"] = [_pred_feature("s", f"sem_prix_{k}")]
    pairs = [("semblables seuls (prix)", "market cap seule"), ("market cap + semblables", "market cap seule"),
             ("score actuel + semblables", "score actuel"), ("semblables seuls (prix + volume)", "market cap seule")]
    res["auc"] = F.auc_walk_forward(auc_rows, models, pairs)

    # 2. résultat net
    feats_x = [dict(f, sem_prix=(p[K]["standard"] if p else None), sem_best=(max(p[K].values()) if p else None))
               for f, p in zip(feats, variants["prix"][4])]
    base_j = V.judge(feats_x, ys, dates, decider.FEATURES)
    with_j = V.judge(feats_x, ys, dates, decider.FEATURES + [_pred_feature("semblables", "sem_prix"),
                                                             _pred_feature("semblables (meilleure)", "sem_best")])
    js = {"décideur actuel": base_j, "décideur + semblables": with_j}
    for vname, (_f, ys_v, dates_v, _m, preds) in variants.items():
        js[f"semblables seuls ({vname})"] = _judge_knn(preds, ys_v, dates_v, K)
    base = V.summary(base_j)
    res["net"] = {"decideur_actuel": base, "candidats": {}}
    for name, j in js.items():
        if name == "décideur actuel":
            continue
        s = V.summary(j)
        res["net"]["candidats"][name] = {"resume": s, "comparaison": V.compare(base, s)}
    res["net"]["moities_top20"] = _halves_top20(js)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return res


def show(res: dict):
    a = res["auc"]
    print(f"Charts semblables ({res['k']} voisins des jours d'avant) — profil « {res['profil']} », {res['coins']} coins "
          f"({res['par_source']}), {res['jours']} jours.")
    print(f"\n1. AUC sur jours jamais vus, sans coins morts : {a['coins_juges']} coins jugés "
          f"({a['gagnants_juges']} gagnants), {a['jours_juges']} jours")
    for name, v in a["auc"].items():
        print(f"   {name:42s} {v:.3f}")
    for k, v in a["ecarts"].items():
        print(f"   écart {k} : {v['ecart']:+.3f} (IC 90 % {v['ic90'][0]:+.3f} à {v['ic90'][1]:+.3f})")
    for k, v in a["moities"].items():
        print(f"   {k} ({v['coins']} coins) : " + ", ".join(f"{n} {x:.3f}" for n, x in v.items() if n != "coins"))
    n = res["net"]
    b = n["decideur_actuel"]
    print(f"\n2. Résultat net (top 10 % / top 20 % de chaque jour jamais vu)")
    if b.get("coins_juges"):
        print(f"   décideur actuel : {b['top 10 %']['net_moyen']:+.2f} % / {b['top 20 %']['net_moyen']:+.2f} % "
              f"({b['coins_juges']} coins jugés, {b['jours']} jours)")
    for name, c in n["candidats"].items():
        s, cmp_ = c["resume"], c["comparaison"]
        if s.get("coins_juges"):
            print(f"   {name} : {s['top 10 %']['net_moyen']:+.2f} % / {s['top 20 %']['net_moyen']:+.2f} % "
                  f"({s['coins_juges']} coins) → {cmp_}")
    print(f"   moitiés (top 20 %) : {n['moities_top20']}")
    print(f"\nDétail : {OUT}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    show(run())


if __name__ == "__main__":
    main()
