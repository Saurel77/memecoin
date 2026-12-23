"""Banc de test : rejoue des stratégies d'entrée (avec les règles de sortie et les frais) sur les coins suivis après
coup (data/outcomes.jsonl) et compare leur résultat NET, en ordre chronologique.

Utilisation (depuis le dossier memebot) :
    .venv\\Scripts\\python.exe tools\\replay.py
    .venv\\Scripts\\python.exe tools\\replay.py --depuis 2026-12-06 --source courbe
Options : --profil NOM (règles de sortie par défaut pour les anciens coins, « claude » par défaut),
          --depuis / --jusqu AAAA-MM-JJ, --source courbe|migré|tout, --json
          --repli : « attendre un repli » au lieu d'acheter à la décision (→ data/repli_essai.json)

Lecture des résultats :
- « P&L total » : ce qu'aurait gagné ou perdu le bot (0,1 SOL par trade) en achetant ces coins à sa décision ;
- « IC 90 % » : fourchette probable de ce total si on rejouait la période (tirage de jours entiers) ;
  si elle contient 0, on ne peut pas dire que la stratégie gagne (ou perd) ;
- « vs règles » : écart avec les règles actuelles, sur la même période. Une stratégie n'est meilleure que si
  cet écart est positif avec un IC 90 % au-dessus de 0, ET positif sur chaque moitié de la période.
Seuls les coins avec une trajectoire (depuis le 04/12/2026) peuvent être rejoués.
Ce script ne modifie rien.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import replay  # noqa: E402
from bot.config import GLOBAL_SECTIONS, PROFILE_SECTIONS, build_config, read_yaml  # noqa: E402


def load_profile(name: str):
    """Réglages d'un profil, en lecture seule (aucun fichier n'est réécrit)."""
    meta = read_yaml(ROOT / "profils" / "profils.yaml")
    names = [str(n) for n in meta.get("noms") or []]
    n = names.index(name) + 1 if name in names else int(meta.get("actif", 1))
    data = {k: v for k, v in read_yaml(ROOT / "config.yaml").items() if k in GLOBAL_SECTIONS or k not in PROFILE_SECTIONS}
    data.update({k: v for k, v in read_yaml(ROOT / "profils" / f"profil-{n}.yaml").items() if k not in GLOBAL_SECTIONS})
    cfg, _ = build_config(data)
    return cfg, (names[n - 1] if n - 1 < len(names) else str(n))


def is_migrated(r: dict) -> bool:
    return str(r.get("source", "")).startswith("migr") or bool((r.get("features") or {}).get("migrated"))


def load_rows(path: Path, since: str = "", until: str = "", source: str = "tout") -> list[dict]:
    from bot import outcomes
    catchup = outcomes.catchup_nets(path.parent)       # anciennes lignes complétées (tools/nets_manquants.py)
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = outcomes.merge_catchup(json.loads(line), catchup)
            except ValueError:
                continue
            if r.get("verdict") in ("mort", "introuvable", "aberrant") or not (r.get("path") or r.get("fine_path")):
                continue
            d = r.get("date", "")
            if (since and d < since) or (until and d[:10] > until):
                continue
            if source == "courbe" and is_migrated(r) or source == "migré" and not is_migrated(r):
                continue
            rows.append(r)
    rows.sort(key=lambda r: r.get("date", ""))
    return rows


def real_trades(path: Path) -> dict[str, float]:
    """P&L réel (simulation) de chaque coin acheté, en % de la mise : mint -> %."""
    out: dict[str, list] = defaultdict(lambda: [0.0, 0.0])
    try:
        with open(path, encoding="utf-8") as fh:
            for r in csv.DictReader(fh, delimiter=";"):
                f = lambda k: float((r.get(k) or "0").replace(",", ".") or 0)  # noqa: E731
                if r.get("action") == "ACHAT":
                    out[r["mint"]][0] += -f("sol")
                elif r.get("action") == "VENTE":
                    out[r["mint"]][1] += f("pnl_sol")
    except OSError:
        return {}
    return {m: pnl / cost * 100 for m, (cost, pnl) in out.items() if cost > 0}


def rules_buy(r: dict) -> bool:
    """Les règles du profil auraient-elles acheté ? Quand l'IA a décidé (depuis le 07/12/2026), les règles sont
    évaluées en fantôme et notées dans features["regles"]."""
    f = r.get("features") or {}
    if "regles" in f:
        return f["regles"] == "achat"
    return r["decision"] in ("ACHAT", "non acheté")


def ai_buy(r: dict) -> bool:
    return bool(((r.get("features") or {}).get("ia") or {}).get("buy"))


AI_WF = "IA (validation glissante)"

STRATEGIES = {
    "règles actuelles": rules_buy,
    "achats réels du bot": lambda r: r["decision"] == "ACHAT",
    "tous les coins suivis": lambda r: True,
    "courbe, market cap ≥ 5 000 $": lambda r: not is_migrated(r) and (r.get("ref_mcap_usd") or 0) >= 5000,
    "score fantôme ≥ 25 %": lambda r: ((r.get("features") or {}).get("shadow_score") or 0) >= 0.25,
    "règles + score ≥ 25 %": lambda r: rules_buy(r)
    and ((r.get("features") or {}).get("shadow_score") or 0) >= 0.25,
    "IA en simulation (ses achats)": ai_buy,
}


def ai_walk_forward(rows: list[dict], cfg) -> list[tuple]:
    """Ce qu'aurait fait le décideur IA, chaque jour entraîné seulement sur les jours d'avant (exploration ou
    marge rentable, comme en vrai). Le premier jour n'est jamais jugé (rien pour l'entraîner)."""
    from bot import decider
    feats, ys, dates = decider.labels(decider.training_rows(rows), cfg)
    if not feats:
        return []
    wf = decider.walk_forward(feats, ys, dates)
    margin, _ = decider.pick_margin({m: wf[m] for m in decider.MARGINS})
    size = cfg.position.trade_size_sol
    trades = wf[margin] if margin is not None else wf["exploration"]
    return [(d, {"pnl_pct": p, "pnl_sol": p / 100 * size, "sortie": name}, None) for d, name, p in trades]


def run(rows: list[dict], cfg) -> tuple[dict, dict]:
    default_policy = {False: replay.policy_from_cfg(cfg, False), True: replay.policy_from_cfg(cfg, True)}
    results: dict[str, list] = {}
    for name, keep in STRATEGIES.items():
        res = []
        for r in rows:
            if not keep(r):
                continue
            snipe = bool((r.get("features") or {}).get("snipe"))
            pol = r.get("policy") or default_policy[snipe]
            costs = r.get("costs") or replay.costs_from_cfg(cfg, is_migrated(r), snipe)
            res.append((r.get("date", ""), replay.net_result(r, pol, costs), r))
        results[name] = res
    try:
        results[AI_WF] = ai_walk_forward(rows, cfg)
    except Exception as exc:                       # le banc reste utilisable sans le décideur
        print(f"(validation de l'IA impossible : {exc})")
    base = [(d, x) for d, x, _ in results["règles actuelles"]]
    summary = {}
    for name, res in results.items():
        s = replay.summarize([(d, x) for d, x, _ in res])
        if name != "règles actuelles":
            s["vs_regles"] = replay.compare(base, [(d, x) for d, x, _ in res])
        summary[name] = s
    return summary, results


def fmt_sol(v) -> str:
    return f"{v:+.3f}".replace(".", ",")


# ---------------------------------------------------------------------------- étape 4 : « attendre un repli »
# Piste « juger la chart » (PLAN_AUTONOMIE.md § 6, étape 4) : au lieu d'acheter à la décision (20 s), attendre que le
# prix revienne en arrière. Constat du 13/12 : acheter juste après une grosse bougie (variation 30 s > +20 %) coûte
# cher. Chaque jour, la variante retenue est la meilleure des jours d'avant ; elle est jugée sur le jour suivant.
REPLI_WAITS = (15, 30, 60, 120)             # s d'attente maximum après la décision
REPLI_DROPS = (5, 10, 15, 20, 30)           # % de repli attendu
REPLI_DELAYS = (15, 30, 60, 70, 120, 160)   # attente sans condition ; 70 s = achat à 90 s d'âge, 160 s = à 3 min
BIG_CANDLE_PCT = 20.0                       # « grosse bougie » : variation 30 s au-dessus de ce seuil
COVER_S = 160                               # prix lus nécessaires jusqu'à 160 s après la décision
REPLI_OUT = ROOT / "data" / "repli_essai.json"


def repli_variants() -> list[dict]:
    import itertools
    out = []
    for big in (False, True):
        for d in REPLI_DELAYS:
            out.append({"attente_s": d, "repli_pct": None, "depuis_plus_haut": False, "sinon_acheter": True,
                        "grosse_bougie": big})
        for w, p, fp, end in itertools.product(REPLI_WAITS, REPLI_DROPS, (False, True), (True, False)):
            out.append({"attente_s": w, "repli_pct": p, "depuis_plus_haut": fp, "sinon_acheter": end,
                        "grosse_bougie": big})
    return out


def repli_label(v: dict) -> str:
    if v["repli_pct"] is None:
        s = f"acheter {v['attente_s']} s plus tard"
        if v["attente_s"] in (70, 160):
            s += f" (à {20 + v['attente_s']} s d'âge, comme la décision tardive)"
    else:
        s = (f"attendre jusqu'à {v['attente_s']} s un repli de {v['repli_pct']} % sous "
             f"{'le plus haut' if v['depuis_plus_haut'] else 'le prix de décision'}, "
             f"{'sinon acheter' if v['sinon_acheter'] else 'sinon ne pas acheter'}")
    return ("après une grosse bougie seulement : " if v["grosse_bougie"] else "") + s


def repli_points(r: dict) -> tuple[list | None, str]:
    """Trajectoire depuis 20 s (multiple du prix à 20 s), en prix lus jusqu'à COVER_S après la décision : suivi fin
    du direct (~5 s), sinon chart seconde par seconde (historique, 3 min), puis la suite du suivi."""
    from bot import chart, decider
    pts = decider.aligned_points(r, 20)
    if pts is None:
        return None, ""
    w = COVER_S / 60
    if any(replay._single(p) and p[0] >= w for p in pts) and all(replay._single(p) for p in pts if p[0] < w):
        return pts, "suivi"
    c = chart.of_row(r)
    if not c or (c.get("age_fin") or 0) < 20 + COVER_S:
        return None, ""
    s = chart.series(c)
    s.append(s[-1])                                   # prix à la fin de la chart
    if not s[20]:
        return None, ""
    fine = [((a - 20) / 60, s[a] / s[20], s[a] / s[20], s[a] / s[20]) for a in range(21, len(s))]
    return [(0.0, 1.0, 1.0, 1.0)] + fine + [p for p in pts if p[0] > fine[-1][0]], "chart"


SKIP = float("nan")                         # variante qui n'achète pas ce coin (repli jamais venu)
REPLI_MIN_TRADES = 30                       # trades des jours d'avant minimum pour choisir une variante
REPLI_MIN_TEST = 300                        # coins (et trades) jugés minimum pour un verdict


def _is_skip(v) -> bool:
    return v is not None and v != v


def _repli_sims(args):
    """{sortie: (net en achetant à la décision, [net de chaque variante ; SKIP = pas d'achat ; None = non jugeable])}"""
    pts, big, pols, costs, variants = args
    entries = []
    for v in variants:
        if v["grosse_bougie"] and not big:
            entries.append("idem")
        else:
            entries.append(replay.delayed_entry(pts, v["attente_s"], v["repli_pct"], v["depuis_plus_haut"],
                                                v["sinon_acheter"]))
    out = {}
    for name, pol in pols.items():
        s = replay.simulate(pts, pol, costs)
        b = s["pnl_pct"] if s else None
        vals = []
        for e in entries:
            if e == "idem":
                vals.append(b)
            elif e is None:
                vals.append(None)
            elif not e["achat"]:
                vals.append(SKIP)
            else:
                s = replay.simulate(e["points"], pol, costs)
                vals.append(s["pnl_pct"] if s else None)
        out[name] = (b, vals)
    return out


def _repli_judge(items: list, nets: dict, base: dict, days: list, allowed: list) -> tuple[list, Counter]:
    """items [(k, jour)]. Chaque jour : la variante (parmi `allowed`) au meilleur net moyen PAR TRADE sur les jours
    d'avant (au moins REPLI_MIN_TRADES trades), appliquée au jour jamais vu.
    -> ([(jour, k, net de la variante ou SKIP, net en achetant à la décision)], variantes choisies)"""
    import sorties as S
    by_day = defaultdict(list)
    for k, d in items:
        by_day[d].append(k)
    judged, chosen = [], Counter()
    for day in days:
        te = by_day.get(day)
        prev = [k for d in days if d < day for k in by_day.get(d, [])]
        if not te or len(prev) < S.MIN_CHOICE:
            continue
        best = None
        for j in allowed:
            vals = [nets[k][j] for k in prev if nets[k][j] is not None]
            if len(vals) < len(prev) * 0.9:
                continue
            tr = [v for v in vals if not _is_skip(v)]
            if len(tr) < REPLI_MIN_TRADES:
                continue
            m = sum(tr) / len(tr)
            if best is None or m > best[0]:
                best = (m, j)
        if best is None:
            continue
        chosen[best[1]] += 1
        judged += [(day, k, nets[k][best[1]], base[k]) for k in te
                   if nets[k][best[1]] is not None and base[k] is not None]
    return judged, chosen


def _repli_verdict(judged: list) -> dict:
    """Net moyen PAR TRADE de la variante contre celui de l'achat à la décision (tous les coins du jour). Ne pas
    acheter n'est donc pas compté comme un gain : sauter des coins au hasard donnerait un écart nul."""
    import statistics
    import sorties as S
    if not judged:
        return {"coins_juges": 0, "trades": 0, "verdict": "pas de jour jugé"}
    trades = [(d, c, b) for d, _k, c, b in judged if not _is_skip(c)]
    out = {"coins_juges": len(judged), "jours": len({d for d, *_r in judged}), "trades": len(trades),
           "sans_achat_pct": round((1 - len(trades) / len(judged)) * 100, 1),
           "net_actuel": round(statistics.mean(b for *_r, b in judged), 2)}
    if not trades:
        out["verdict"] = "aucun achat"
        return out
    out["net_repli_par_trade"] = round(statistics.mean(c for _d, c, _b in trades), 2)
    out["gain_par_trade_pts"] = round(out["net_repli_par_trade"] - out["net_actuel"], 2)
    # d'où vient l'écart : le prix d'entrée (mêmes coins achetés à la décision) ou le choix des coins
    same = statistics.mean(b for _d, _c, b in trades)
    out["effet_prix_pts"] = round(out["net_repli_par_trade"] - same, 2)
    out["effet_choix_pts"] = round(same - out["net_actuel"], 2)
    # résultat total pour 100 coins vus (en mises) : acheter moins réduit aussi la perte totale
    out["total_pour_100_coins"] = {"actuel": round(out["net_actuel"], 1),
                                   "repli": round(sum(c for _d, c, _b in trades) / len(judged), 1)}
    by_day = defaultdict(lambda: ([], []))
    for d, _k, c, b in judged:
        by_day[d][1].append(b)
        if not _is_skip(c):
            by_day[d][0].append(c)
    diffs = {d: (statistics.mean(cs) - statistics.mean(bs), len(cs)) for d, (cs, bs) in by_day.items() if cs}
    won = sum(x > 0 for x, _n in diffs.values())
    ci = S._ci([x for x, _n in diffs.values()])
    out["jours_gagnes"] = f"{won}/{len(diffs)}"
    out["ic90_gain_par_jour"] = ci
    ds = sorted(diffs)
    out["moities"] = {}
    for lab, part in (("1re moitié", ds[:len(ds) // 2]), ("2e moitié", ds[len(ds) // 2:])):
        n = sum(diffs[d][1] for d in part)
        out["moities"][lab] = {"trades": n,
                               "gain_pts": round(sum(diffs[d][0] * diffs[d][1] for d in part) / n, 2) if n else None}
    if len(judged) < REPLI_MIN_TEST or len(trades) < REPLI_MIN_TEST:
        out["verdict"] = f"pas assez de données ({len(judged)} coins, {len(trades)} trades jugés ; il en faut " \
                         f"{REPLI_MIN_TEST})"
    elif out["gain_par_trade_pts"] > 0 and won > len(diffs) / 2 and ci[0] > 0 and all(
            (m["gain_pts"] or 0) > 0 for m in out["moities"].values()):
        out["verdict"] = "prouvé : meilleur net par trade sur des jours jamais vus, sur chaque moitié"
    else:
        out["verdict"] = "pas prouvé"
    return out


FAMILIES = {
    "mêmes coins, autre prix": lambda v: v["repli_pct"] is None or v["sinon_acheter"],
    "le repli comme filtre": lambda v: v["repli_pct"] is not None and not v["sinon_acheter"],
}


def repli_study(cfg, profile: str) -> dict:
    """Achat retardé contre achat à la décision, mêmes coins, mêmes sorties, mêmes frais."""
    import time
    from concurrent.futures import ProcessPoolExecutor
    import sorties as S
    import variables as V
    from bot import decider
    pols, costs = decider.policies(cfg), replay.costs_from_cfg(cfg)
    used, src = V.union_rows(V.load_rows(), V.load_live_rows())
    feats, ys, dates, mints = V.dataset(used, cfg, 20)
    rows = {r["mint"]: r for r in decider.training_rows(used)}
    # coins que le décideur IA aurait achetés (top 20 % par jour jamais vu) et sortie qu'il aurait choisie
    per_day = defaultdict(list)
    for day, ev, name, _y, i in V.judge_full(feats, ys, dates, decider.FEATURES):
        per_day[day].append((ev, name, i))
    picks = {}
    for lst in per_day.values():
        lst.sort(key=lambda x: -x[0])
        for _ev, name, i in lst[:max(1, int(round(len(lst) * S.TOP)))]:
            picks[i] = name
    real = {}                                        # achats réels de l'IA en simulation (depuis le 07/12)
    for i, m in enumerate(mints):
        ia = (rows[m].get("features") or {}).get("ia") or {}
        if ia.get("buy") and ia.get("sortie") in pols:
            real[i] = ia["sortie"]
    variants = repli_variants()
    jobs, keep = [], []
    for i, m in enumerate(mints):
        pts, how = repli_points(rows[m])
        if pts is None:
            continue
        need = {"standard"} | ({picks[i]} if i in picks else set()) | ({real[i]} if i in real else set())
        big = (feats[i].get("change30") or 0) > BIG_CANDLE_PCT
        jobs.append((pts, big, {n: pols[n] for n in need}, costs, variants))
        keep.append((i, how, big, rows[m].get("verdict") == "mort"))
    with ProcessPoolExecutor() as ex:
        sims = list(ex.map(_repli_sims, jobs, chunksize=20))
    days = sorted({dates[i][:10] for i, *_ in keep})
    pos = {i: k for k, (i, *_r) in enumerate(keep)}
    res = {"date": time.strftime("%Y-%m-%d %H:%M"), "profil": profile, "couts": costs, "variantes": len(variants),
           "coins": len(keep), "par_source": dict(Counter(src[mints[i]] for i, *_ in keep)),
           "trajectoire": dict(Counter(h for _i, h, *_r in keep)),
           "grosse_bougie": sum(b for _i, _h, b, _m in keep), "morts": sum(m for *_r, m in keep), "groupes": {}}
    groups = {"tous les coins": {i: "standard" for i, *_ in keep},
              "top 20 % de l'IA": {i: n for i, n in picks.items() if i in pos},
              "achats réels de l'IA": {i: n for i, n in real.items() if i in pos}}
    for gname, exits in groups.items():
        ks = {pos[i]: exits[i] for i in exits}
        nets = {k: sims[k][name][1] for k, name in ks.items()}
        base = {k: sims[k][name][0] for k, name in ks.items()}
        items = [(k, dates[keep[k][0]][:10]) for k in ks]
        entry = {"coins": len(ks), "familles": {}}
        for fam, ok in FAMILIES.items():
            allowed = [j for j, v in enumerate(variants) if ok(v)]
            judged, chosen = _repli_judge(items, nets, base, days, allowed)
            f = {"tous": _repli_verdict(judged),
                 "sans_coins_morts": _repli_verdict([x for x in judged if not keep[x[1]][3]]),
                 "apres_grosse_bougie": _repli_verdict([x for x in judged if keep[x[1]][2]]),
                 "direct": _repli_verdict([x for x in judged if src[mints[keep[x[1]][0]]] == "direct"]),
                 "historique": _repli_verdict([x for x in judged if src[mints[keep[x[1]][0]]] == "historique"]),
                 "variantes_choisies": {repli_label(variants[j]): n for j, n in chosen.most_common()}}
            # meilleures après coup (sur-appris : choisies ET mesurées sur les mêmes coins), 100 trades au moins
            ranks = []
            for j in allowed:
                vals = [(nets[k][j], base[k]) for k, _d in items if nets[k][j] is not None and base[k] is not None]
                tr = [c for c, _b in vals if not _is_skip(c)]
                if len(vals) >= len(items) * 0.9 and len(tr) >= 100:
                    ranks.append((sum(tr) / len(tr) - sum(b for _c, b in vals) / len(vals), len(tr), j))
            ranks.sort(reverse=True)
            f["meilleures_apres_coup"] = [{"variante": repli_label(variants[j]), "gain_par_trade_pts": round(g, 2),
                                           "trades": n} for g, n, j in ranks[:5]]
            entry["familles"][fam] = f
        # lien avec la décision tardive : achat à 90 s / 3 min d'âge, fixé d'avance (pas choisi), tous les jours
        entry["decision_tardive"] = {}
        for j, v in enumerate(variants):
            if v["repli_pct"] is None and not v["grosse_bougie"] and v["attente_s"] in (70, 160):
                entry["decision_tardive"][f"achat à {20 + v['attente_s']} s d'âge"] = _repli_verdict(
                    [(d, k, nets[k][j], base[k]) for k, d in items if nets[k][j] is not None and base[k] is not None])
        res["groupes"][gname] = entry
    REPLI_OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def repli_show(res: dict):
    print(f"« Attendre un repli » contre achat à la décision (20 s) — profil « {res['profil']} », "
          f"{res['coins']} coins ({res['par_source']}), trajectoire {res['trajectoire']}, "
          f"{res['grosse_bougie']} après une grosse bougie, {res['morts']} morts ; {res['variantes']} variantes.")
    print("Chaque jour : variante au meilleur net par trade les jours d'avant, jugée sur ce jour jamais vu (net de "
          "frais).\nGain = net par trade de la variante − net moyen en achetant tout à la décision.")

    def line(lab, v):
        if not v.get("trades"):
            print(f"   {lab:22s} {v.get('verdict')}")
            return
        m = v.get("moities", {})
        print(f"   {lab:22s} {v['coins_juges']:>5} coins, {v['trades']:>5} trades, {v['jours']:>2} j : actuel "
              f"{v['net_actuel']:+6.2f} %, variante {v['net_repli_par_trade']:+6.2f} %/trade → "
              f"{v['gain_par_trade_pts']:+5.2f} pts (prix {v['effet_prix_pts']:+.2f}, choix {v['effet_choix_pts']:+.2f}) ; "
              f"IC 90 % {v['ic90_gain_par_jour'][0]:+.2f} à {v['ic90_gain_par_jour'][1]:+.2f}, jours {v['jours_gagnes']}, "
              f"moitiés {m.get('1re moitié', {}).get('gain_pts')} / {m.get('2e moitié', {}).get('gain_pts')} "
              f"— {v['verdict']}")
    for g, e in res["groupes"].items():
        print(f"\n=== {g} ({e['coins']} coins)")
        for fam, f in e["familles"].items():
            print(f" {fam}")
            for k in ("tous", "sans_coins_morts", "apres_grosse_bougie"):
                line(k.replace("_", " "), f[k])
            ch = list(f["variantes_choisies"].items())[:3]
            if ch:
                print("   choisies : " + "; ".join(f"{k} ({n} j)" for k, n in ch))
            if f["meilleures_apres_coup"]:
                x = f["meilleures_apres_coup"][0]
                print(f"   meilleure après coup (sur-appris) : {x['variante']} {x['gain_par_trade_pts']:+.2f} pts "
                      f"({x['trades']} trades)")
        print(" décision tardive (fixée d'avance)")
        for k, v in e["decision_tardive"].items():
            line(k, v)
    print(f"\nDétail : {REPLI_OUT}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Banc de test des stratégies (résultat net rejoué)")
    ap.add_argument("--profil", default="claude")
    ap.add_argument("--depuis", default="")
    ap.add_argument("--jusqu", default="")
    ap.add_argument("--source", default="tout", choices=("tout", "courbe", "migré"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--repli", action="store_true",
                    help="étape 4 de la piste chart : attendre un repli au lieu d'acheter à la décision")
    a = ap.parse_args(argv)
    data = Path(a.data)
    cfg, pname = load_profile(a.profil)
    if a.repli:
        repli_show(repli_study(cfg, pname))
        return
    rows = load_rows(data / "outcomes.jsonl", a.depuis, a.jusqu, a.source)
    summary, results = run(rows, cfg)
    # contrôle du rejeu : sur les coins vraiment achetés, rejeu vs P&L réel de la simulation
    real = real_trades(data / "trades_paper.csv")
    pairs = [(x["pnl_pct"], real[r["mint"]]) for _, x, r in results["achats réels du bot"]
             if x is not None and r["mint"] in real]
    check = None
    if pairs:
        check = {"coins": len(pairs), "rejeu_moyen_pct": round(sum(p for p, _ in pairs) / len(pairs), 1),
                 "reel_moyen_pct": round(sum(q for _, q in pairs) / len(pairs), 1),
                 "meme_signe_pct": round(sum((p > 0) == (q > 0) for p, q in pairs) / len(pairs) * 100)}
    if a.json:
        print(json.dumps({"profil": pname, "coins": len(rows), "strategies": summary, "controle": check},
                         ensure_ascii=False, indent=1))
        return
    days = sorted({r["date"][:10] for r in rows})
    print(f"Banc de test — règles de sortie par défaut : profil « {pname} » — {len(rows)} coins rejouables"
          + (f" du {days[0]} au {days[-1]} ({len(days)} jours)" if days else ""))
    if not rows:
        print("Aucun coin avec trajectoire sur cette période.")
        return
    if len(days) < 7:
        print(f"⚠ Seulement {len(days)} jour(s) : les intervalles de confiance ne sont pas fiables "
              "(il en faut au moins 7). Rien à conclure pour l'instant.")
    print()
    head = f"{'Stratégie':32} {'trades':>6} {'gagn.':>6} {'moy.':>7} {'P&L total':>10} {'IC 90 %':>19} " \
           f"{'1re ½':>8} {'2e ½':>8}  vs règles (IC 90 %)"
    print(head)
    print("-" * len(head))
    for name, s in summary.items():
        if not s.get("trades"):
            print(f"{name:32} {0:>6}")
            continue
        lo, hi = s["ic90_sol"]
        vs = s.get("vs_regles")
        vs_txt = "" if vs is None else f"{fmt_sol(vs['ecart_sol'])} ({fmt_sol(vs['ic90_sol'][0])} à {fmt_sol(vs['ic90_sol'][1])})"
        print(f"{name:32} {s['trades']:>6} {s['gagnants_pct']:>5.0f}% {s['pnl_moyen_pct']:>6.1f}% "
              f"{fmt_sol(s['pnl_total_sol']):>10} {fmt_sol(lo) + ' à ' + fmt_sol(hi):>19} "
              f"{fmt_sol(s['moitie_1_sol']):>8} {fmt_sol(s['moitie_2_sol']):>8}  {vs_txt}")
    base = summary["règles actuelles"]
    if base.get("trades"):
        print()
        print("Sorties (règles actuelles) : " + ", ".join(f"{k} {v}" for k, v in base["sorties"].items()))
    if check:
        print()
        print(f"Contrôle du rejeu sur {check['coins']} coins vraiment achetés : rejeu {check['rejeu_moyen_pct']:+.1f} % "
              f"en moyenne, simulation réelle {check['reel_moyen_pct']:+.1f} %, même signe dans "
              f"{check['meme_signe_pct']} % des cas.")
    print()
    print(f"« {AI_WF} » : chaque jour jugé par un modèle entraîné sur les jours d'avant ; le premier jour n'est "
          "pas jugé (comparer surtout le net moyen). Sorties choisies par l'IA (rapide / standard / coureur).")
    print("Rappel : sorties sur portefeuilles (créateur, gros holder, liquidité, coin figé) non rejouées ; "
          "bougies 1 min avant le 06/12/2026 (stop jugé de façon prudente).")


if __name__ == "__main__":
    main()
