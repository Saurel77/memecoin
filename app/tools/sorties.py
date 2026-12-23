"""Étape 3b, point 6 : grille de sorties, choisie sur les jours d'avant, jugée sur le jour suivant jamais vu.

Pour chaque coin jugeable (achat à 20 s, mêmes coins que le décideur IA : direct + historique), on rejoue ~300
façons de sortir (stop, objectif, trailing, « ne décolle pas »), avec les coûts du profil (résultat NET).
Chaque jour testé, la façon de sortir retenue est celle qui a le meilleur net moyen sur les jours d'avant
seulement ; on la compare à la sortie actuelle sur ce jour-là.

Deux groupes :
- tous les coins (sortie actuelle = sortie « standard » du profil) ;
- les 20 % que le décideur IA classe le mieux chaque jour (sortie actuelle = celle que l'IA a choisie pour le coin).
Direct et historique sont montrés séparément.

Garde-fous : le stop de la grille n'est jamais plus large que celui du profil (on ne peut que resserrer) ; les
sorties de sécurité (créateur qui vend, gros holder, liquidité) restent en place et ne sont pas rejouées ici.
Rien n'est adopté sans accord : l'outil ne change aucun réglage.

Usage : .venv\\Scripts\\python.exe tools\\sorties.py        → data/sorties_essai.json
"""
from __future__ import annotations

import itertools
import json
import random
import statistics
import sys
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import decider, replay           # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "sorties_essai.json"
MIN_TEST = 300            # coins jugés minimum pour un verdict
MIN_CHOICE = 60           # coins des jours d'avant minimum pour choisir une sortie dans un groupe
TOP = 0.20

STOPS = (10.0, 15.0, 20.0, 25.0, 35.0)
TPS = ((1.2, "tout", None), (1.3, "tout", None), (1.5, "tout", None), (2.0, "tout", None),
       (1.5, "mise", 25.0), (1.5, "mise", 50.0), (2.0, "mise", 25.0), (2.0, "mise", 50.0),
       (3.0, "mise", 25.0), (3.0, "mise", 50.0))
NO_TAKEOFF = (None, (0.5, 1.1), (1.0, 1.1), (2.0, 1.1), (5.0, 1.1), (10.0, 1.1))


def label(g: dict) -> str:
    tp = f"objectif x{g['tp']:g} {'tout vendre' if g['tp_mode'] == 'tout' else 'reprendre la mise'}"
    if g["tp_mode"] != "tout":
        tp += f", trailing {g['trailing_pct']:g} %"
    nt = "sans « ne décolle pas »" if g["no_takeoff_min"] is None else \
        f"sortie si < x{g['no_takeoff_x']:g} à {g['no_takeoff_min']:g} min"
    return f"stop −{g['stop_pct']:g} % · {tp} · {nt}"


def grid(base: dict) -> list[dict]:
    out = []
    for stop, (tp, mode, trail), nt in itertools.product(STOPS, TPS, NO_TAKEOFF):
        if stop > base["stop_pct"]:          # garde-fou : jamais plus large que le profil
            continue
        g = dict(base, stop_pct=stop, tp=tp, tp_mode=mode,
                 trailing_pct=trail if trail is not None else base["trailing_pct"],
                 no_takeoff_min=nt[0] if nt else None, no_takeoff_x=nt[1] if nt else base["no_takeoff_x"])
        out.append(g)
    return out


def _sims(args):
    pts, pols, costs = args
    out = []
    for p in pols:
        s = replay.simulate(pts, p, costs)
        out.append(s["pnl_pct"] if s else None)
    return out


def _ci(diffs: list[float], seed: int = 7) -> tuple[float, float]:
    if not diffs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    boots = sorted(statistics.mean(rng.choice(diffs) for _ in diffs) for _ in range(2000))
    return round(boots[int(0.05 * len(boots))], 2), round(boots[int(0.95 * len(boots)) - 1], 2)


def judge(items: list[tuple], nets: list[list], base_net: dict, days: list[str], n_grid: int) -> dict:
    """items : [(i, jour)] du groupe ; nets[i][k] : net du coin i avec la sortie k ; base_net[i] : sortie actuelle.
    Pour chaque jour : sortie choisie sur les jours d'avant (meilleur net moyen), appliquée au jour."""
    by_day = defaultdict(list)
    for i, d in items:
        by_day[d].append(i)
    per_day, chosen, judged = {}, Counter(), []
    for day in days:
        te = by_day.get(day)
        prev = [i for d in days if d < day for i in by_day.get(d, [])]
        if not te or len(prev) < MIN_CHOICE:
            continue
        best, best_v = None, None
        for k in range(n_grid):
            v = [nets[i][k] for i in prev if nets[i][k] is not None]
            if len(v) < len(prev) * 0.9:
                continue
            m = sum(v) / len(v)
            if best_v is None or m > best_v:
                best, best_v = k, m
        if best is None:
            continue
        chosen[best] += 1
        rows = [(i, nets[i][best], base_net[i]) for i in te if nets[i][best] is not None and base_net.get(i) is not None]
        if not rows:
            continue
        per_day[day] = (statistics.mean(c for _i, c, _b in rows), statistics.mean(b for _i, _c, b in rows), len(rows))
        judged += [(day, i, c, b) for i, c, b in rows]
    return {"per_day": per_day, "chosen": chosen, "judged": judged}


