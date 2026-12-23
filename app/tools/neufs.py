"""Rattrapage des « portefeuilles neufs parmi les 20 premiers acheteurs » (bot/fresh.py) pour les coins enregistrés
avant 2026.12.08-2, afin de tester tout de suite la variable (tools/variables.py, famille « neufs »).

Lecture : RPC public gratuit (getSignaturesForAddress, pages de 1 000, des plus récentes aux plus anciennes) jusqu'au
moment voulu. Même seuil que la pré-analyse (prefilter.fresh_wallet_max_txs).

Deux sources, pas tout à fait la même définition (dit dans le rapport) :
- historique (lignes avec `brut`) : premiers acheteurs dans l'ordre de la blockchain, sans créateur ni bundlers (achat
  dans le bloc de création), neuf jugé AVANT son achat (+ 1 pour l'achat), part de l'offre au moment de la photo ;
- direct (outcomes.jsonl, `early_wallets` de la photo) : premiers acheteurs vus par le moteur, bundlers non retirés
  (la liste n'est pas gardée ; ils arrivent rarement par le flux), neuf jugé au moment de la photo, sans part de
  l'offre (soldes non gardés).

Usage : .venv\\Scripts\\python.exe tools\\neufs.py            (reprend où il s'était arrêté)
"""
from __future__ import annotations

import argparse
import bisect
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import decider                                   # noqa: E402
from bot.fresh import first_buyers, measure               # noqa: E402
from bot.http import ApiError                             # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "neufs_rattrapage.json"
MAX_PAGES = 3            # au-delà (plus de 3 000 transactions entre la photo et aujourd'hui) : « plafond », compté
                         # comme pas neuf (un robot très actif, pas un portefeuille créé pour un coin) ; nombre affiché
AGES = (20, 45)


def _ts(date: str) -> float:
    return time.mktime(time.strptime(date, "%Y-%m-%d %H:%M:%S"))


def _key(t: float) -> str:
    return f"{t:.1f}"


# ---------------------------------------------------------------------------- premiers acheteurs par source
def hist_plan(r: dict) -> dict | None:
    """Ligne d'historique avec trades bruts : {âge: (premiers acheteurs, soldes, {portefeuille: (t, en_plus)})}."""
    b = r.get("brut")
    if not b:
        return None
    ws, t0, creator, curve = b["portefeuilles"], b["t0"], b.get("createur"), b.get("courbe")
    bund, first_t, order = set(), {}, []
    for age, wi, sgn, _sol, _tok, dslot in b["trades"]:
        w = ws[wi]
        if sgn > 0:
            if dslot == 0:
                bund.add(w)
            if w not in first_t:
                first_t[w] = t0 + age
                order.append(w)
    bund.discard(creator)
    out = {}
    for a in AGES:
        if t0 + a > t0 + b.get("age_fin", 45) + 1e-6:
            continue
        first = first_buyers([w for w in order if first_t[w] <= t0 + a], creator, bund, exclude=(curve,))
        bal: dict[str, float] = {}
        for age, wi, sgn, _sol, tok, _d in b["trades"]:
            if age <= a and ws[wi] in first:
                bal[ws[wi]] = max(0.0, bal.get(ws[wi], 0.0) + sgn * tok)
        # neuf avant son achat : transactions de date < son achat (+ 1 pour l'achat)
        out[str(a)] = (first, bal, {w: (first_t[w] - 0.5, 1) for w in first})
    return out


def live_plan(r: dict) -> dict | None:
    snaps = r.get("snapshots") or {}
    f = r.get("features") or {}
    if f.get("age") is None:
        return None
    t_dec = _ts(r["date"])
    out = {}
    for a in AGES:
        s = snaps.get(str(a))
        if not s or not s.get("early_wallets"):
            continue
        t = t_dec - float(f["age"]) + float(s.get("age_photo") or a)
        first = list(s["early_wallets"])[:20]
        out[str(a)] = (first, None, {w: (t, 0) for w in first})     # neuf au moment de la photo, achat compris
    return out or None


