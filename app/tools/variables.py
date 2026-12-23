"""Essai de nouvelles variables pour le décideur IA, une famille à la fois (demandé le 08/12/2026).

Principe (règle du projet : pas de nouvelle règle sans preuve) : sur les coins de data/historique.jsonl qui ont les
données de la famille, le décideur est entraîné jour par jour sur les jours PRÉCÉDENTS seulement et jugé sur le jour
suivant, jamais vu — une fois avec ses variables actuelles, une fois avec les variables en plus. On compare le
résultat net rejoué (frais compris) des coins qu'il aurait achetés, sur les mêmes coins et les mêmes jours.

Familles :
  createur   historique du créateur : transactions et âge de son portefeuille, lancements récents, et ce que
             sont devenus ses coins précédents déjà connus (x2, morts) — seulement ceux finis AVANT la décision
  deroule    déroulé jusqu'à la décision : achats par tranche de 5 s, accélération, tailles d'achat, portefeuilles
             uniques par achat, flux net de SOL
  acheteurs  âge et passé des premiers acheteurs (avant la décision)
  tard       décider à 45 s, 90 s ou 3 min au lieu de 20 s
  vente      ce qui se passe après une vente du créateur, et la sortie « le créateur vend »

Utilisation : .venv\\Scripts\\python.exe tools\\variables.py [famille…]   (sans argument : toutes)
Écrit data/variables_essai.json. Verdict « prouvé » seulement avec assez de coins jugés et un gain qui tient
sur la majorité des jours et dans l'intervalle de confiance (jours tirés au hasard).
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import decider, replay  # noqa: E402
from bot.decider import _log1p  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "variables_essai.json"
MIN_TRAIN = 100          # coins d'entraînement minimum avant de juger un jour
MIN_TEST = 300           # coins jugés minimum pour un verdict
TOPS = (0.10, 0.20)      # part des coins du jour les mieux classés « achetés »
LATENCE_MIN = 2 / 60     # sortie « le créateur vend » : ~2 s après sa vente


# ---------------------------------------------------------------------------- données
def load_rows() -> list[dict]:
    rows: dict[str, dict] = {}
    try:
        with open(DATA / "historique.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                rows[r["mint"]] = r                 # une ligne par coin (la plus récente)
    except OSError:
        pass
    return sorted(rows.values(), key=lambda r: r.get("date", ""))


def load_live_rows() -> list[dict]:
    """Coins vus par le bot en direct (outcomes.jsonl) : photos à 20 s et 45 s, sans trades bruts."""
    out = []
    try:
        with open(DATA / "outcomes.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def _ts(date: str) -> float:
    return time.mktime(time.strptime(date[:19], "%Y-%m-%d %H:%M:%S"))


def nets_at(r: dict, age: int, pols: dict, costs: dict) -> dict | None:
    pts = decider.aligned_points(r, age)
    if pts is None:
        return None
    out = {}
    for name, pol in pols.items():
        s = replay.simulate(pts, pol, costs)
        if s is None:
            return None
        out[name] = s["pnl_pct"]
    return out


def dataset(rows, cfg, age: int = 20, extra=None):
    """(variables, résultats nets par sortie, dates, mints) des coins qui ont la photo à `age` et, si `extra` est
    donné, les données de la famille (extra(r, age) -> dict, ou None si absentes)."""
    pols, costs = decider.policies(cfg), replay.costs_from_cfg(cfg)
    feats, ys, dates, mints = [], [], [], []
    for r in decider.training_rows(rows):
        snap = (r.get("snapshots") or {}).get(str(age))
        if not snap:
            continue
        add = {}
        if extra is not None:
            add = extra(r, age)
            if add is None:
                continue
        y = nets_at(r, age, pols, costs)
        if y is None:
            continue
        feats.append({**snap, **add})
        ys.append(y)
        dates.append(r["date"])
        mints.append(r["mint"])
    return feats, ys, dates, mints


# ---------------------------------------------------------------------------- jugement jour par jour
def _day(d: str) -> str:
    return d[:10]


def _block6h(d: str) -> str:
    return f"{d[:10]} {int(d[11:13]) // 6 * 6:02d}h"


def judge(feats, ys, dates, features, period=_day) -> list[tuple]:
    """[(jour, espérance prévue, sortie choisie, résultat net)] sur les jours jamais vus (ou périodes : `period`)."""
    days = sorted({period(d) for d in dates})
    out = []
    for day in days[1:]:
        tr = [i for i, d in enumerate(dates) if period(d) < day]
        te = [i for i, d in enumerate(dates) if period(d) == day]
        if len(tr) < MIN_TRAIN or not te:
            continue
        models = decider.fit_all([feats[i] for i in tr], [ys[i] for i in tr], features)
        for i in te:
            name, ev, _ = decider.choose(models, feats[i])
            out.append((day, ev, name, ys[i][name]))
    return out


def _spearman(a: list[float], b: list[float]) -> float | None:
    if len(a) < 5:
        return None

    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        rk = [0.0] * len(v)
        for pos, i in enumerate(order):
            rk[i] = pos
        return rk
    ra, rb = ranks(a), ranks(b)
    ma, mb = statistics.mean(ra), statistics.mean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return round(num / den, 3) if den else None


def summary(j: list[tuple]) -> dict:
    """Résultat net des coins « achetés » : au-dessus de chaque marge, et les X % mieux classés de chaque jour."""
    out = {"coins_juges": len(j), "jours": len({d for d, *_ in j})}
    if not j:
        return out
    for m in decider.MARGINS:
        p = [y for _d, ev, _n, y in j if ev > m]
        out[f"marge {m:g}"] = {"trades": len(p), "net_moyen": round(statistics.mean(p), 2) if p else None,
                               "net_total": round(sum(p), 1)}
    by_day = defaultdict(list)
    for d, ev, _n, y in j:
        by_day[d].append((ev, y))
    for q in TOPS:
        per_day = {}
        for d, lst in by_day.items():
            lst = sorted(lst, key=lambda x: -x[0])
            k = max(1, int(round(len(lst) * q)))
            per_day[d] = [y for _ev, y in lst[:k]]
        allp = [y for v in per_day.values() for y in v]
        out[f"top {int(q * 100)} %"] = {"trades": len(allp), "net_moyen": round(statistics.mean(allp), 2),
                                        "par_jour": {d: round(statistics.mean(v), 2) for d, v in per_day.items()}}
    out["correlation_rang"] = _spearman([ev for _d, ev, _n, _y in j], [y for *_x, y in j])
    return out


def compare(base: dict, cand: dict, seed: int = 7) -> dict:
    """Gain du candidat sur les « top 20 % » : moyen, jours gagnés, intervalle de confiance à 90 % (jours tirés)."""
    if base.get("coins_juges", 0) == 0:
        return {"verdict": "pas de jour jugé (pas assez de coins d'entraînement)"}
    b, c = base["top 20 %"]["par_jour"], cand["top 20 %"]["par_jour"]
    days = sorted(set(b) & set(c))
    diffs = [c[d] - b[d] for d in days]
    rng = random.Random(seed)
    boots = sorted(statistics.mean(rng.choice(diffs) for _ in diffs) for _ in range(2000)) if diffs else [0.0]
    ci = (round(boots[int(0.05 * len(boots))], 2), round(boots[int(0.95 * len(boots)) - 1], 2))
    won = sum(x > 0 for x in diffs)
    gain10 = cand["top 10 %"]["net_moyen"] - base["top 10 %"]["net_moyen"]
    gain20 = cand["top 20 %"]["net_moyen"] - base["top 20 %"]["net_moyen"]
    out = {"gain_top10_pts": round(gain10, 2), "gain_top20_pts": round(gain20, 2), "jours_gagnes": f"{won}/{len(days)}",
           "ic90_gain_par_jour": ci,
           "correlation": [base.get("correlation_rang"), cand.get("correlation_rang")]}
    if base["coins_juges"] < MIN_TEST:
        out["verdict"] = f"pas assez de données ({base['coins_juges']} coins jugés, il en faut {MIN_TEST})"
    elif gain10 > 0 and gain20 > 0 and won > len(days) / 2 and ci[0] > 0:
        out["verdict"] = "prouvé : meilleur résultat net sur des jours jamais vus"
    else:
        out["verdict"] = "pas prouvé"
    return out


def test_family(rows, cfg, extra, new_features) -> dict:
    feats, ys, dates, _m = dataset(rows, cfg, 20, extra)
    base = summary(judge(feats, ys, dates, decider.FEATURES))
    cand = summary(judge(feats, ys, dates, decider.FEATURES + new_features))
    return {"coins": len(feats), "jours": len({d[:10] for d in dates}), "sans": base, "avec": cand,
            "comparaison": compare(base, cand), "variables": [n for n, _ in new_features]}


# ---------------------------------------------------------------------------- 1. créateur
def creator_index(rows) -> dict:
    idx = defaultdict(list)
    for r in rows:
        c = (r.get("historique") or {}).get("createur")
        if c and r.get("date"):
            idx[c].append((_ts(r["date"]) + 31 * 60, r["mint"], r.get("peak_x") or 1.0,
                           (r.get("historique") or {}).get("fin")))
    return idx


def creator_extra(idx):
    def fn(r, age):
        h = r.get("historique") or {}
        past = h.get("passe_createur")
        if past is None or "tx_avant" not in past:
            return None
        now = _ts(r["date"]) + (age - 20)
        prev = [x for x in idx.get(h.get("createur"), []) if x[0] <= now and x[1] != r["mint"]]
        launches = past.get("lancements")
        d = {"cr_tx": past.get("tx_avant"), "cr_age_h": past.get("age_h"),
             "cr_lancements": len(launches) if launches is not None else None,
             "cr_dernier_h": min((x[0] for x in launches), default=None) if launches else None,
             "cr_connus": len(prev)}
        if prev:
            d["cr_x2"] = sum(p >= 2 for _t, _m, p, _f in prev) / len(prev)
            d["cr_morts"] = sum(f == "mort" for *_x, f in prev) / len(prev)
        return d
    return fn


CREATOR_FEATURES = [
    ("créateur : transactions avant", lambda f: _log1p(f.get("cr_tx"))),
    ("créateur : âge du portefeuille (h)", lambda f: _log1p(f.get("cr_age_h"))),
    ("créateur : lancements récents", lambda f: _log1p(f.get("cr_lancements"))),
    ("créateur : heures depuis son dernier lancement", lambda f: _log1p(f.get("cr_dernier_h"))),
    ("créateur : coins précédents connus", lambda f: _log1p(f.get("cr_connus"))),
    ("créateur : part de ses coins à x2", lambda f: f.get("cr_x2")),
    ("créateur : part de ses coins morts", lambda f: f.get("cr_morts")),
]


# ---------------------------------------------------------------------------- 2. déroulé
def deroule_extra(r, age):
    b = r.get("brut")
    if not b or b.get("age_fin", 0) < age:
        return None
    tr = [t for t in b["trades"] if t[0] <= age]
    buys = [t for t in tr if t[2] == 1]
    sells = [t for t in tr if t[2] == -1]
    n_b = max(1, int(math.ceil(age / 5)))
    per = [0] * n_b
    for t in buys:
        per[min(n_b - 1, max(0, int(t[0] // 5)))] += 1
    half = n_b // 2
    sizes = sorted((t[3] for t in buys), reverse=True)
    vol = sum(sizes)
    return {"dr_accel": math.log((sum(per[half:]) + 1) / (sum(per[:half]) + 1)),
            "dr_dernier_5s": per[-1],
            "dr_achat_median": statistics.median(sizes) if sizes else 0.0,
            "dr_plus_gros_achat": sizes[0] if sizes else 0.0,
            "dr_part_3_gros": sum(sizes[:3]) / vol if vol > 0 else None,
            "dr_uniques_par_achat": len({t[1] for t in buys}) / len(buys) if buys else None,
            "dr_flux_net": sum(t[3] for t in buys) - sum(t[3] for t in sells),
            "dr_tranches_actives": sum(1 for x in per if x) / n_b}


def _signed_log(v):
    return None if v is None else math.copysign(math.log1p(abs(v)), v)


DEROULE_FEATURES = [
    ("déroulé : accélération des achats", lambda f: f.get("dr_accel")),
    ("déroulé : achats des 5 dernières s", lambda f: _log1p(f.get("dr_dernier_5s"))),
    ("déroulé : achat médian (SOL)", lambda f: _log1p(f.get("dr_achat_median"))),
    ("déroulé : plus gros achat (SOL)", lambda f: _log1p(f.get("dr_plus_gros_achat"))),
    ("déroulé : part des 3 plus gros achats", lambda f: f.get("dr_part_3_gros")),
    ("déroulé : portefeuilles uniques par achat", lambda f: f.get("dr_uniques_par_achat")),
    ("déroulé : flux net de SOL", lambda f: _signed_log(f.get("dr_flux_net"))),
    ("déroulé : tranches de 5 s actives", lambda f: f.get("dr_tranches_actives")),
]


# ---------------------------------------------------------------------------- 3. premiers acheteurs
def acheteurs_extra(r, age):
    b = r.get("brut") or {}
    fb = b.get("premiers_acheteurs")
    if fb is None:
        return None
    seen = [x for x in fb if x[1] <= age]
    if not seen:
        return {"ac_n": 0}
    n = [x[2] for x in seen]
    ages = [x[3] for x in seen if x[3] is not None]
    return {"ac_n": len(seen), "ac_neufs": sum(v <= 5 for v in n) / len(n), "ac_bots": sum(v >= 1000 for v in n) / len(n),
            "ac_tx_median": statistics.median(n), "ac_age_median_h": statistics.median(ages) if ages else None,
            "ac_moins_1h": sum(a < 1 for a in ages) / len(seen)}


ACHETEURS_FEATURES = [
    ("acheteurs : vérifiés", lambda f: _log1p(f.get("ac_n"))),
    ("acheteurs : part de portefeuilles neufs", lambda f: f.get("ac_neufs")),
    ("acheteurs : part de très actifs (≥ 1 000 tx)", lambda f: f.get("ac_bots")),
    ("acheteurs : transactions (médiane)", lambda f: _log1p(f.get("ac_tx_median"))),
    ("acheteurs : âge du portefeuille (h, médiane)", lambda f: _log1p(f.get("ac_age_median_h"))),
    ("acheteurs : part créés il y a < 1 h", lambda f: f.get("ac_moins_1h")),
]


# ---------------------------------------------------------------------------- 4. décision plus tardive
def test_late(rows, cfg, live_rows=None) -> dict:
    out = {}
    if live_rows:
        # 45 s : le bot en direct prend aussi cette photo depuis le 06/12 → beaucoup plus de coins (défauts d'avant le
        # 08/12 compris, mais les mêmes à 20 s et à 45 s : la comparaison reste juste)
        hist = {r["mint"] for r in rows}
        r45 = _late_one(rows + [r for r in live_rows if r["mint"] not in hist], cfg, 45)
        out["45 s (direct + historique)"] = r45
    for age in (45, 90, 180):
        out[f"{age} s"] = _late_one(rows, cfg, age)
    return out


def _late_one(rows, cfg, age: int) -> dict:
    if True:
        f_a, y_a, d_a, m_a = dataset(rows, cfg, age)
        keep = set(m_a)
        f20, y20, d20, m20 = dataset([r for r in rows if r["mint"] in keep], cfg, 20)
        common = set(m20) & keep
        sel_a = [i for i, m in enumerate(m_a) if m in common]
        sel20 = [i for i, m in enumerate(m20) if m in common]
        s_a = summary(judge([f_a[i] for i in sel_a], [y_a[i] for i in sel_a], [d_a[i] for i in sel_a], decider.FEATURES))
        s20 = summary(judge([f20[i] for i in sel20], [y20[i] for i in sel20], [d20[i] for i in sel20], decider.FEATURES))
        return {"coins": len(common), "a_20_s": s20, f"a_{age}_s": s_a, "comparaison": compare(s20, s_a)}


LATE_AGES = (90, 180)


def test_late_full(rows, live_rows, cfg, ages=LATE_AGES) -> dict:
    """Point 5 : acheter à 20 s, 90 s ou 3 min ? Mêmes coins (ceux qui ont les deux photos), décideur appris sur les
    jours d'avant à chaque âge, jugé sur le jour suivant jamais vu, résultat net ; direct et historique séparés."""
    used, src = union_rows(rows, live_rows)
    out = {}
    for age in ages:
        f_a, y_a, d_a, m_a = dataset(used, cfg, age)
        keep = set(m_a)
        f20, y20, d20, m20 = dataset([r for r in used if r["mint"] in keep], cfg, 20)
        common = set(m20) & keep
        ia = [i for i, m in enumerate(m_a) if m in common]
        i20 = [i for i, m in enumerate(m20) if m in common]
        ja = judge_full([f_a[i] for i in ia], [y_a[i] for i in ia], [d_a[i] for i in ia], decider.FEATURES)
        j20 = judge_full([f20[i] for i in i20], [y20[i] for i in i20], [d20[i] for i in i20], decider.FEATURES)
        ma, m2 = [m_a[i] for i in ia], [m20[i] for i in i20]
        res = {"coins": len(common), "par_source": dict(Counter(src[m] for m in common))}
        for s in SOURCES:
            sa = [t[:4] for t in ja if s == "tous" or src[ma[t[4]]] == s]
            s2 = [t[:4] for t in j20 if s == "tous" or src[m2[t[4]]] == s]
            a, b = summary(s2), summary(sa)
            res[s] = {"coins_juges": b.get("coins_juges", 0), "jours": b.get("jours", 0), "a_20_s": a,
                      f"a_{age}_s": b, "comparaison": compare(a, b) if a.get("coins_juges") else {}}
        out[f"{age} s"] = res
    return out


