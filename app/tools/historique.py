"""Collecteur d'historique : reconstruit, sur la blockchain, la photo à 20 s / 45 s, la trajectoire et le résultat
net de coins passés, pour que le décideur IA apprenne sur bien plus de coins (voir bot/history.py).

Utilisation (depuis le dossier memebot, le bot peut tourner en même temps) :
    .venv\\Scripts\\python.exe tools\\historique.py --essai 100      essai : 100 coins, dont la moitié déjà vus en direct
    .venv\\Scripts\\python.exe tools\\historique.py                   tous les coins à faire (reprend où il s'est arrêté)
Options : --max N (s'arrêter après N coins), --avec-lies (cherche aussi les portefeuilles liés : bien plus lent),
          --sans-groupe (RPC public seulement, pas d'historique groupé Helius), --sans-helius (aucun crédit Helius),
          --profil NOM.

Sources : historique groupé Helius (getTransactionsForAddress, plan gratuit) tant que la réserve de l'historique
le permet (30 000 crédits par cycle, comptés à part du bot : bot/credits.py) ; ensuite le RPC public gratuit de
Solana, bien plus lent (≈ 0,1 à 0,4 lecture de transaction par seconde, le débit s'adapte tout seul).
GeckoTerminal (bougies 1 min), prix du SOL (journal de marché du bot, sinon Binance).
Écrit data/historique.jsonl (une ligne par coin) et data/historique_etat.json (reprise). Ctrl+C pour arrêter.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import random
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bot import credits, history  # noqa: E402
from bot.http import ApiError  # noqa: E402
from bot.solana_rpc import SolanaRpc  # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "historique.jsonl"
STATE = DATA / "historique_etat.json"
TRIAL = DATA / "historique_essai.json"
MAX_TRIES = 3
log = logging.getLogger("historique")


def load_profile(name: str):
    spec = importlib.util.spec_from_file_location("tools_replay", ROOT / "tools" / "replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.load_profile(name)


def load_keys():
    """Lit l'adresse RPC Helius comme main.py (le contenu du fichier n'est jamais affiché)."""
    for name in ("mes-cles.txt", ".env"):
        p = ROOT / name
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                v = v.strip().strip('"').strip("'")
                if v and not os.environ.get(k.strip()):
                    os.environ[k.strip()] = v


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(st: dict):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE)


def live_snapshots() -> dict:
    out = {}
    try:
        with open(DATA / "outcomes.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                s = (r.get("snapshots") or {})
                if s.get("20"):
                    out[r["mint"]] = s
    except OSError:
        pass
    return out


def pick(cands: list[dict], done: dict, essai: int | None, seed: int = 7) -> list[dict]:
    todo = [c for c in cands if c["mint"] not in done]
    if not essai:
        # un coin de chaque jour à tour de rôle (08/12) : la validation du décideur se fait jour par jour, il faut
        # des coins sur tous les jours dès le début, pas des centaines sur le premier jour seulement
        by_day: dict[str, list] = {}
        for c in sorted(todo, key=lambda c: c["date"]):
            by_day.setdefault(c["date"][:10], []).append(c)
        out, queues = [], [list(v) for _d, v in sorted(by_day.items())]
        while any(queues):
            for q in queues:
                if q:
                    out.append(q.pop(0))
        return out
    rng = random.Random(seed)
    live = [c for c in todo if c["live"]]
    old = [c for c in todo if not c["live"]]
    k = min(len(live), essai // 2)
    sel = rng.sample(live, k) + rng.sample(old, min(len(old), essai - k))
    return sorted(sel, key=lambda c: c["date"])


KEYS = ("buyers", "buys", "sells", "volume", "mcap_usd", "top10_pct", "max_wallet_pct", "dev_pct",
        "bundle_pct", "insider_pct", "snipe_pct", "change30", "dev_sold_pct")


def _agreement(pairs: list[tuple[dict, dict]]) -> dict:
    out = {}
    for k in KEYS:
        diffs, exact, n = [], 0, 0
        for h, l in pairs:
            a, b = h.get(k), l.get(k)
            if a is None or b is None:
                continue
            n += 1
            d = abs(float(a) - float(b))
            exact += d <= max(0.05 * abs(float(b)), 0.5)
            diffs.append(d)
        if n:
            out[k] = {"paires": n, "proches_pct": round(exact / n * 100), "ecart_median": round(statistics.median(diffs), 2)}
    return out


def trial_report(rows: list[dict], old: dict, live: dict, timing: list[tuple]) -> dict:
    """Écart historique / direct, variable par variable, sur les coins vus des deux côtés.
    « ancien_moteur » : photos de l'historique calculées comme le moteur d'avant le 08/12 (créateur compté deux
    fois) — c'est à elles que les photos du direct enregistrées avant le 08/12 doivent ressembler.
    « corrige » : les photos écrites dans data/historique.jsonl."""
    out = {"coins": len(rows)}
    seen = [r for r in rows if r["mint"] in live]
    out["compares"] = len(seen)
    for name, get in (("ancien_moteur", lambda r: old.get(r["mint"]) or {}), ("corrige", lambda r: r["snapshots"])):
        pairs = [(get(r).get(a), live[r["mint"]].get(a)) for r in seen for a in ("20", "45")]
        out[name] = _agreement([(h, l) for h, l in pairs if h and l])
    # bundlers : le direct trouve-t-il 0 % là où la blockchain en montre ? (défaut corrigé le 08/12)
    miss = [r["symbol"] for r in seen if (r["snapshots"]["20"].get("bundle_pct") or 0) >= 1
            and (live[r["mint"]]["20"].get("bundle_pct") or 0) < 0.5 and live[r["mint"]]["20"].get("bundle_pct") is not None]
    out["bundlers_rates_en_direct"] = {"coins": len(miss), "sur": len(seen), "exemples": miss[:10]}
    if timing:
        for mode in sorted({m for *_x, m in timing}):
            tm = [x for x in timing if x[3] == mode]
            out[f"lecture_{mode}"] = {
                "coins": len(tm), "secondes_par_coin": round(statistics.mean(x[0] for x in tm), 1),
                "secondes_mediane": round(statistics.median(x[0] for x in tm), 1),
                "requetes_par_coin": round(statistics.mean(x[1] for x in tm), 1),
                "credits_par_coin": round(statistics.mean(x[2] for x in tm), 1),
                "credits_max": max(x[2] for x in tm)}
    return out


def complete_raw(col, rpc, budget, st: dict, limit: int | None = None) -> dict:
    """Ajoute les trades bruts des 45 premières secondes aux lignes de historique.jsonl qui n'en ont pas (collectées
    avant la version 3), sans recollecter le reste. Historique groupé Helius, dans la réserve. À lancer collecte
    arrêtée : le fichier est réécrit (copie gardée dans data/historique_avant_complement.jsonl)."""
    import shutil
    latest: dict[str, dict] = {}
    with open(OUT, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            latest[r["mint"]] = r
    todo = [r for r in latest.values() if "brut" not in r and r["mint"] not in st.setdefault("brut_echecs", {})]
    if limit:
        todo = todo[:limit]
    log.info("Trades bruts à compléter : %d coins (réserve Helius : %d crédits)", len(todo), budget.left())
    got: dict[str, dict] = {}
    cred0, t_start = rpc.credits, time.time()
    try:
        for i, r in enumerate(todo, 1):
            c0 = rpc.credits
            try:
                got[r["mint"]] = b = col.raw_only(r["mint"])
            except history.CoinSkipped as exc:
                st["brut_echecs"][r["mint"]] = str(exc)[:100]
                log.info("[%d/%d] %s : pas complété (%s)", i, len(todo), r.get("symbol"), exc)
                continue
            except (ApiError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                log.info("[%d/%d] %s : erreur (%s)", i, len(todo), r.get("symbol"), str(exc)[:120])
                if "épuisée" in str(exc):
                    break
                continue
            finally:
                save_state(st)
            log.info("[%d/%d] %s : %d trades en 45 s, %d crédits", i, len(todo), r.get("symbol"), len(b["trades"]),
                     rpc.credits - c0)
    except KeyboardInterrupt:
        log.info("Arrêt demandé : ce qui est lu est écrit.")
    if got:
        shutil.copyfile(OUT, DATA / "historique_avant_complement.jsonl")
        tmp = OUT.with_suffix(".tmp")
        with open(OUT, encoding="utf-8") as src, open(tmp, "w", encoding="utf-8") as dst:
            for line in src:                       # relu à la fin : rien de ce qui a été ajouté entre-temps ne se perd
                try:
                    r = json.loads(line)
                except ValueError:
                    dst.write(line)
                    continue
                if "brut" not in r and r["mint"] in got:
                    r["brut"] = got[r["mint"]]
                    line = json.dumps(r, ensure_ascii=False) + "\n"
                dst.write(line)
        os.replace(tmp, OUT)
    out = {"completes": len(got), "a_faire": len(todo), "credits": rpc.credits - cred0,
           "minutes": round((time.time() - t_start) / 60, 1), "reserve_restante": budget.left()}
    log.info("Fini : %d coins complétés sur %d, %d crédits Helius, %.1f min, réserve restante : %d.",
             out["completes"], out["a_faire"], out["credits"], out["minutes"], out["reserve_restante"])
    return out


def main():
    ap = argparse.ArgumentParser(description="Collecteur d'historique (Helius groupé, sinon RPC public)")
    ap.add_argument("--essai", type=int, default=None)
    ap.add_argument("--max", type=int, default=None)
    ap.add_argument("--avec-lies", action="store_true")
    ap.add_argument("--sans-helius", action="store_true")
    ap.add_argument("--sans-groupe", action="store_true")
    ap.add_argument("--profil", default="claude")
    ap.add_argument("--completer", action="store_true",
                    help="ajouter seulement les trades bruts (45 s) aux coins déjà collectés qui n'en ont pas")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("urllib3", "bot.http"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    cfg, prof = load_profile(args.profil)
    st = read_state()
    st.setdefault("faits", {})
    st.setdefault("essais", {})
    st.setdefault("helius", {})
    try:
        cal = json.loads((DATA / "credits_state.json").read_text(encoding="utf-8")).get("calage") or {}
    except (OSError, ValueError):
        cal = {}
    budget = credits.HistoryBudget(st["helius"], cal.get("fin_cycle"))
    helius = None
    if not args.sans_helius:
        load_keys()
        url = os.environ.get("RPC_URL") or ""
        if credits.is_helius(url):
            helius = SolanaRpc(url, 3)
            helius.metered = False            # compté dans la réserve de l'historique, pas dans le compteur du bot
    public = history.PublicRpc()
    rpc = history.RpcSource(public, helius, budget)
    rpc.batch_enabled = not args.sans_groupe
    sol = history.SolPrice(DATA, st.get("sol_usd"))
    col = history.Collector(rpc, cfg, sol, with_linked=args.avec_lies)
    if args.completer:
        if helius is None:
            log.info("Il faut la clé Helius (historique groupé) pour compléter les trades bruts.")
            return
        complete_raw(col, rpc, budget, st, args.max)
        save_state(st)
        return

    cands = history.candidates(DATA)
    todo = pick(cands, st["faits"], args.essai)
    if args.max:
        todo = todo[:args.max]
    log.info("Historique : %d coins possibles, %d déjà faits, %d à faire (profil « %s », %s)%s",
             len(cands), len(st["faits"]), len(todo), prof, "avec portefeuilles liés" if args.avec_lies else
             "sans portefeuilles liés",
             f" — réserve Helius : {budget.left()} crédits" if helius else " — sans Helius")
    live = live_snapshots()
    done_rows, timing, old_snaps = [], [], {}
    ok = skipped = failed = 0
    t_start = time.time()
    try:
        for i, c in enumerate(todo, 1):
            calls0, cred0 = sum(rpc.calls.values()), rpc.credits
            t0 = time.time()
            col.allow_no_candles = st["essais"].get(c["mint"], 0) >= MAX_TRIES - 1
            try:
                row = history.add_nets(col.collect(c["mint"], c["symbol"]), cfg)
                old_snaps[c["mint"]] = row.pop("_ancien_moteur", None)
            except history.CoinSkipped as exc:
                st["faits"][c["mint"]] = f"écarté : {exc}"
                skipped += 1
                log.info("[%d/%d] %s écarté : %s", i, len(todo), c["symbol"], exc)
            except (ApiError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                n = st["essais"].get(c["mint"], 0) + 1
                st["essais"][c["mint"]] = n
                if n >= MAX_TRIES:
                    st["faits"][c["mint"]] = f"erreur : {str(exc)[:100]}"
                failed += 1
                log.info("[%d/%d] %s : erreur (%s)", i, len(todo), c["symbol"], str(exc)[:120])
            else:
                with open(OUT, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                st["faits"][c["mint"]] = "ok"
                ok += 1
                dt, calls, cred = time.time() - t0, sum(rpc.calls.values()) - calls0, rpc.credits - cred0
                mode = row["historique"]["lecture"]
                timing.append((dt, calls, cred, mode))
                done_rows.append(row)
                ia = row.get("nets_ia") or {}
                log.info("[%d/%d] %s (%s) : pic x%.2f, %s, %s — %.0f s, %d requêtes, %d crédits (%s)%s", i, len(todo),
                         c["symbol"], row["date"][:16], row.get("peak_x") or 0, row["historique"]["fin"],
                         " / ".join(f"{k} {v:+.0f} %" for k, v in ia.items() if v is not None) or "pas de rejeu",
                         dt, calls, cred, mode, " · comparé au direct" if c["mint"] in live else "")
            st["sol_usd"] = sol.cache
            save_state(st)
    except KeyboardInterrupt:
        log.info("Arrêt demandé : état sauvegardé, reprise au prochain lancement.")
    save_state(st)
    el = time.time() - t_start
    log.info("Fini : %d coins collectés, %d écartés, %d erreurs en %.0f min. Requêtes : %s (refus du RPC public : %d). "
             "Crédits Helius dépensés : %d, réserve restante : %d.", ok, skipped, failed, el / 60, dict(rpc.calls), public.refused,
             rpc.credits, budget.left())
    if args.essai:
        rep = trial_report(done_rows, old_snaps, live, timing)
        rep.update({"collectes": ok, "ecartes": skipped, "erreurs": failed, "minutes": round(el / 60, 1),
                    "requetes": dict(rpc.calls), "par_methode": dict(rpc.by_method),
                    "refus_rpc_public": public.refused, "credits_helius": rpc.credits})
        TRIAL.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
        log.info("Rapport d'essai : %s", TRIAL)
        for k, v in rep.get("corrige", {}).items():
            o = rep.get("ancien_moteur", {}).get(k, {})
            log.info("  %-15s %3d paires · proches du direct : %3d %% (moteur d'avant le 08/12 : %s %%) · écart médian %s",
                     k, v["paires"], v["proches_pct"], o.get("proches_pct", "?"), v["ecart_median"])


if __name__ == "__main__":
    main()
