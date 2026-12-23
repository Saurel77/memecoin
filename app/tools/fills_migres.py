"""La simulation est-elle trop optimiste sur les coins migrés ? Exécutions simulées comparées aux vrais swaps du pool.

Pour chaque achat / vente simulé d'un coin migré (data/trades_paper.csv) :
- prix simulé = SOL échangés (hors frais fixes et loyer) / tokens ;
- vrais petits swaps (≤ 1 SOL) du pool PumpSwap officiel (adresse dérivée du mint) à la même seconde (±1 s) : prix médian = SOL / tokens passés par
  les comptes du pool
  (historique groupé Helius, filtré sur l'heure ; ≈ 10 crédits par trade) ;
- réserves réelles du pool à cette seconde (soldes après la dernière transaction ≤ t) : ce qu'aurait vraiment donné le
  même ordre (produit constant, frais PumpSwap 0,3 %), à t, t + 1 s et t + 2 s (latence d'une vraie transaction).
Écart > 0 à l'achat = la simulation paie plus cher que le réel (prudente) ; écart < 0 à la vente = elle reçoit moins.

Usage : .venv\\Scripts\\python.exe tools\\fills_migres.py [--depuis 2026-12-06]    → data/fills_migres.json
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import credits                              # noqa: E402
from bot.executors import AMM_FEE_PCT, RAW          # noqa: E402
from bot.http import RateLimitedClient               # noqa: E402
from bot.solana_rpc import SolanaRpc                 # noqa: E402
from bot.tracker import curve_buy_tokens, curve_sell_sol   # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "fills_migres.json"
WSOL = "So11111111111111111111111111111111111111112"
TZ = ZoneInfo("Europe/Paris")
# frais simulés par transaction et loyer, selon la version qui tournait (2026.12.10-1 démarrée le 10/12 à 21:42)
NEW_FEES_FROM = datetime(2026, 12, 10, 21, 42, tzinfo=TZ).timestamp()
OLD_FIXED, NEW_FIXED, RENT = 0.000505, 0.000105, 0.00203928
SMALL_SWAP_SOL = 1.0
POOL_PRICE_FROM = "2026-12-05 16:17:09"   # 2026.12.05-1 : prix des migrés lu dans le pool (achat, vente, valeur)


def num(v: str) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


def load_trades(since: str) -> list[dict]:
    out = []
    with open(DATA / "trades_paper.csv", encoding="utf-8") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            if r["source"] != "migrated" or r["date"] < since or r["action"] not in ("ACHAT", "VENTE"):
                continue
            ts = datetime.strptime(r["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()
            sol, tok = num(r["sol"]), num(r["tokens_raw"])
            if not sol or not tok:
                continue
            new = ts >= NEW_FEES_FROM
            fixed = NEW_FIXED if new else OLD_FIXED
            if r["action"] == "ACHAT":
                swap = -sol - fixed - (RENT if new else 0.0)
            else:
                if r.get("estime") == "oui":
                    continue
                swap = sol + fixed
            out.append({"date": r["date"], "ts": ts, "side": "buy" if r["action"] == "ACHAT" else "sell",
                        "symbol": r["symbol"], "mint": r["mint"], "swap_sol": swap, "tokens": tok / RAW,
                        "price": swap / (tok / RAW)})
    return out


PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


def canonical_pool(mint: str) -> str:
    """Pool PumpSwap officiel où pump.fun migre le coin : PDA ["pool", 0, autorité, mint, WSOL] (autorité = PDA
    ["pool-authority", mint] du programme pump.fun). Vérifié sur POE2 le 12/12/2026."""
    from bot.chainstream import b58decode
    from bot.creators import find_pda
    auth = find_pda([b"pool-authority", b58decode(mint)], PUMP_PROGRAM)
    return find_pda([b"pool", (0).to_bytes(2, "little"), b58decode(auth), b58decode(mint), b58decode(WSOL)],
                    PUMP_AMM_PROGRAM)


def find_pools(mints: set[str]) -> dict[str, str]:
    """Pool PumpSwap de chaque coin (DexScreener, gratuit)."""
    dex = RateLimitedClient("https://api.dexscreener.com", min_interval_sec=0.4, timeout=20, retries=3)
    out = {}
    ml = sorted(mints)
    for i in range(0, len(ml), 30):
        try:
            pairs = dex.get(f"/latest/dex/tokens/{','.join(ml[i:i + 30])}").get("pairs") or []
        except Exception as exc:
            print("DexScreener :", exc)
            continue
        for p in pairs:
            base = (p.get("baseToken") or {}).get("address")
            quote = (p.get("quoteToken") or {}).get("address")
            if p.get("dexId") == "pumpswap" and base in mints and quote == WSOL:
                best = out.get(base)
                liq = (p.get("liquidity") or {}).get("usd") or 0
                if best is None or liq > best[1]:
                    out[base] = (p["pairAddress"], liq)
    return {m: v[0] for m, v in out.items()}


def _parse(e: dict, pool: str, mint: str) -> dict | None:
    meta = e.get("meta") or {}
    bal = {}
    for side in ("preTokenBalances", "postTokenBalances"):
        for b in meta.get(side) or []:
            if b.get("owner") == pool and b.get("mint") in (mint, WSOL):
                amt = float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
                bal.setdefault(b["mint"], {})[side] = amt
    if mint not in bal or WSOL not in bal:
        return None
    post_t, post_s = bal[mint].get("postTokenBalances"), bal[WSOL].get("postTokenBalances")
    if post_t is None or post_s is None:
        return None
    return {"t": float(e.get("blockTime") or 0), "slot": e.get("slot"),
            "dtok": post_t - bal[mint].get("preTokenBalances", post_t),
            "dsol": post_s - bal[WSOL].get("preTokenBalances", post_s), "res": (post_s, post_t)}


def _fetch(rpc: SolanaRpc, pool: str, mint: str, order: str, flt: dict, pages: int, enough=None) -> list[dict]:
    opts = {"transactionDetails": "full", "sortOrder": order, "limit": 100, "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": 1, "commitment": "confirmed",
            "filters": {"status": "succeeded", "blockTime": flt}}
    out, token = [], None
    for _ in range(pages):
        res = rpc.call("getTransactionsForAddress", [pool, dict(opts, paginationToken=token) if token else opts]) or {}
        for e in res.get("data") or []:
            x = _parse(e, pool, mint)
            if x:
                out.append(x)
        token = res.get("paginationToken")
        if not token or not res.get("data") or (enough and enough(out)):
            break
    return out


def pool_swaps(rpc: SolanaRpc, pool: str, mint: str, t: float, after: float = 2.0) -> list[dict]:
    """Transactions du pool dans l'ordre d'exécution : celles juste avant t (en remontant, au moins une qui touche les
    comptes du pool, et toute la seconde t − 1) puis celles jusqu'à t + after. Un pool qui vient de migrer peut avoir
    des centaines de transactions par seconde : on lit en partant de t, jamais d'un début de fenêtre."""
    ti = int(t)
    before = _fetch(rpc, pool, mint, "desc", {"lte": ti, "gte": ti - 900}, pages=3,
                    enough=lambda xs: bool(xs) and xs[-1]["t"] < ti - 1)
    later = _fetch(rpc, pool, mint, "asc", {"gte": ti + 1, "lte": ti + int(after)}, pages=3)
    return list(reversed(before)) + later