def show_late_full(out: dict):
    for age, r in out.items():
        print(f"\n== acheter à {age} plutôt qu'à 20 s : {r['coins']} coins avec les deux photos "
              f"({', '.join(f'{k} {v}' for k, v in r['par_source'].items())})")
        for s in SOURCES:
            v = r[s]
            if not v["coins_juges"]:
                print(f"  {s:10s} : pas de jour jugé")
                continue
            a, b, c = v["a_20_s"], v[f"a_{age.split()[0]}_s"], v["comparaison"]
            print(f"  {s:10s} : {v['coins_juges']} coins jugés sur {v['jours']} jours — top 20 % : 20 s "
                  f"{a['top 20 %']['net_moyen']:+.2f} % → {age} {b['top 20 %']['net_moyen']:+.2f} % ; top 10 % : "
                  f"{a['top 10 %']['net_moyen']:+.2f} % → {b['top 10 %']['net_moyen']:+.2f} % ; jours gagnés "
                  f"{c.get('jours_gagnes')}, IC 90 % {c.get('ic90_gain_par_jour')} → {c.get('verdict')}")


# ---------------------------------------------------------------------------- 5. après une vente du créateur
def _cut(pts: list, t: float) -> list:
    """Trajectoire arrêtée à `t` (minutes) : sortie au dernier prix connu."""
    out = [p for p in pts if p[0] < t]
    last = out[-1][3] if out else 1.0
    return out + [(t, last, last, last)]