def verdict(judged: list, per_day: dict) -> dict:
    if not judged:
        return {"coins_juges": 0, "verdict": "pas de jour jugé"}
    cand = statistics.mean(c for _d, _i, c, _b in judged)
    base = statistics.mean(b for _d, _i, _c, b in judged)
    diffs = [c - b for c, b, _n in per_day.values()]
    won = sum(x > 0 for x in diffs)
    ci = _ci(diffs)
    out = {"coins_juges": len(judged), "jours": len(per_day), "net_actuel": round(base, 2),
           "net_grille": round(cand, 2), "gain_pts": round(cand - base, 2), "jours_gagnes": f"{won}/{len(diffs)}",
           "ic90_gain_par_jour": ci}
    if len(judged) < MIN_TEST:
        out["verdict"] = f"pas assez de données ({len(judged)} coins jugés, il en faut {MIN_TEST})"
    elif cand > base and won > len(diffs) / 2 and ci[0] > 0:
        out["verdict"] = "prouvé : meilleur résultat net sur des jours jamais vus"
    else:
        out["verdict"] = "pas prouvé"
    return out


def run(profile: str = "claude") -> dict:
    import historique as H
    import variables as V
    cfg, _prof = H.load_profile(profile)
    pols, costs = decider.policies(cfg), replay.costs_from_cfg(cfg)
    rows, live = V.load_rows(), V.load_live_rows()
    used, src = V.union_rows(rows, live)
    feats, ys, dates, mints = V.dataset(used, cfg, 20)
    by_mint = {r["mint"]: r for r in used}
    g = grid(pols["standard"])
    pts = [decider.aligned_points(by_mint[m], 20) for m in mints]
    with ProcessPoolExecutor() as ex:
        nets = list(ex.map(_sims, [(p, g, costs) for p in pts], chunksize=20))
    days = sorted({V._day(d) for d in dates})

    # choix de l'IA (jours jamais vus) : top 20 % par jour et sortie qu'elle a choisie
    j = V.judge_full(feats, ys, dates, decider.FEATURES)
    per_day = defaultdict(list)
    for day, ev, name, _y, i in j:
        per_day[day].append((ev, name, i))
    picks = {}
    for day, lst in per_day.items():
        lst.sort(key=lambda x: -x[0])
        for _ev, name, i in lst[:max(1, int(round(len(lst) * TOP)))]:
            picks[i] = name

    res = {"profil": profile, "couts": costs, "sortie_actuelle_standard": pols["standard"], "grille": len(g),
           "coins": len(mints), "par_source": dict(Counter(src[m] for m in mints)), "groupes": {}}
    groups = {
        "tous les coins": ([(i, V._day(dates[i])) for i in range(len(mints))],
                           {i: ys[i]["standard"] for i in range(len(mints))}),
        "top 20 % de l'IA": ([(i, V._day(dates[i])) for i in picks], {i: ys[i][n] for i, n in picks.items()}),
    }
    for gname, (items, base_net) in groups.items():
        r = judge(items, nets, base_net, days, len(g))
        entry = {"tous": verdict(r["judged"], r["per_day"])}
        for s in ("direct", "historique"):
            js = [x for x in r["judged"] if src[mints[x[1]]] == s]
            pd = defaultdict(list)
            for d, _i, c, b in js:
                pd[d].append((c, b))
            pds = {d: (statistics.mean(c for c, _ in v), statistics.mean(b for _, b in v), len(v)) for d, v in pd.items()}
            entry[s] = verdict(js, pds)
        entry["sorties_choisies"] = {label(g[k]): n for k, n in r["chosen"].most_common()}
        entry["par_jour"] = {d: {"grille": round(c, 2), "actuelle": round(b, 2), "coins": n}
                             for d, (c, b, n) in sorted(r["per_day"].items())}
        # pour information (sur-appris : choisi ET mesuré sur les mêmes coins)
        allc = [i for i, _d in items]
        ranks = []
        for k in range(len(g)):
            v = [nets[i][k] for i in allc if nets[i][k] is not None]
            if len(v) >= len(allc) * 0.9 and v:
                ranks.append((statistics.mean(v), k))
        ranks.sort(reverse=True)
        entry["meilleures_apres_coup"] = [{"sortie": label(g[k]), "net_moyen": round(m, 2)} for m, k in ranks[:5]]
        bn = [base_net[i] for i in allc if base_net.get(i) is not None]
        entry["actuelle_sur_tout"] = round(statistics.mean(bn), 2) if bn else None
        res["groupes"][gname] = entry
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def show(res: dict):
    print(f"{res['coins']} coins ({', '.join(f'{k} {v}' for k, v in res['par_source'].items())}), "
          f"{res['grille']} façons de sortir essayées, profil « {res['profil']} », résultat net.")
    for gname, e in res["groupes"].items():
        print(f"\n== {gname}")
        for s in ("tous", "direct", "historique"):
            v = e[s]
            if not v.get("coins_juges"):
                print(f"  {s:10s} : pas de jour jugé")
                continue
            print(f"  {s:10s} : {v['coins_juges']} coins jugés sur {v['jours']} jours — actuelle {v['net_actuel']:+.2f} % → "
                  f"grille {v['net_grille']:+.2f} % ({v['gain_pts']:+.2f} pts), jours gagnés {v['jours_gagnes']}, "
                  f"IC 90 % {v['ic90_gain_par_jour']} → {v['verdict']}")
        print("  sorties retenues jour par jour : " + " | ".join(f"{k} ({n} j)" for k, n in e["sorties_choisies"].items()))
        print(f"  pour info, après coup (sur-appris) : actuelle {e['actuelle_sur_tout']:+.2f} %, meilleures :")
        for b in e["meilleures_apres_coup"][:3]:
            print(f"    {b['net_moyen']:+.2f} %  {b['sortie']}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    show(run(sys.argv[1] if len(sys.argv) > 1 else "claude"))
    print(f"\nDétail : {OUT}")


if __name__ == "__main__":
    main()
