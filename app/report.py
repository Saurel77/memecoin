#!/usr/bin/env python3
"""Statistiques détaillées à partir du journal des trades.

    python report.py           rapport de la simulation
    python report.py live      rapport du mode réel
"""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from bot.journal import num  # noqa: E402


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "paper"
    path = ROOT / "data" / f"trades_{mode}.csv"
    if not path.exists():
        print(f"Aucun journal ({path}). Lance d'abord le bot.")
        return
    with path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh, delimiter=";"))

    cost: dict[str, float] = {}
    source: dict[str, str] = {}
    pnl_acc: dict[str, float] = defaultdict(float)
    results = []   # (symbol, source, pnl, pct, raison finale)
    for r in rows:
        mint = r["mint"]
        if r["action"] == "ACHAT":
            cost[mint], source[mint], pnl_acc[mint] = -num(r["sol"]), r.get("source", ""), 0.0
        elif r["action"] == "VENTE":
            pnl_acc[mint] += num(r["pnl_sol"])
            if r["trade_ferme"] == "oui":
                c = cost.pop(mint, 0) or 1e-12
                p = pnl_acc.pop(mint)
                results.append((r["symbol"], source.pop(mint, ""), p, p / c * 100, r["raison"]))

    if not results:
        print(f"{len(rows)} ligne(s) dans le journal, aucun trade fermé pour l'instant.")
        return

    def block(title, res):
        wins = [x for x in res if x[2] >= 0]
        losses = [x for x in res if x[2] < 0]
        gw, gl = sum(x[2] for x in wins), -sum(x[2] for x in losses)
        print(f"\n--- {title} : {len(res)} trades ---")
        print(f"P&L total        : {sum(x[2] for x in res):+.4f} SOL")
        print(f"Réussite         : {len(wins) / len(res) * 100:.0f} % ({len(wins)} gagnants / {len(losses)} perdants)")
        if wins:
            print(f"Gain moyen       : {sum(x[3] for x in wins) / len(wins):+.0f} %")
        if losses:
            print(f"Perte moyenne    : {sum(x[3] for x in losses) / len(losses):+.0f} %")
        print(f"Profit factor    : {gw / gl:.2f}" if gl else "Profit factor    : ∞ (aucune perte)")

    print(f"\n===== RAPPORT {mode.upper()} =====")
    block("Tous les trades", results)
    for src, label in (("bonding", "Bonding curve"), ("migrated", "Tokens migrés")):
        sub = [x for x in results if x[1] == src]
        if sub:
            block(label, sub)

    peak = cum = dd = 0.0
    for x in results:
        cum += x[2]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    print(f"\nDrawdown max     : {dd:.4f} SOL")
    reasons = defaultdict(int)
    for x in results:
        reasons[x[4].split(" :")[0].split(" (")[0]] += 1
    print("\nRaisons de sortie :")
    for k, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"  {n:4d} × {k}")
    print("\nProfit factor > 1,3 = intéressant · < 1 = la stratégie perd de l'argent.\n")


if __name__ == "__main__":
    main()
