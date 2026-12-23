"""Où se perd l'argent ? Décomposition du résultat net moyen par coin (achat à 20 s, 0,1 SOL, profil « claude »).

Pour chaque coin jugeable (mêmes coins que le décideur IA : direct + historique), on rejoue la sortie avec et sans
coûts, et on la compare à une sortie idéale :
- sortie idéale : vendre au meilleur prix des 5 premières minutes après l'achat (plus haut des points fins / bougies,
  donc un peu optimiste) ;
- frais : pump.fun + routeur (% à l'achat et à la vente) et frais fixes par transaction ;
- glissement : glissement simulé à l'achat et à la vente, et exécution des stops sous leur niveau (STOP_SLIP_PCT) ;
- sorties : écart entre la sortie idéale et la vraie sortie (brutes, sans coûts) ;
- entrée : ce que vaut le coin après 20 s quoi qu'on fasse (garder 5 min, garder 30 min, part des coins qui ne
  remontent jamais assez pour couvrir les coûts).

Résultat additif : net = idéal brut − écart des sorties − glissement des stops − glissement simulé − frais.
Deux groupes : tous les coins, et les 20 % que le décideur IA classe le mieux chaque jour (jours jamais vus).

Usage : .venv\\Scripts\\python.exe tools\\decomposition.py        → data/decomposition.json
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import decider, replay           # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "decomposition.json"
IDEAL_MIN = 5.0


def _sim(pts, pol, costs, stop_slip=None):
    old = replay.STOP_SLIP_PCT
    if stop_slip is not None:
        replay.STOP_SLIP_PCT = stop_slip
    try:
        return replay.simulate(pts, pol, costs)
    finally:
        replay.STOP_SLIP_PCT = old


def _net_at(x: float, costs: dict) -> float:
    """Résultat net (%) d'un achat puis d'une vente totale à x (multiple du prix d'achat)."""
    size, fixed, rent = costs["size_sol"], costs["fixed_sol"], costs.get("rent_sol", 0.0)
    got = size * (1 - costs["buy_pct"] / 100) * x * (1 - costs["sell_pct"] / 100) - fixed
    return (got - (size + fixed + rent)) / (size + fixed + rent) * 100


def _close_at(pts, minute: float) -> float:
    v = 1.0
    for t, _hi, _lo, cl in pts:
        if t > minute:
            break
        v = cl
    return v


def coin_parts(pts, pol: dict, costs: dict, fee_pct: float) -> dict:
    zero = {"buy_pct": 0.0, "sell_pct": 0.0, "fixed_sol": 0.0, "rent_sol": 0.0, "size_sol": costs["size_sol"]}
    fees_only = dict(costs, buy_pct=fee_pct, sell_pct=fee_pct)
    net = _sim(pts, pol, costs)
    if net is None:
        return {}
    no_slip = _sim(pts, pol, fees_only)                  # sans glissement simulé (frais gardés)
    gross = _sim(pts, pol, zero)                         # sans aucun coût (stops toujours glissés)
    gross0 = _sim(pts, pol, zero, stop_slip=0.0)         # stops exécutés à leur niveau
    best = max([hi for t, hi, _lo, _cl in pts if 0 < t <= IDEAL_MIN] + [1.0])
    return {
        "net": net["pnl_pct"], "sortie": net["sortie"],
        "frais": no_slip["pnl_pct"] - gross["pnl_pct"],          # négatif
        "glissement_simule": net["pnl_pct"] - no_slip["pnl_pct"],
        "glissement_stops": gross["pnl_pct"] - gross0["pnl_pct"],
        "brut_sans_glissement": gross0["pnl_pct"],
        "ideal_brut": (best - 1) * 100, "ideal_net": _net_at(best, costs),
        "garder_5min_brut": (_close_at(pts, 5) - 1) * 100, "garder_30min_brut": (_close_at(pts, 30) - 1) * 100,
        "ideal_couvre_couts": _net_at(best, costs) > 0,
    }


def summarize(parts: list[dict]) -> dict:
    if not parts:
        return {"coins": 0}
    m = {k: round(statistics.mean(p[k] for p in parts), 2) for k in (
        "net", "frais", "glissement_simule", "glissement_stops", "brut_sans_glissement", "ideal_brut", "ideal_net",
        "garder_5min_brut", "garder_30min_brut")}
    m["ecart_sorties"] = round(m["brut_sans_glissement"] - m["ideal_brut"], 2)          # négatif
    m["coins"] = len(parts)
    m["ideal_ne_couvre_pas_les_couts_pct"] = round(sum(not p["ideal_couvre_couts"] for p in parts) / len(parts) * 100, 1)
    m["mediane_ideal_brut"] = round(statistics.median(p["ideal_brut"] for p in parts), 1)
    by_exit = defaultdict(list)
    for p in parts:
        by_exit[p["sortie"]].append(p["net"])
    m["par_sortie"] = {k: {"coins": len(v), "part_pct": round(len(v) / len(parts) * 100, 1),
                           "net_moyen": round(statistics.mean(v), 1),
                           "contribution_pts": round(sum(v) / len(parts), 2)}
                       for k, v in sorted(by_exit.items(), key=lambda kv: -len(kv[1]))}
    return m


def run(profile: str = "claude", size_sol: float | None = None, write: bool = True) -> dict:
    import historique as H
    import variables as V
    cfg, _prof = H.load_profile(profile)
    pols, costs = decider.policies(cfg), replay.costs_from_cfg(cfg, size_sol=size_sol)
    fee_pct = cfg.execution.pump_fee_pct + cfg.execution.router_fee_pct
    rows, live = V.load_rows(), V.load_live_rows()
    used, src = V.union_rows(rows, live)
    feats, ys, dates, mints = V.dataset(used, cfg, 20)
    by_mint = {r["mint"]: r for r in used}
    # 20 % les mieux classés par le décideur actuel, jour par jour (appris sur les jours d'avant)
    j = V.judge_full(feats, ys, dates, decider.FEATURES)
    per_day = defaultdict(list)
    for day, ev, name, _y, i in j:
        per_day[day].append((ev, name, i))
    picks = {}
    for day, lst in per_day.items():
        lst.sort(key=lambda x: -x[0])
        for ev, name, i in lst[:max(1, int(round(len(lst) * 0.2)))]:
            picks[i] = name
    out = {"couts": costs, "frais_pct_par_cote": fee_pct,
           "glissement_simule_pct_par_cote": round(cfg.paper.extra_slippage_pct + costs["impact_pct"], 3),
           "stop_glisse_pct": replay.STOP_SLIP_PCT, "sortie_ideale": f"meilleur prix des {IDEAL_MIN:g} premières minutes"}
    groups: dict[str, list] = defaultdict(list)
    for i, m in enumerate(mints):
        pts = decider.aligned_points(by_mint[m], 20)
        if not pts:
            continue
        for exit_name in ("rapide", "standard", "coureur"):
            p = coin_parts(pts, pols[exit_name], costs, fee_pct)
            if not p:
                continue
            groups[f"tous · {exit_name}"].append(p)
            groups[f"{src[m]} · {exit_name}"].append(p)
            if i in picks:
                groups[f"choisis par l'IA (top 20 %) · {exit_name}"].append(p)
        if i in picks:
            p = coin_parts(pts, pols[picks[i]], costs, fee_pct)
            if p:
                groups["choisis par l'IA (top 20 %) · sortie choisie"].append(p)
    out["groupes"] = {k: summarize(v) for k, v in sorted(groups.items())}
    out["jours_juges_ia"] = sorted(per_day)
    if write:
        OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


OUT_SIZES = DATA / "decomposition_mises.json"
SIZES = (0.1, 0.2, 0.5)
GROUPS_SIZES = ("tous · standard", "choisis par l'IA (top 20 %) · sortie choisie")


def run_sizes(profile: str = "claude") -> dict:
    """Même décomposition pour plusieurs mises : les frais fixes pèsent moins, l'impact sur la courbe plus."""
    res = {}
    for s in SIZES:
        o = run(profile, size_sol=s, write=False)
        res[f"{s:g} SOL"] = {"couts": o["couts"], **{g: {k: o["groupes"][g].get(k) for k in (
            "coins", "net", "frais", "glissement_simule", "glissement_stops", "ideal_net",
            "ideal_ne_couvre_pas_les_couts_pct")} for g in GROUPS_SIZES if g in o["groupes"]}}
    OUT_SIZES.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def show_sizes(res: dict):
    for s, o in res.items():
        c = o["couts"]
        print(f"== mise {s} : {c['buy_pct']} % par côté (dont impact {c['impact_pct']} %) + {c['fixed_sol']} SOL par "
              f"transaction + loyer {c.get('rent_sol', 0)} SOL (= {(c['fixed_sol'] * 2 + c.get('rent_sol', 0)) / c['size_sol'] * 100:.2f} "
              f"% de la mise par aller-retour)")
        for g, m in o.items():
            if g == "couts" or not m.get("coins"):
                continue
            print(f"  {g} ({m['coins']} coins) : net {m['net']:+.1f} % — frais {m['frais']:+.1f} · glissement "
                  f"{m['glissement_simule']:+.1f} · stops {m['glissement_stops']:+.1f} ; sortie idéale nette "
                  f"{m['ideal_net']:+.1f} %, {m['ideal_ne_couvre_pas_les_couts_pct']} % ne couvrent pas les coûts")


def show(out: dict):
    print(f"Coûts par côté : frais {out['frais_pct_par_cote']} % + glissement {out['glissement_simule_pct_par_cote']} % "
          f"+ {out['couts']['fixed_sol']} SOL par transaction + loyer du compte {out['couts'].get('rent_sol', 0)} SOL ; stops exécutés {out['stop_glisse_pct']} % sous leur niveau.")
    for name, m in out["groupes"].items():
        if not m.get("coins"):
            continue
        print(f"\n== {name} : {m['coins']} coins")
        print(f"  sortie idéale (meilleur prix des 5 min) brute {m['ideal_brut']:+.1f} %  (médiane {m['mediane_ideal_brut']:+.1f} %)"
              f" → nette {m['ideal_net']:+.1f} % ; {m['ideal_ne_couvre_pas_les_couts_pct']} % des coins ne couvrent même pas les coûts")
        print(f"  − écart des vraies sorties {m['ecart_sorties']:+.1f} pts · glissement des stops {m['glissement_stops']:+.1f} · "
              f"glissement simulé {m['glissement_simule']:+.1f} · frais {m['frais']:+.1f} → net {m['net']:+.1f} %")
        print(f"  entrée : garder 5 min {m['garder_5min_brut']:+.1f} % brut, garder 30 min {m['garder_30min_brut']:+.1f} % brut")
        print("  sorties : " + " · ".join(f"{k} {v['part_pct']} % des coins, net {v['net_moyen']:+.1f} % ({v['contribution_pts']:+.1f} pts)"
                                       for k, v in m["par_sortie"].items()))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    if "--mises" in sys.argv:
        show_sizes(run_sizes())
        print(f"\nDétail : {OUT_SIZES}")
        return
    show(run())
    print(f"\nDétail : {OUT}")


if __name__ == "__main__":
    main()
