"""Rejeu des règles de sortie sur la trajectoire d'un coin, avec les frais : le « résultat net ».

Pourquoi : le « gagnant » du suivi après coup (x1,5 touché avant le stop) ignore les frais, le glissement et
ce que font vraiment les règles de sortie (revente de la mise, paliers, trailing…). Ici, on rejoue ce que le bot
aurait fait s'il avait acheté le coin au moment de sa décision, et on calcule son P&L net en %.

Trajectoire : liste de points [minutes après la décision, haut, bas, clôture], en multiple du prix de décision.
- bougies 1 min (GeckoTerminal) : `path` des résultats ;
- points fins toutes les ~5 s (lus sur la bonding curve par le bot) : `fine_path`, [secondes, x].
Quand les deux existent, les points fins sont utilisés sur leur durée, puis les bougies.

Hypothèses prudentes (à garder en tête en lisant les résultats) :
- dans une même bougie, si le stop et l'objectif sont tous les deux touchés, on suppose le stop d'abord ;
- un stop est exécuté STOP_SLIP_PCT sous son niveau (le 30/11, les stops à x0,65 partaient à x0,43–0,62) ;
  si la bougie clôture à moins de la moitié du niveau, on suppose une chute d'un coup (rug) : vente à la clôture ;
- le trailing se juge avec le plus haut des bougies PRÉCÉDENTES (on ne sait pas si le bas est venu avant le haut) ;
- les sorties qui dépendent des portefeuilles (créateur qui vend, gros holder, liquidité, coin figé) ne peuvent pas
  être rejouées sur un prix : elles sont ignorées ; « ne décolle pas » et « durée max » le sont.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict

STOP_SLIP_PCT = 10.0        # exécution d'un stop sous son niveau (estimation, voir ci-dessus)
TP_MARGIN = 1.03            # mode « mise » : on revend la mise + 3 % (comme le bot)
# Impact d'un ordre sur la bonding curve (prix moyen payé / prix affiché), par SOL et par côté. Mesuré le 08/12 sur
# 258 coins (tools/glissement.py) : vers 20 s, 0,1 SOL → +0,29 %, 0,2 → +0,58 %, 0,5 → +1,45 %. La courbe s'approfondit
# quand le coin monte : à la vente, l'impact est plutôt plus faible (estimation prudente).
CURVE_IMPACT_PCT_PER_SOL = 2.9
# Délai entre le moment où une sortie se déclenche et celui où la vente arrive dans un bloc (23/12/2026) : lecture du
# prix au plus toutes les secondes (≈ 0,5 s en moyenne) + transaction ≈ 1,5 s (comme PAPER_SALE_DELAY_SEC du moteur).
# Sur les points fins (~5 s), la vente se fait au prix interpolé EXEC_LATENCY_SEC plus tard : si le prix continue de
# chuter (ou retombe juste après un pic), la vente en tient compte, comme une vraie transaction.
EXEC_LATENCY_SEC = 2.0


# ---------------------------------------------------------------------------- règles et coûts
def policy_from_cfg(cfg, snipe: bool = False) -> dict:
    x = cfg.exit
    levels = []
    for v in x.ladder_levels or []:
        try:
            f = float(str(v).replace(",", ".").lower().lstrip("x"))
        except ValueError:
            continue
        if f > 1:
            levels.append(f)
    return {
        "tp": x.take_profit_multiple, "tp_mode": x.take_profit_mode, "tp_sell_pct": x.take_profit_sell_pct,
        "stop_pct": x.stop_loss_pct, "trailing_pct": x.trailing_stop_pct,
        "tight_after_x": x.trailing_tight_after_x, "tight_pct": x.trailing_tight_pct,
        "ladder": sorted(set(levels)), "ladder_pct": x.ladder_sell_pct,
        "no_takeoff_min": (cfg.snipe.no_takeoff_minutes if snipe else x.no_takeoff_minutes) if x.no_takeoff_exit else None,
        "no_takeoff_x": x.no_takeoff_min_multiple, "max_hold_min": x.max_hold_minutes or None,
    }


def costs_from_cfg(cfg, migrated: bool = False, snipe: bool = False, size_sol: float | None = None) -> dict:
    """Coûts d'un aller-retour comme les simule le bot : frais en %, impact de l'ordre sur la courbe (selon la mise),
    marge de glissement (`paper.extra_slippage_pct` : latence, ordre des transactions), frais fixes par transaction.
    `size_sol` : autre mise que celle du profil (étude des mises)."""
    from .executors import AMM_FEE_PCT
    e = cfg.execution
    fee = AMM_FEE_PCT if migrated else e.pump_fee_pct + e.router_fee_pct
    slip = cfg.paper.extra_slippage_pct
    size = size_sol if size_sol is not None else (
        cfg.position.trade_size_sol * (cfg.position.migrated_size_pct / 100 if migrated else 1))
    impact = 0.0 if migrated else size * CURVE_IMPACT_PCT_PER_SOL      # pool migré : profond, impact négligé
    buy = fee + slip + impact + (cfg.snipe.paper_latency_pct if snipe and not migrated else 0.0)
    return {"buy_pct": round(buy, 3), "sell_pct": round(fee + slip + impact, 3), "impact_pct": round(impact, 3),
            "fixed_sol": cfg.fee_per_tx_sol, "rent_sol": e.token_account_rent_sol, "size_sol": round(max(size, 1e-6), 6)}


# ---------------------------------------------------------------------------- trajectoire
def merge_paths(path: list | None, fine: list | None) -> list:
    """Points fins ([s, x]) puis bougies minute ([min, haut, bas, clôture]) au-delà de leur durée."""
    out = []
    end = -1e9
    for p in fine or []:
        try:
            t, v = float(p[0]) / 60, float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if v > 0:
            out.append((t, v, v, v))
            end = max(end, t)
    for c in path or []:
        try:
            t, hi, lo, cl = (float(c[0]), float(c[1]), float(c[2]), float(c[3]))
        except (TypeError, ValueError, IndexError):
            continue
        if t > end and hi > 0 and lo > 0:
            out.append((t, hi, lo, cl))
    out.sort(key=lambda p: p[0])
    return out


def simulate(points: list, policy: dict, costs: dict) -> dict | None:
    """Rejoue les sorties. points : [(minutes, haut, bas, clôture)] en x du prix d'achat. None si pas de données."""
    if not points:
        return None
    size, fixed = costs["size_sol"], costs["fixed_sol"]
    buy_k, sell_k = 1 - costs["buy_pct"] / 100, 1 - costs["sell_pct"] / 100
    cost = size + fixed + costs.get("rent_sol", 0.0)     # loyer du compte de tokens : perdu tant qu'on ne le ferme pas
    tokens = size * buy_k                   # en « unités de prix d'achat » : valeur brute = tokens × x
    received = 0.0
    tp_done, ladder_done = False, 0
    peak_px = 1.0                           # plus haut du prix depuis l'achat (bougies précédentes)
    stop_x = 1 - policy["stop_pct"] / 100
    ladder = list(policy.get("ladder") or [])
    sells = []

    def _do_sell(frac: float, px: float, why: str, t: float):
        nonlocal tokens, received
        q = tokens * min(max(frac, 0.0), 1.0)
        if q <= 0:
            return
        received += q * px * sell_k - fixed
        tokens -= q
        sells.append((round(t, 2), why, round(px, 4)))

    def value(px: float) -> float:
        return tokens * px * sell_k

    exit_t, exit_kind = None, None
    for i, (t, hi, lo, cl) in enumerate(points):
        if t < 0:                       # bougie de la décision : seule la clôture compte
            hi = lo = cl
        drift = _latency_drift(points, i)

        def sell(frac: float, px: float, why: str, t: float, _d=drift):
            _do_sell(frac, max(px + _d, 1e-9), why, t)
        # 1. stop (avant l'objectif uniquement, comme le bot)
        if not tp_done and lo <= stop_x:
            # point fin : prix réellement lu (déjà sous le stop) puis la latence ; bougie : glissement estimé
            px = cl if hi == lo else _fill(stop_x * (1 - STOP_SLIP_PCT / 100), hi, lo, cl)
            sell(1.0, px, "stop", t)
            exit_t, exit_kind = t, "stop"
            break
        # 2. trailing après l'objectif (plus haut des bougies précédentes)
        if tp_done:
            trail = policy["trailing_pct"]
            if policy.get("tight_after_x") and peak_px >= policy["tight_after_x"]:
                trail = min(trail, policy["tight_pct"])
            floor = peak_px * (1 - trail / 100)
            if lo <= floor:
                sell(1.0, _fill(floor, hi, lo, cl), "trailing", t)
                exit_t, exit_kind = t, "trailing"
                break
        # 3. objectif
        if not tp_done and hi >= policy["tp"]:
            px = policy["tp"]
            if policy["tp_mode"] == "tout":
                sell(1.0, px, "objectif", t)
                exit_t, exit_kind = t, "objectif"
                break
            if policy["tp_mode"] == "pourcentage":
                frac = policy["tp_sell_pct"] / 100
            else:
                v = value(px)
                frac = min(1.0, (size * TP_MARGIN + fixed) / v) if v > 0 else 1.0
            sell(frac, px, "objectif", t)
            tp_done = True
            if tokens <= 1e-12:
                exit_t, exit_kind = t, "objectif"
                break
        # 4. paliers pendant la montée
        while tp_done and ladder_done < len(ladder) and hi >= ladder[ladder_done]:
            sell(policy["ladder_pct"] / 100, ladder[ladder_done], f"palier x{ladder[ladder_done]:g}", t)
            ladder_done += 1
        peak_px = max(peak_px, hi)
        # 5. ne décolle pas / durée max (jugés à la clôture)
        nt = policy.get("no_takeoff_min")
        if nt is not None and not tp_done and t >= nt and peak_px < policy["no_takeoff_x"]:
            sell(1.0, cl, "ne décolle pas", t)
            exit_t, exit_kind = t, "ne décolle pas"
            break
        mh = policy.get("max_hold_min")
        if mh and t >= mh:
            sell(1.0, cl, "durée max", t)
            exit_t, exit_kind = t, "durée max"
            break
    if tokens > 1e-12:                  # encore en position à la fin de la trajectoire : valeur à la dernière clôture
        last = points[-1]
        _do_sell(1.0, last[3], "fin des données", last[0])
        exit_t, exit_kind = last[0], ("fin des données" if exit_kind is None else exit_kind)
    pnl = received - cost
    return {"pnl_pct": round(pnl / cost * 100, 2), "pnl_sol": round(pnl, 6), "sortie": exit_kind,
            "apres_min": exit_t, "objectif": tp_done, "ventes": len(sells)}