def plans(hist_rows, live_rows) -> list[tuple[str, dict, dict]]:
    """[(source, ligne, plan)] des coins que le décideur peut juger ; l'historique prime sur un même coin."""
    out, seen = [], set()
    for r in decider.training_rows(hist_rows):
        p = hist_plan(r)
        if p:
            out.append(("historique", r, p))
            seen.add(r["mint"])
    for r in decider.training_rows(live_rows):
        if r["mint"] in seen:
            continue
        p = live_plan(r)
        if p:
            out.append(("direct", r, p))
    return out


# ---------------------------------------------------------------------------- lecture
def resolve(rpc, w: str, times: list[float], need: int) -> dict:
    """Pour chaque instant t : True si au plus need-1 transactions jusqu'à t (neuf), False sinon, « plafond » si
    MAX_PAGES pages ne suffisent pas à remonter jusqu'à t."""
    times = sorted(set(times))
    bts: list[float] = []
    done, before = False, None
    for _ in range(MAX_PAGES):
        page = rpc.get_signatures(w, limit=1000, before=before)
        bts += [float(s["blockTime"]) for s in page if s.get("blockTime") is not None]
        if len(page) < 1000:
            done = True
            break
        before = page[-1]["signature"]
        if sum(1 for x in bts if x <= times[0]) >= need:      # assez de transactions avant le 1er instant : tous vus
            break
    bts.sort()
    res = {}
    for t in times:
        n = bisect.bisect_right(bts, t)
        res[_key(t)] = False if n >= need else (True if done else "plafond")
    return res


def run(max_txs: int, limit_wallets: int | None = None):
    import variables as V
    from bot.history import PublicRpc
    hist, live = V.load_rows(), V.load_live_rows()
    pl = plans(hist, live)
    state = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    if state.get("max_txs") != max_txs:
        state = {"max_txs": max_txs, "w": {}}
    known = state["w"]
    todo: dict[tuple[str, int], set] = {}
    for _src, _r, p in pl:
        for _a, (_first, _bal, checks) in p.items():
            for w, (t, extra) in checks.items():
                if _key(t) not in known.get(w, {}):
                    todo.setdefault((w, extra), set()).add(t)
    items = sorted(todo.items(), key=lambda kv: kv[0][1], reverse=True)     # historique d'abord
    if limit_wallets:
        items = items[:limit_wallets]
    print(f"{len(pl)} coins ({sum(1 for s, _r, _p in pl if s == 'historique')} de l'historique), "
          f"{len(items)} portefeuilles à lire", flush=True)
    rpc = PublicRpc(min_interval=0.4)
    t_start, calls0 = time.time(), 0
    for i, ((w, extra), times) in enumerate(items, 1):
        try:
            res = resolve(rpc, w, list(times), max_txs + 1 - extra)
        except ApiError as exc:
            res = {_key(t): None for t in times}
            print(f"  {w[:8]} illisible : {exc}", flush=True)
        known.setdefault(w, {}).update(res)
        if i % 50 == 0 or i == len(items):
            OUT.write_text(json.dumps(state), encoding="utf-8")
            el = time.time() - t_start
            print(f"{time.strftime('%H:%M:%S')} {i}/{len(items)} portefeuilles — {el / i:.1f} s chacun, "
                  f"reste ≈ {(len(items) - i) * el / i / 60:.0f} min (refus du RPC public : {rpc.refused})", flush=True)
    OUT.write_text(json.dumps(state), encoding="utf-8")


# ---------------------------------------------------------------------------- mesures pour le banc d'essai
def measures(state: dict, src: str, plan: dict) -> dict:
    """{âge: mesures (bot.fresh.measure)} avec les vérifications rattrapées."""
    known = state.get("w", {})
    out = {}
    for a, (first, bal, checks) in plan.items():
        fresh = {}
        for w, (t, _e) in checks.items():
            v = known.get(w, {}).get(_key(t))
            fresh[w] = False if v == "plafond" else v
        m = measure(first, bal or {}, fresh)
        if bal is None:
            m["neufs_part_offre"] = None          # direct : soldes non gardés
        out[a] = m
    return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profil", default="claude")
    ap.add_argument("--max", type=int, default=None, help="portefeuilles au plus (essai)")
    args = ap.parse_args()
    import historique as H
    cfg, _prof = H.load_profile(args.profil)
    run(int(cfg.prefilter.fresh_wallet_max_txs), args.max)


if __name__ == "__main__":
    main()