def reserves_at(swaps: list[dict], t: float):
    last = None
    for s in swaps:
        if s["t"] > t:
            break
        last = s["res"]
    return last


def compare(tr: dict, swaps: list[dict]) -> dict | None:
    t, buy = tr["ts"], tr["side"] == "buy"
    out = {"date": tr["date"], "symbol": tr["symbol"], "cote": tr["side"], "prix_simule": tr["price"]}
    # 1. vrais swaps du même côté, même seconde (±1 s), petits (≤ 1 SOL : peu d'impact) : prix médian. Seulement les
    #    swaps simples : prix entre le prix du pool avant et après (une transaction qui groupe plusieurs ordres, achat
    #    et vente d'un robot par exemple, laisse un solde net qui ne donne pas un prix)
    same = []
    for prev, s in zip(swaps, swaps[1:]):
        if abs(s["t"] - t) > 1 or not s["dtok"] or not s["dsol"] or abs(s["dsol"]) > SMALL_SWAP_SOL:
            continue
        if (s["dsol"] > 0) != buy:
            continue
        px_s = abs(s["dsol"]) / abs(s["dtok"])
        a0, a1 = prev["res"][0] / prev["res"][1], s["res"][0] / s["res"][1]
        if min(a0, a1) * 0.97 <= px_s <= max(a0, a1) * 1.03:
            same.append(px_s)
    if same:
        px = statistics.median(same)
        out["swaps_meme_seconde"] = len(same)
        out["ecart_vs_swaps_pct"] = (tr["price"] / px - 1) * 100
    # 2. même ordre rejoué sur les vraies réserves, à t, t+1, t+2
    for lat in (0, 1, 2):
        r = reserves_at(swaps, t + lat)
        if not r or r[0] <= 0 or r[1] <= 0:
            continue
        if buy:
            real_tok = curve_buy_tokens(r[0], r[1], tr["swap_sol"], AMM_FEE_PCT)
            real_px = tr["swap_sol"] / real_tok
        else:
            real_sol = curve_sell_sol(r[0], r[1], tr["tokens"], AMM_FEE_PCT)
            real_px = real_sol / tr["tokens"]
        out[f"ecart_vs_reserves_{lat}s_pct"] = (tr["price"] / real_px - 1) * 100
    return out if len(out) > 4 else None