def _latency_drift(points: list, i: int) -> float:
    """Variation du prix (en x du prix d'achat) pendant EXEC_LATENCY_SEC après le point fin i, par interpolation avec
    le point fin suivant. 0 pour une bougie (déjà jugée prudemment) ou sans point suivant assez proche."""
    t, hi, lo, cl = points[i]
    if hi != lo or i + 1 >= len(points):
        return 0.0
    t2, hi2, lo2, cl2 = points[i + 1]
    dt = (t2 - t) * 60
    if hi2 != lo2 or dt <= 0 or dt > 15:
        return 0.0
    return (cl2 - cl) * min(1.0, EXEC_LATENCY_SEC / dt)


def _fill(level: float, hi: float, lo: float, cl: float) -> float:
    """Prix d'exécution d'une vente déclenchée sous `level`.
    - point fin (un seul prix lu) : ce prix, s'il est déjà sous le niveau (le bot lit chaque seconde) ;
    - bougie qui clôture à moins de la moitié du niveau : chute d'un coup (rug), vendu à la clôture ;
    - sinon : au niveau, sans descendre sous le plus bas de la bougie."""
    if hi == lo:
        return min(lo, level)
    if cl <= level * 0.5:
        return cl
    return max(lo, min(level, hi))


def net_result(row: dict, policy: dict, costs: dict) -> dict | None:
    """Résultat net d'un résultat de suivi (ligne de outcomes.jsonl)."""
    pts = merge_paths(row.get("path"), row.get("fine_path"))
    return simulate(pts, policy, costs)