def test_vente(rows, cfg) -> dict:
    pols, costs = decider.policies(cfg), replay.costs_from_cfg(cfg)
    pols = {"règles du profil": replay.policy_from_cfg(cfg), **{f"IA {k}": v for k, v in pols.items()}}
    after = defaultdict(list)
    cases = []
    for r in decider.training_rows(rows):
        sells = (r.get("historique") or {}).get("ventes_createur")
        if sells is None or "brut" not in r and (r.get("historique") or {}).get("version", 0) < 2:
            continue
        pts = decider.aligned_points(r)
        if pts is None:
            continue
        dev_tok = ((r.get("snapshots") or {}).get("20") or {}).get("dev_pct", 0) / 100 * 1e9
        cum, events = 0.0, []
        for v in sells:
            cum += v.get("tokens") or 0
            own = cum / dev_tok * 100 if dev_tok > 0 else 100.0
            events.append((v["apres_s"] / 60, own, cum / 1e9 * 100))
            if v["apres_s"] > 0:
                big = "toute sa part" if own >= 95 else ("≥ 30 % de sa part" if own >= 30 else "< 30 % de sa part")
                for m in (1, 5, 15):
                    if v.get(f"prix_{m}min") is not None:
                        after[(big, m)].append(v[f"prix_{m}min"])
        cases.append((r["date"], pts, events))
    stats = {}
    for (big, m), xs in sorted(after.items()):
        stats.setdefault(big, {})[f"{m} min après"] = {
            "ventes": len(xs), "prix_median_x": round(statistics.median(xs), 3),
            "part_sous_0.8": round(sum(x < 0.8 for x in xs) / len(xs) * 100, 1)}
    rules = {"sans sortie créateur": None, "dès sa 1re vente": (0.0, 0.0), "≥ 10 % de sa part": (10.0, 0.0),
             "≥ 30 % et ≥ 3 % de l'offre (profil claude)": (30.0, 3.0), "≥ 50 % de sa part": (50.0, 0.0),
             "toute sa part": (95.0, 0.0)}
    days = sorted({d[:10] for d, *_ in cases})
    first = set(days[: len(days) // 2])
    res = {}
    for rname, rule in rules.items():
        per = {}
        for pname, pol in pols.items():
            part = {"choix": [], "valid": []}
            for d, pts, events in cases:
                p = pts
                if rule is not None:
                    hit = next((t for t, own, sup in events if t > 0 and own >= rule[0] and sup >= rule[1]), None)
                    if hit is not None:
                        p = _cut(pts, hit + LATENCE_MIN)
                s = replay.simulate(p, pol, costs)
                if s is not None:
                    part["choix" if d[:10] in first else "valid"].append(s["pnl_pct"])
            per[pname] = {k: {"coins": len(v), "net_moyen": round(statistics.mean(v), 2) if v else None}
                          for k, v in part.items()}
        res[rname] = per
    best = {}
    for pname in pols:
        cands = [(res[r][pname]["choix"]["net_moyen"], r) for r in rules if res[r][pname]["choix"]["net_moyen"] is not None]
        if cands:
            _v, r = max(cands)
            best[pname] = {"choisie_sur_jours_1": r, "jours_2_nets": res[r][pname]["valid"]["net_moyen"],
                           "jours_2_sans_sortie": res["sans sortie créateur"][pname]["valid"]["net_moyen"],
                           "jours_2_profil": res["≥ 30 % et ≥ 3 % de l'offre (profil claude)"][pname]["valid"]["net_moyen"]}
    n_valid = sum(1 for d, *_ in cases if d[:10] not in first)
    return {"coins": len(cases), "jours": len(days), "prix_apres_vente": stats, "regles": res, "validation": best,
            "verdict": (f"pas assez de données ({n_valid} coins de validation, il en faut {MIN_TEST})"
                        if n_valid < MIN_TEST else "voir validation")}


# ---------------------------------------------------------------------------- rapport
# ---------------------------------------------------------------------------- 6. portefeuilles neufs (20 premiers)
def neufs_data(rows, live_rows):
    """Coins avec premiers acheteurs connus et leurs mesures « neufs » : celles de la photo (direct depuis 2026.12.08-2,
    historique version ≥ 4), sinon le rattrapage de tools/neufs.py. -> (lignes, {mint: (source, {âge: mesures})})."""
    import neufs as NF
    from bot import fresh
    state = json.loads(NF.OUT.read_text(encoding="utf-8")) if NF.OUT.exists() else {}
    used, by = [], {}
    for src, r, p in NF.plans(rows, live_rows):
        m = NF.measures(state, src, p)
        for a in ("20", "45"):
            snap = (r.get("snapshots") or {}).get(a) or {}
            if snap.get("neufs_verifies") is not None:
                m[a] = {k: snap.get(k) for k in fresh.KEYS}
        used.append(r)
        by[r["mint"]] = (src, m)
    return used, by


def test_neufs(rows, cfg, live_rows) -> dict:
    used, by = neufs_data(rows, live_rows)

    def extra(r, age):
        m = by.get(r["mint"], (None, {}))[1].get(str(age))
        return dict(m) if m is not None else None
    out = {}
    for age in (20, 45):
        feats, ys, dates, mints = dataset(used, cfg, age, extra)
        base = summary(judge(feats, ys, dates, decider.FEATURES))
        cand = summary(judge(feats, ys, dates, decider.FEATURES + decider.FRESH_FEATURES))
        srcs = Counter(by[m][0] for m in mints)
        cov = [f["neufs_verifies"] / f["neufs_acheteurs"] for f in feats if f.get("neufs_acheteurs")]
        # description : résultat net moyen (sortie standard, tous les coins) selon la part de neufs
        groups = defaultdict(list)
        for f, y in zip(feats, ys):
            v = f.get("neufs_part_acheteurs")
            g = ("non vérifié" if v is None else "0 %" if v == 0 else "1-19 %" if v < 20 else "20-49 %" if v < 50
                 else "≥ 50 %")
            groups[g].append(y["standard"])
        out[f"{age} s"] = {
            "coins": len(feats), "jours": len({d[:10] for d in dates}),
            "par_jour": dict(sorted(Counter(d[:10] for d in dates).items())), "sources": dict(srcs),
            "verification_moyenne_pct": round(statistics.mean(cov) * 100, 1) if cov else None,
            "net_standard_par_part_de_neufs": {g: {"coins": len(v), "net_moyen": round(statistics.mean(v), 2)}
                                               for g, v in sorted(groups.items())},
            "sans": base, "avec": cand, "comparaison": compare(base, cand),
            "variables": [n for n, _ in decider.FRESH_FEATURES]}
        # contrôle (pas le critère) : mêmes règles, par périodes de 6 h jamais vues — 2 jours jugés seulement
        b6 = summary(judge(feats, ys, dates, decider.FEATURES, _block6h))
        c6 = summary(judge(feats, ys, dates, decider.FEATURES + decider.FRESH_FEATURES, _block6h))
        out[f"{age} s"]["controle_6h"] = {"sans": b6, "avec": c6, "comparaison": compare(b6, c6)}
    return out


# ---------------------------------------------------------------------------- étape 3b : une variable à la fois
SOURCES = ("direct", "historique", "tous")


def judge_full(feats, ys, dates, features, period=_day) -> list[tuple]:
    """Comme judge, avec l'index du coin : [(jour, espérance, sortie, net, i)]."""
    days = sorted({period(d) for d in dates})
    out = []
    for day in days[1:]:
        tr = [i for i, d in enumerate(dates) if period(d) < day]
        te = [i for i, d in enumerate(dates) if period(d) == day]
        if len(tr) < MIN_TRAIN or not te:
            continue
        models = decider.fit_all([feats[i] for i in tr], [ys[i] for i in tr], features)
        for i in te:
            name, ev, _ = decider.choose(models, feats[i])
            out.append((day, ev, name, ys[i][name], i))
    return out


def union_rows(rows, live_rows) -> tuple[list, dict]:
    """Historique (prime sur un même coin) + direct ; -> (lignes, {mint: source})."""
    src = {r["mint"]: "historique" for r in rows}
    used = list(rows) + [r for r in live_rows if r["mint"] not in src]
    for r in used:
        src.setdefault(r["mint"], "direct")
    return used, src


def test_singles(used, src, cfg, extra, variables, age: int = 20) -> dict:
    """Chaque variable ajoutée SEULE au décideur actuel ; jugé sur le jour suivant jamais vu, résultat net,
    direct et historique séparés (entraînement sur les deux)."""
    feats, ys, dates, mints = dataset(used, cfg, age, extra)

    def split(j):
        out = {s: [t[:4] for t in j if src[mints[t[4]]] == s] for s in SOURCES[:2]}
        out["tous"] = [t[:4] for t in j]
        return out
    base_j = judge_full(feats, ys, dates, decider.FEATURES)
    base = {s: summary(v) for s, v in split(base_j).items()}
    base6 = summary([t[:4] for t in judge_full(feats, ys, dates, decider.FEATURES, _block6h)])
    res = {"coins": len(feats), "par_source": dict(Counter(src[m] for m in mints)),
           "jours_juges": {s: base[s].get("jours") for s in SOURCES}, "sans": base, "variables": {}}
    for name, fn in variables:
        vals = []
        for f in feats:
            try:
                vals.append(fn(f))
            except Exception:
                vals.append(None)
        filled = [v for v in vals if v is not None]
        cand_j = judge_full(feats, ys, dates, decider.FEATURES + [(name, fn)])
        cand = {s: summary(v) for s, v in split(cand_j).items()}
        c6 = summary([t[:4] for t in judge_full(feats, ys, dates, decider.FEATURES + [(name, fn)], _block6h)])
        res["variables"][name] = {
            "renseignee": len(filled), "non_nulle": sum(1 for v in filled if v),
            **{s: {"juges": base[s].get("coins_juges", 0), "comparaison": compare(base[s], cand[s])} for s in SOURCES},
            "controle_6h": compare(base6, c6)}
    return res


def creator_single_extra():
    import createurs as T
    cr, coins = T.load(), T.known_coins()
    idx = T.build_index(cr, coins)

    def fn(r, age):
        m = r["mint"]
        created = coins.get(m)
        if created is None:
            return None
        return idx.features(cr.get(m), m, created, created + 1.0 + age)
    return fn


CREATOR_SINGLE = [
    ("créateur : coins lancés (7 j)", lambda f: _log1p(f.get("createur_lances_7j"))),
    ("créateur : coins lancés (30 j)", lambda f: _log1p(f.get("createur_lances_30j"))),
    ("créateur : coins morts vite", lambda f: _log1p(f.get("createur_morts"))),
    ("créateur : coins x2 ou migrés", lambda f: _log1p(f.get("createur_x2_ou_migres"))),
]


def tweet_repeat_extra():
    """Répétition du tweet (bot/tweets.py) pour les coins vus en direct, recalculée comme au moment de la décision
    (coins créés avant, issues connues avant la décision) à partir du lien X des décisions passées."""
    from bot import tweets as TW
    idx = TW.build_index(DATA)
    meta: dict[str, tuple] = {}
    try:
        with open(DATA / "decisions.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                    if d["mint"] in meta:
                        continue
                    link = d.get("x_link") or (d.get("details") or {}).get("Lien X") or ""
                    meta[d["mint"]] = (_ts(d["date"]) - float(d.get("age") or 0), TW.parse_link(link),
                                       d.get("name") or "", d.get("symbol") or "")
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass

    def fn(r, age):
        if "tw_type" in ((r.get("snapshots") or {}).get(str(age)) or {}):
            return {}                                     # mesuré en direct (2026.12.23-2) : on le garde
        m = meta.get(r["mint"])
        if m is None:
            return None
        created, info, name, sym = m
        tt = TW.tweet_time((info or {}).get("id")) if (info or {}).get("type") == "tweet" else None
        return {"tw_type": (info or {}).get("type", "aucun"),
                **({"tw_age_min": round((created - tt) / 60, 1)} if tt else {}),
                **idx.features(r["mint"], created, created + 1.0 + age, info, name, sym)}
    return fn


def tweet_read_extra(r, age):
    """Variables lues chez FxTwitter : présentes dans la photo du coin depuis 2026.12.23-2."""
    snap = (r.get("snapshots") or {}).get(str(age)) or {}
    return {} if "tw_type" in snap else None


def neufs_single_extra(rows, live_rows):
    _used, by = neufs_data(rows, live_rows)

    def fn(r, age):
        m = by.get(r["mint"], (None, {}))[1].get(str(age))
        return dict(m) if m is not None else None
    return fn


def show_singles(title: str, r: dict) -> list[dict]:
    print(f"\n== {title} : {r['coins']} coins ({r['par_source']}), jours jugés {r['jours_juges']}")
    b = r["sans"]
    for s in SOURCES:
        if b[s].get("coins_juges"):
            print(f"  sans variable, {s} : {b[s]['coins_juges']} coins jugés · top 10 % {b[s]['top 10 %']['net_moyen']:+.1f} % · "
                  f"top 20 % {b[s]['top 20 %']['net_moyen']:+.1f} %")
    lines = []
    for name, v in r["variables"].items():
        print(f"  {name} (renseignée {v['renseignee']}, non nulle {v['non_nulle']})")
        for s in SOURCES:
            c = v[s]["comparaison"]
            print(f"    {s:10} : top 10 % {c.get('gain_top10_pts')} pts · top 20 % {c.get('gain_top20_pts')} pts · "
                  f"jours gagnés {c.get('jours_gagnes')} · IC 90 % {c.get('ic90_gain_par_jour')} → {c.get('verdict')}")
        c6 = v["controle_6h"]
        print(f"    contrôle 6 h : top 20 % {c6.get('gain_top20_pts')} pts · périodes gagnées {c6.get('jours_gagnes')}")
        lines.append({"variable": name, **{s: v[s]["comparaison"] for s in SOURCES}})
    return lines


def show(name: str, r: dict):
    c = r.get("comparaison", {})
    print(f"\n== {name} : {r.get('coins')} coins sur {r.get('jours')} jours")
    for side in ("sans", "avec"):
        s = r.get(side) or {}
        if s.get("coins_juges"):
            print(f"  {side:4} variables : {s['coins_juges']} coins jugés · top 10 % {s['top 10 %']['net_moyen']:+.1f} % · "
                  f"top 20 % {s['top 20 %']['net_moyen']:+.1f} % · corrélation {s.get('correlation_rang')}")
    print(f"  → {c.get('verdict')}  (gain top 10 % : {c.get('gain_top10_pts')} pts, top 20 % : {c.get('gain_top20_pts')} pts, "
          f"jours gagnés {c.get('jours_gagnes')}, IC 90 % {c.get('ic90_gain_par_jour')})")


def main():
    ap = argparse.ArgumentParser(description="Essai de nouvelles variables pour le décideur IA")
    ap.add_argument("familles", nargs="*", default=["createur", "deroule", "acheteurs", "tard", "vente", "neufs"])
    ap.add_argument("--profil", default="claude")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    import historique as H
    cfg, prof = H.load_profile(args.profil)
    rows = load_rows()
    v3 = sum(1 for r in rows if "brut" in r)
    print(f"Historique : {len(rows)} coins, dont {v3} avec trades bruts (version 3). Profil « {prof} ».")
    report = {"date": time.strftime("%Y-%m-%d %H:%M"), "coins": len(rows), "coins_v3": v3}
    for fam in args.familles:
        if fam == "createur":            # étape 3b, point 2 : coins connus (direct + historique), créateur lu sur la courbe
            used, src = union_rows(rows, load_live_rows())
            report[fam] = test_singles(used, src, cfg, creator_single_extra(), CREATOR_SINGLE)
            show_singles("Point 2. historique du créateur (une variable à la fois)", report[fam])
        elif fam == "createur_chaine":   # 2026.12.08-1 : passé lu sur la blockchain (lignes d'historique groupées)
            report[fam] = test_family(rows, cfg, creator_extra(creator_index(rows)), CREATOR_FEATURES)
            show("1. créateur (blockchain)", report[fam])
        elif fam == "neufs_seules":      # étape 3b, point 3 : une variable à la fois
            live = load_live_rows()
            used, _by = neufs_data(rows, live)
            _u, src = union_rows(rows, live)
            report[fam] = test_singles(used, src, cfg, neufs_single_extra(rows, live), decider.FRESH_FEATURES)
            show_singles("Point 3. portefeuilles neufs (une variable à la fois)", report[fam])
        elif fam in ("tweet_repetition", "tweet"):   # 2026.12.23-2 : tweet rattaché au coin (bot/tweets.py)
            used, src = union_rows(rows, load_live_rows())
            if fam == "tweet_repetition":
                report[fam] = test_singles(used, src, cfg, tweet_repeat_extra(), decider.TWEET_REPEAT_FEATURES)
                show_singles("Tweet : répétition (une variable à la fois)", report[fam])
            else:
                report[fam] = test_singles(used, src, cfg, tweet_read_extra, decider.TWEET_READ_FEATURES)
                show_singles("Tweet : lecture FxTwitter (une variable à la fois)", report[fam])
        elif fam == "deroule":
            report[fam] = test_family(rows, cfg, deroule_extra, DEROULE_FEATURES)
            show("2. déroulé jusqu'à la décision", report[fam])
        elif fam == "acheteurs":
            report[fam] = test_family(rows, cfg, acheteurs_extra, ACHETEURS_FEATURES)
            show("3. premiers acheteurs", report[fam])
        elif fam == "tard":
            report[fam] = test_late(rows, cfg, load_live_rows())
            for age, r in report[fam].items():
                show(f"4. décider à {age} (comparé à 20 s, mêmes coins)",
                     {"coins": r["coins"], "jours": r["a_20_s"].get("jours"), "sans": r["a_20_s"],
                      "avec": r[f"a_{age.split()[0]}_s"], "comparaison": r["comparaison"]})
        elif fam == "achat_tardif":
            report[fam] = test_late_full(rows, load_live_rows(), cfg)
            show_late_full(report[fam])
        elif fam == "neufs":
            report[fam] = test_neufs(rows, cfg, load_live_rows())
            for age, r in report[fam].items():
                show(f"6. portefeuilles neufs parmi les 20 premiers acheteurs, décision à {age}", r)
                print(f"  sources : {r['sources']} · jours : {r['par_jour']} · premiers acheteurs vérifiés : "
                      f"{r['verification_moyenne_pct']} %")
                c6 = r["controle_6h"]
                print(f"  contrôle par périodes de 6 h : {c6['comparaison'].get('verdict')} (gain top 10 % : "
                      f"{c6['comparaison'].get('gain_top10_pts')} pts, top 20 % : {c6['comparaison'].get('gain_top20_pts')} "
                      f"pts, périodes gagnées {c6['comparaison'].get('jours_gagnes')}, IC 90 % "
                      f"{c6['comparaison'].get('ic90_gain_par_jour')})")
                print("  net moyen (sortie standard) selon la part de neufs : " + " · ".join(
                    f"{g} : {v['net_moyen']:+.1f} % ({v['coins']})" for g, v in r["net_standard_par_part_de_neufs"].items()))
        elif fam == "vente":
            report[fam] = r = test_vente(rows, cfg)
            print(f"\n== 5. après une vente du créateur : {r['coins']} coins sur {r['jours']} jours — {r['verdict']}")
            for big, d in r["prix_apres_vente"].items():
                print("  " + big + " : " + " · ".join(f"{k} x{v['prix_median_x']} ({v['ventes']} ventes, "
                                                    f"{v['part_sous_0.8']} % sous x0,8)" for k, v in d.items()))
            for pname, v in r["validation"].items():
                print(f"  {pname} : règle choisie sur la 1re moitié des jours « {v['choisie_sur_jours_1']} » → 2e moitié "
                      f"{v['jours_2_nets']} % (sans sortie : {v['jours_2_sans_sortie']} %, règle actuelle : {v['jours_2_profil']} %)")
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nDétail : {OUT}")


if __name__ == "__main__":
    main()