def _stats(xs):
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    return {"n": len(s), "moyenne": round(statistics.mean(s), 2), "mediane": round(statistics.median(s), 2),
            "p10": round(s[int(0.1 * len(s))], 2), "p90": round(s[min(len(s) - 1, int(0.9 * len(s)))], 2)}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--depuis", default=POOL_PRICE_FROM,
                    help="avant le 05/12 16:17 (2026.12.05-1), la simulation ne lisait pas le prix dans le pool")
    args = ap.parse_args()
    import historique as H
    H.load_keys()
    url = os.environ.get("RPC_URL", "")
    if not credits.is_helius(url):
        sys.exit("Il faut la clé Helius (RPC_URL dans mes-cles.txt) : l'historique groupé n'existe que chez Helius.")
    rpc = SolanaRpc(url, max_rps=4)
    trades = load_trades(args.depuis)
    mints = {t["mint"] for t in trades}
    pools = {m: canonical_pool(m) for m in mints}
    dex = find_pools(mints)
    other = sorted(m for m, p in dex.items() if p != pools[m])
    print(f"{len(trades)} trades simulés sur {len(mints)} coins migrés depuis le {args.depuis} ; DexScreener connaît "
          f"encore {len(dex)} de ces pools, dont {len(other)} différents du pool officiel")
    rows, calls = [], 0
    for i, tr in enumerate(trades):
        pool = pools.get(tr["mint"])
        if not pool:
            continue
        try:
            sw = pool_swaps(rpc, pool, tr["mint"], tr["ts"])
            calls += 2
        except Exception as exc:
            print(f"  {tr['symbol']} {tr['date']} : {exc}")
            continue
        c = compare(tr, sw)
        if c:
            rows.append(c)
        if (i + 1) % 20 == 0:
            print(f"  {i + 1}/{len(trades)}")
    res = {"trades": len(rows), "appels_helius": calls, "dexscreener_autre_pool": other}
    for side, name in (("buy", "achats"), ("sell", "ventes")):
        sel = [r for r in rows if r["cote"] == side]
        res[name] = {k: _stats([r[k] for r in sel if k in r]) for k in
                     ("ecart_vs_swaps_pct", "ecart_vs_reserves_0s_pct", "ecart_vs_reserves_1s_pct",
                      "ecart_vs_reserves_2s_pct")}
    # effet en SOL (latence 0) : > 0 = la simulation est optimiste (paie moins / reçoit plus que le réel)
    stake = paid = got = 0.0
    by = {(t["symbol"], t["date"], t["side"]): t for t in trades}
    for r in rows:
        g = r.get("ecart_vs_reserves_0s_pct")
        if g is None:
            continue
        t, g = by[(r["symbol"], r["date"], r["cote"])], g / 100
        if r["cote"] == "buy":
            stake += t["swap_sol"]
            paid += t["swap_sol"] * (1 - 1 / (1 + g))
        else:
            got += t["swap_sol"] - t["swap_sol"] / (1 + g)
    if stake:
        res["effet_sol"] = {"mises_sol": round(stake, 4), "achats_payes_en_trop_sol": round(paid, 4),
                            "ventes_recues_en_trop_sol": round(got, 4),
                            "net_pct_des_mises": round((got - paid) / stake * 100, 2)}
    res["detail"] = rows
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for name in ("achats", "ventes"):
        print(f"\n== {name}")
        for k, v in res[name].items():
            if v["n"]:
                print(f"  {k} : moyenne {v['moyenne']:+.2f} %, médiane {v['mediane']:+.2f} %, "
                      f"p10 {v['p10']:+.2f}, p90 {v['p90']:+.2f} ({v['n']} trades)")
    if "effet_sol" in res:
        e = res["effet_sol"]
        print(f"\nEffet en SOL : achats payés {e['achats_payes_en_trop_sol']:+.4f} SOL de trop, ventes reçues "
              f"{e['ventes_recues_en_trop_sol']:+.4f} SOL de trop → {e['net_pct_des_mises']:+.2f} % des mises "
              f"(> 0 : simulation optimiste)")
    print(f"\n≈ {calls} appels Helius (≈ {calls * 10} crédits). Détail : {OUT}")


if __name__ == "__main__":
    main()
