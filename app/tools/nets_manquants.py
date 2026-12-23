"""Résultats nets manquants des coins de courbe (demande du 14/12) → data/nets_rattrapage.jsonl.

Pourquoi il en manque : le résultat net (`net`, bot/replay.py) n'existe que depuis le 06/12/2026. Avant, le suivi après
coup ne gardait que le verdict gagnant / perdant :
- jusqu'au 04/12 au soir, les bougies n'étaient pas enregistrées (pas de `path`) ;
- les 04 et 05/12, les bougies sont là mais ni les règles de sortie (`policy`) ni les coûts (`costs`), sans lesquels
  le suivi ne calculait pas le net.
Ces lignes n'ont pas non plus de photo à 20 s : le décideur IA ne peut pas s'en servir. Elles servent au banc des
règles (tools/replay.py) et aux analyses.

Complément, sans toucher à outcomes.jsonl (le bot y écrit en continu) :
1. coin acheté : résultat RÉEL du trade simulé (data/trades_paper.csv), en % de la mise ;
2. bougies enregistrées : sorties rejouées avec les règles et les coûts du profil « claude » (ceux de l'époque ne
   sont pas connus) ;
3. sinon : bougies 1 min relues chez GeckoTerminal (comme le suivi du bot), puis rejouées comme en 2.
   Une requête toutes les 8 s et 2 min de pause après un refus : le bot en direct utilise la même API.
On reprend là où on s'est arrêté (les coins déjà traités sont sautés).

Lecture fusionnée : bot/outcomes.load_results(data_dir).

Usage : .venv\\Scripts\\python.exe tools\\nets_manquants.py [--bougies N]   (N = coins à relire, 0 = aucun)
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import outcomes, replay  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "nets_rattrapage.jsonl"
SKIP_VERDICTS = ("mort", "aberrant")
PAUSE_SEC = 8.0
PAUSE_429_SEC = 120.0


def is_migrated(r: dict) -> bool:
    return str(r.get("source", "")).startswith("migr") or bool((r.get("features") or {}).get("migrated"))


def missing_rows(path: Path = DATA / "outcomes.jsonl") -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if is_migrated(r) or r.get("net") or r.get("verdict") in SKIP_VERDICTS:
                continue
            out.append(r)
    return out


def trade_results(path: Path = DATA / "trades_paper.csv") -> dict[str, dict]:
    """mint -> {pnl_pct, pnl_sol, mise} du trade simulé (achats et ventes du journal)."""
    acc: dict[str, list] = defaultdict(lambda: [0.0, 0.0, 0])
    try:
        with open(path, encoding="utf-8") as fh:
            for r in csv.DictReader(fh, delimiter=";"):
                def f(k):
                    try:
                        return float((r.get(k) or "0").replace(",", ".") or 0)
                    except ValueError:
                        return 0.0
                if r.get("action") == "ACHAT":
                    acc[r["mint"]][0] += -f("sol")
                elif r.get("action") == "VENTE":
                    acc[r["mint"]][1] += f("pnl_sol")
                    acc[r["mint"]][2] += 1
    except OSError:
        return {}
    return {m: {"pnl_pct": round(pnl / cost * 100, 2), "pnl_sol": round(pnl, 6), "mise": round(cost, 6)}
            for m, (cost, pnl, sells) in acc.items() if cost > 0 and sells}


def done_mints(path: Path = OUT) -> set[str]:
    out = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    out.add(json.loads(line)["mint"])
                except (ValueError, KeyError):
                    continue
    except OSError:
        pass
    return out


def write(entry: dict, path: Path = OUT):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def entry_for(r: dict, **kw) -> dict:
    return {"mint": r["mint"], "date": r.get("date"), "decision": r.get("decision"), "symbol": r.get("symbol"), **kw}


def replay_net(r: dict, path: list, policy: dict, costs: dict) -> dict | None:
    return replay.simulate(replay.merge_paths(path, None), policy, costs)


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    import historique as H
    ap = argparse.ArgumentParser()
    ap.add_argument("--bougies", type=int, default=10_000, help="coins à relire chez GeckoTerminal (0 = aucun)")
    a = ap.parse_args(argv)
    cfg, prof = H.load_profile("claude")
    policy, costs = replay.policy_from_cfg(cfg), replay.costs_from_cfg(cfg)
    rows, seen = [], set()
    for r in missing_rows():                       # anciennes lignes : un même coin noté pour plusieurs profils
        if r["mint"] not in seen:
            seen.add(r["mint"])
            rows.append(r)
    done = done_mints()
    trades = trade_results()
    todo = [r for r in rows if r["mint"] not in done]
    print(f"{len(rows)} coins de courbe vivants sans résultat net ({sum(r.get('decision') == 'ACHAT' for r in rows)} "
          f"achetés), {len(rows) - len(todo)} déjà complétés. Sorties et coûts du profil « {prof} ».")
    stats = Counter()
    fetch = []
    for r in todo:
        if r.get("decision") == "ACHAT" and r["mint"] in trades:
            t = trades[r["mint"]]
            write(entry_for(r, net={"pnl_pct": t["pnl_pct"], "pnl_sol": t["pnl_sol"], "sortie": "trade réel"},
                            source_net="trade réel", mise=t["mise"]))
            stats["trade réel"] += 1
        elif r.get("path"):
            n = replay_net(r, r["path"], policy, costs)
            if n is not None:
                write(entry_for(r, net=n, source_net="rejoué (bougies enregistrées)"))
                stats["rejoué (bougies enregistrées)"] += 1
        else:
            fetch.append(r)
    print(f"Sans appel réseau : {dict(stats)}. À relire chez GeckoTerminal : {len(fetch)} coins.")
    tracker = outcomes.OutcomeTracker.__new__(outcomes.OutcomeTracker)     # seulement la lecture des bougies
    tracker.client = outcomes.RateLimitedClient(outcomes.GECKO, min_interval_sec=PAUSE_SEC, timeout=15, retries=1)
    for k, r in enumerate(fetch[:max(0, a.bougies)], 1):
        tracker.horizon_min = float(r.get("horizon_min") or 30)
        t0 = time.mktime(time.strptime(r["date"], "%Y-%m-%d %H:%M:%S"))
        p = outcomes.Pending(mint=r["mint"], symbol=r.get("symbol", ""), decision=r.get("decision", ""),
                             reasons=r.get("reasons") or [], t0=t0, ref_mcap_usd=r.get("ref_mcap_usd") or 0,
                             stop_pct=r.get("stop_pct") or 35.0, tp_multiple=r.get("tp_multiple") or 1.5)
        for attempt in range(3):
            try:
                m = tracker.measure(p)
                n = replay_net(r, m["path"], policy, costs) if m.get("verdict") != "aberrant" else None
                write(entry_for(r, net=n, path=m["path"], verdict_relu=m["verdict"],
                                source_net="rejoué (bougies relues)"))
                stats["bougies relues"] += 1
                msg = f"{m['verdict']}, net {n['pnl_pct']:+.1f} %" if n else m["verdict"]
                break
            except Exception as exc:
                text = str(exc)
                if "429" in text and attempt < 2:
                    time.sleep(PAUSE_429_SEC)
                    continue
                write(entry_for(r, net=None, erreur=text[:120], source_net="introuvable"))
                stats["introuvable"] += 1
                msg = f"introuvable ({text[:60]})"
                break
        print(f"{time.strftime('%H:%M:%S')} [{k}/{len(fetch)}] {r.get('symbol', '')[:12]} : {msg}", flush=True)
    print(f"Terminé : {dict(stats)} → {OUT}")


if __name__ == "__main__":
    main()