# ---------------------------------------------------------------------------- achat retardé (« attendre un repli »)
def _single(p) -> bool:
    """Point à prix unique (prix lu à un instant), par opposition à une bougie (on ignore l'ordre haut / bas)."""
    return p[1] == p[2] == p[3]


def delayed_entry(points: list, wait_s: float, drop_pct: float | None = None, from_peak: bool = False,
                  buy_at_end: bool = True) -> dict | None:
    """Achat retardé sur une trajectoire (minutes, haut, bas, clôture en multiple du prix de décision).

    - `drop_pct` None : achat au premier prix lu à `wait_s` s ou après (attendre, sans condition) ;
    - sinon : achat au premier prix lu, avant `wait_s`, au moins `drop_pct` % sous le prix de décision
      (`from_peak` False) ou sous le plus haut depuis la décision (`from_peak` True). Repli jamais venu : achat au
      premier prix lu après `wait_s` (`buy_at_end`), ou pas d'achat.
    Seuls les prix lus servent à acheter (jamais une bougie : on ne sait pas quand son bas a eu lieu).
    -> {"achat": False} | {"achat": True, "apres_s", "prix_x", "points" (en multiple du prix d'achat)}
       | None si la trajectoire ne couvre pas l'attente en prix lus."""
    w = wait_s / 60
    if not any(_single(p) and p[0] >= w for p in points):
        return None
    peak, entry = 1.0, None
    for p in points:
        t = p[0]
        if t <= 0:
            continue
        if t >= w:
            break
        if not _single(p):
            return None                       # une bougie avant la fin de l'attente : repli invisible
        if drop_pct is not None:
            if p[3] <= (peak if from_peak else 1.0) * (1 - drop_pct / 100):
                entry = (t, p[3])
                break
            peak = max(peak, p[3])
    if entry is None:
        if drop_pct is not None and not buy_at_end:
            return {"achat": False}
        entry = next((p[0], p[3]) for p in points if p[0] >= w and _single(p))
    te, xe = entry
    pts = [(0.0, 1.0, 1.0, 1.0)] + [(t - te, hi / xe, lo / xe, cl / xe) for t, hi, lo, cl in points if t > te]
    return {"achat": True, "apres_s": round(te * 60, 1), "prix_x": round(xe, 4), "points": pts}


