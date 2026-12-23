"""Charts d'avant la décision (étape 1 de la piste « juger la chart », 2026.12.13-1).

- Inventaire : combien de coins de courbe avec résultat net ont une chart (enregistrée, ou reconstituée à partir des
  trades bruts), jusqu'à quel âge, et si elle couvre le moment de la décision.
- `--rattraper N` : pour N coins de courbe avec résultat net mais sans trades bruts (surtout les 06–07/12), relit les
  3 premières minutes par l'historique groupé Helius (complet, au bloc près) → data/charts_rattrapage.jsonl
  (une ligne par coin, jamais réécrite ; outcomes.jsonl n'est pas touché). Crédits comptés à part (« charts »).

Usage : .venv\\Scripts\\python.exe tools\\charts.py [--rattraper 20]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import chart, credits  # noqa: E402

DATA = ROOT / "data"
CATCHUP = DATA / "charts_rattrapage.jsonl"
CATCHUP_AGE = 180.0
log = logging.getLogger("charts")


def load_catchup() -> dict[str, dict]:
    out = {}
    try:
        with open(CATCHUP, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    out[r["mint"]] = r
                except (ValueError, KeyError):
                    continue
    except OSError:
        pass
    return out


def rows_with_net() -> list[dict]:
    """Coins de courbe avec résultat net : direct (le dernier par coin) puis historique pour les coins absents."""
    seen, out = set(), []
    for name in ("outcomes.jsonl", "historique.jsonl"):
        try:
            fh = open(DATA / name, encoding="utf-8")
        except OSError:
            continue
        with fh:
            rows = {}
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("source") == "migré" or not r.get("net"):
                    continue
                rows[r["mint"]] = r
        for m, r in rows.items():
            if m not in seen:
                seen.add(m)
                out.append(r)
    return out


def chart_for(row: dict, catchup: dict[str, dict]) -> dict | None:
    c = chart.of_row(row)
    if (c is None or (c.get("age_fin") or 0) < CATCHUP_AGE) and row["mint"] in catchup:
        c2 = catchup[row["mint"]].get("chart")
        if c2 and (c is None or (c2.get("age_fin") or 0) > (c.get("age_fin") or 0)):
            return c2
    return c


def decision_age(row: dict) -> float | None:
    f = row.get("features") or {}
    a = f.get("age") or f.get("age_sec")
    return float(a) if a is not None else None


def inventory(rows: list[dict], catchup: dict[str, dict]) -> dict:
    by_day: dict[str, dict] = {}
    covered, ages = 0, []
    for r in rows:
        d = str(r.get("date") or "")[:10]
        c = chart_for(r, catchup)
        e = by_day.setdefault(d, {"coins": 0, "chart_45s": 0, "chart_3min": 0})
        e["coins"] += 1
        if c:
            fin = c.get("age_fin") or 0
            e["chart_45s"] += fin >= 45
            e["chart_3min"] += fin >= CATCHUP_AGE
            a = decision_age(r)
            if a is not None:
                ages.append(a)
                covered += fin >= a
    tot = {k: sum(v[k] for v in by_day.values()) for k in ("coins", "chart_45s", "chart_3min")}
    return {"par_jour": dict(sorted(by_day.items())), "total": tot, "decision_couverte": covered,
            "age_decision_median": round(statistics.median(ages), 1) if ages else None}


def catch_up(rows: list[dict], catchup: dict[str, dict], limit: int, cap: int = 120_000) -> None:
    import historique as H
    from bot import history
    from bot.http import ApiError
    from bot.solana_rpc import SolanaRpc
    H.load_keys()
    url = os.environ.get("RPC_URL") or ""
    if not credits.is_helius(url):
        sys.exit("Il faut la clé Helius (RPC_URL dans mes-cles.txt) : l'historique groupé n'existe que chez Helius.")
    cfg, _prof = H.load_profile("claude")
    helius = SolanaRpc(url, 3)
    budget = credits.HistoryBudget({}, None, reserve=cap)    # plafond du rattrapage seul, état non enregistré
    rpc = history.RpcSource(history.PublicRpc(), helius, budget)
    col = history.Collector(rpc, cfg, history.SolPrice(DATA, None))
    todo = [r for r in rows if not r.get("brut") and not r.get("chart") and r["mint"] not in catchup]
    todo.sort(key=lambda r: str(r.get("date") or ""))
    todo = todo[:limit]
    log.info("Charts à rattraper : %d coins (3 premières minutes, historique groupé Helius)", len(todo))
    spent = []
    with open(CATCHUP, "a", encoding="utf-8") as out, credits.usage("charts (rattrapage)"):
        for i, r in enumerate(todo, 1):
            c0 = rpc.credits
            try:
                b = col.raw_only(r["mint"], upto_age=CATCHUP_AGE)
                c = chart.from_brut(b)
                line = {"mint": r["mint"], "date": r.get("date"), "chart": c, "trades": len(b["trades"]),
                        "credits": rpc.credits - c0, "lu_le": time.strftime("%Y-%m-%d %H:%M")}
            except history.CoinSkipped as exc:
                line = {"mint": r["mint"], "date": r.get("date"), "echec": str(exc)[:100], "credits": rpc.credits - c0}
            except (ApiError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                log.info("[%d/%d] %s : erreur (%s)", i, len(todo), r.get("symbol"), str(exc)[:120])
                if "épuisée" in str(exc):
                    break
                continue
            out.write(json.dumps(line, ensure_ascii=False) + "\n")
            out.flush()
            spent.append(line["credits"])
            log.info("[%d/%d] %s : %s, %d crédits", i, len(todo), r.get("symbol"),
                     f"{line['trades']} trades en 3 min" if "chart" in line else line["echec"], line["credits"])
    if spent:
        log.info("Crédits : %d au total, %.0f par coin en moyenne, médiane %.0f", sum(spent),
                 statistics.mean(spent), statistics.median(spent))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--rattraper", type=int, default=0)
    ap.add_argument("--plafond", type=int, default=120_000, help="crédits Helius maximum pour ce rattrapage")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "bot.http"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    rows = rows_with_net()
    catchup = load_catchup()
    if args.rattraper:
        catch_up(rows, catchup, args.rattraper, args.plafond)
        catchup = load_catchup()
    inv = inventory(rows, catchup)
    print(f"\n{inv['total']['coins']} coins de courbe avec résultat net ; chart ≥ 45 s : {inv['total']['chart_45s']} ; "
          f"chart 3 min : {inv['total']['chart_3min']} ; moment de la décision couvert : {inv['decision_couverte']} "
          f"(âge médian de décision {inv['age_decision_median']} s)")
    for d, e in inv["par_jour"].items():
        print(f"  {d} : {e['coins']:5d} coins, chart ≥ 45 s {e['chart_45s']:4d}, 3 min {e['chart_3min']:4d}")


if __name__ == "__main__":
    main()