# ---------------------------------------------------------------------------- banc de test
def bootstrap_ci(values_by_day: dict, n: int = 2000, level: float = 0.90, seed: int = 7) -> tuple[float, float]:
    """Intervalle de confiance de la SOMME, en tirant des jours entiers au hasard (les coins d'un même jour se
    ressemblent : les tirer un par un donnerait une confiance trompeuse)."""
    days = [v for v in values_by_day.values() if v]
    if not days:
        return (0.0, 0.0)
    rng = random.Random(seed)
    sums = sorted(sum(sum(rng.choice(days)) for _ in days) for _ in range(n))
    lo = sums[int((1 - level) / 2 * n)]
    hi = sums[min(n - 1, int((1 + level) / 2 * n))]
    return (round(lo, 4), round(hi, 4))


def summarize(results: list[tuple[str, dict]]) -> dict:
    """results : [(date « AAAA-MM-JJ … », résultat de simulate)] → chiffres du banc de test."""
    res = [(d, r) for d, r in results if r is not None]
    if not res:
        return {"trades": 0}
    pnl = [r["pnl_sol"] for _, r in res]
    by_day = defaultdict(list)
    for d, r in res:
        by_day[d[:10]].append(r["pnl_sol"])
    worst = cur = 0
    for p in pnl:
        cur = cur + 1 if p < 0 else 0
        worst = max(worst, cur)
    half = len(res) // 2
    total = sum(pnl)
    return {
        "trades": len(res), "gagnants_pct": round(sum(p > 0 for p in pnl) / len(pnl) * 100, 1),
        "pnl_moyen_pct": round(sum(r["pnl_pct"] for _, r in res) / len(res), 2),
        "pnl_total_sol": round(total, 4), "ic90_sol": bootstrap_ci(by_day),
        "pire_serie": worst, "jours": len(by_day),
        "moitie_1_sol": round(sum(pnl[:half]), 4), "moitie_2_sol": round(sum(pnl[half:]), 4),
        "sorties": dict(sorted(_count(r["sortie"] for _, r in res).items(), key=lambda kv: -kv[1])),
    }


def compare(a: list[tuple[str, dict]], b: list[tuple[str, dict]]) -> dict:
    """Écart B − A (P&L total) avec intervalle de confiance par jour. a et b portent sur la même période."""
    da, db = defaultdict(float), defaultdict(float)
    for d, r in a:
        if r is not None:
            da[d[:10]] += r["pnl_sol"]
    for d, r in b:
        if r is not None:
            db[d[:10]] += r["pnl_sol"]
    days = sorted(set(da) | set(db))
    diff = {d: [db.get(d, 0.0) - da.get(d, 0.0)] for d in days}
    total = sum(v[0] for v in diff.values())
    lo, hi = bootstrap_ci(diff)
    return {"ecart_sol": round(total, 4), "ic90_sol": (lo, hi), "jours": len(days),
            "jours_meilleurs": sum(1 for v in diff.values() if v[0] > 0)}


def _count(it) -> dict:
    out: dict = defaultdict(int)
    for k in it:
        out[k] += 1
    return dict(out)


def auc(scores: list, ys: list) -> float | None:
    pairs = [(s, y) for s, y in zip(scores, ys) if s is not None and not (isinstance(s, float) and math.isnan(s))]
    pos = [s for s, y in pairs if y]
    neg = [s for s, y in pairs if not y]
    if not pos or not neg:
        return None
    ranked = sorted(s for s, _ in pairs)
    first: dict = {}
    for i, s in enumerate(ranked):
        first.setdefault(s, []).append(i + 1)
    avg = {s: sum(v) / len(v) for s, v in first.items()}
    return round((sum(avg[s] for s in pos) - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)), 3)
