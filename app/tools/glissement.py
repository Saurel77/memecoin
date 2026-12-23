"""Glissement réel d'un achat / d'une vente sur la bonding curve, mesuré sur les trades bruts.

La simulation retire 2 % à l'achat et 2 % à la vente (`paper.extra_slippage_pct`), en plus des frais. Ici on mesure
ce que coûterait vraiment l'exécution, à partir des trades bruts gardés (historique : tous les trades depuis la
création, avec le bloc ; direct : trades du flux + achats des premiers blocs) :
- la courbe est reconstruite trade par trade (réserves virtuelles, produit constant, départ 30 SOL / 1,073 milliard) ;
- **impact** : prix moyen payé pour x SOL sur la courbe à cet instant, par rapport au prix affiché ;
- **dérive** : variation du prix entre la décision (dernier prix connu à 20 s) et l'arrivée de la transaction,
  L secondes plus tard (les trades des autres passent entre les deux). Mesurée au bloc près (≈ 0,4 s) quand le bloc
  est connu (historique).
Achat : à 20 s. Vente : à des moments pris entre 25 s et la fin des trades bruts (vente « normale »), et aux moments
où le prix vient de baisser d'au moins 10 % en 10 s (vente sur repli). Les stops ont leur propre glissement (10 %).

Usage : .venv\\Scripts\\python.exe tools\\glissement.py        → data/glissement.json
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

DATA = ROOT / "data"
OUT = DATA / "glissement.json"
CURVE_START = (30.0, 1_073_000_000.0)
SLOT_SEC = 0.4
DECISION_AGE = 20.0
LATENCIES = (1.0, 2.0, 3.0)      # s entre le dernier prix vu et l'arrivée de la transaction
SIZES = (0.1, 0.2, 0.5)          # SOL


class Curve:
    """Prix de la courbe dans le temps, reconstruit à partir des trades (âge s, tokens signés)."""

    def __init__(self, brut: dict):
        k = CURVE_START[0] * CURVE_START[1]
        vtok = CURVE_START[1]
        for _w, tok, *_ in brut.get("debut") or []:            # direct : achats des premiers blocs
            vtok -= tok
        trades = []
        for tr in brut.get("trades") or []:
            t = tr[0]
            if len(tr) >= 6 and tr[5] is not None:              # historique : bloc connu → temps au bloc près
                t = -1.0 + tr[5] * SLOT_SEC
            trades.append((t, tr[2] * tr[4]))
        trades.sort(key=lambda x: x[0])
        self.k = k
        self.times, self.vtoks = [], []
        for t, dtok in trades:
            vtok -= dtok
            if vtok <= 0:
                break
            self.times.append(t)
            self.vtoks.append(vtok)
        self.v0 = CURVE_START[1] - sum(tok for _w, tok, *_ in brut.get("debut") or [])
        self.end = brut.get("age_fin") or (self.times[-1] if self.times else 0)

    def vtok_at(self, t: float) -> float:
        """Réserve de tokens après tous les trades d'âge ≤ t."""
        v = self.v0
        for tt, vt in zip(self.times, self.vtoks):
            if tt > t:
                break
            v = vt
        return v

    def price(self, t: float) -> float:
        vt = self.vtok_at(t)
        return (self.k / vt) / vt

    def buy_avg(self, t: float, sol: float) -> float:
        vt = self.vtok_at(t)
        vs = self.k / vt
        got = vt - self.k / (vs + sol)
        return sol / got

    def sell_avg(self, t: float, sol_value: float) -> float:
        """Prix moyen reçu en vendant des tokens valant `sol_value` au prix affiché."""
        vt = self.vtok_at(t)
        vs = self.k / vt
        tok = sol_value / (vs / vt)
        out = vs - self.k / (vt + tok)
        return out / tok


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    xs = sorted(xs)
    q = lambda p: xs[min(len(xs) - 1, int(p * len(xs)))]   # noqa: E731
    return {"n": len(xs), "moyenne": round(statistics.mean(xs), 2), "mediane": round(q(0.5), 2),
            "p10": round(q(0.1), 2), "p90": round(q(0.9), 2)}


def measure(rows: list[dict]) -> dict:
    buy = {f"{s:g} SOL": {"impact": [], **{f"latence {L:g} s": [] for L in LATENCIES}} for s in SIZES}
    drift = {f"latence {L:g} s": [] for L in LATENCIES}
    sell_any = {f"latence {L:g} s": [] for L in LATENCIES}
    sell_drop = {f"latence {L:g} s": [] for L in LATENCIES}
    sell_impact = {f"{s:g} SOL": [] for s in SIZES}
    coins = 0
    for r in rows:
        b = r.get("brut") or {}
        if not b.get("trades") or (b.get("age_fin") or 0) < DECISION_AGE + max(LATENCIES):
            continue
        c = Curve(b)
        if not c.times:
            continue
        coins += 1
        p0 = c.price(DECISION_AGE)
        for L in LATENCIES:
            drift[f"latence {L:g} s"].append((c.price(DECISION_AGE + L) / p0 - 1) * 100)
        for s in SIZES:
            buy[f"{s:g} SOL"]["impact"].append((c.buy_avg(DECISION_AGE, s) / p0 - 1) * 100)
            for L in LATENCIES:
                buy[f"{s:g} SOL"][f"latence {L:g} s"].append((c.buy_avg(DECISION_AGE + L, s) / p0 - 1) * 100)
        # ventes : toutes les 5 s entre 25 s et la fin des trades bruts
        t = 25.0
        while t + max(LATENCIES) <= c.end:
            p = c.price(t)
            fell = c.price(t - 10) > 0 and p / c.price(t - 10) <= 0.90
            for L in LATENCIES:
                v = (c.sell_avg(t + L, 0.1) / p - 1) * 100
                sell_any[f"latence {L:g} s"].append(v)
                if fell:
                    sell_drop[f"latence {L:g} s"].append(v)
            for s in SIZES:
                sell_impact[f"{s:g} SOL"].append((c.sell_avg(t, s) / p - 1) * 100)
            t += 5.0
    return {
        "coins": coins,
        "derive_prix_apres_20s_pct": {k: _stats(v) for k, v in drift.items()},
        "achat_cout_pct": {s: {k: _stats(v) for k, v in d.items()} for s, d in buy.items()},
        "vente_impact_pct": {k: _stats(v) for k, v in sell_impact.items()},
        "vente_0.1_SOL_pct": {k: _stats(v) for k, v in sell_any.items()},
        "vente_0.1_SOL_apres_repli_pct": {k: _stats(v) for k, v in sell_drop.items()},
    }


def run() -> dict:
    import variables as V
    hist = [r for r in V.load_rows() if (r.get("brut") or {}).get("trades")]
    live = [r for r in V.load_live_rows() if (r.get("brut") or {}).get("trades")]
    out = {"historique": measure(hist), "direct": measure(live),
           "note": "coût = prix moyen payé / prix vu à la décision − 1 (positif = plus cher) ; vente : prix moyen "
                   "reçu / prix vu − 1 (négatif = moins reçu). Frais pump.fun non compris (comptés à part)."}
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def show(out: dict):
    for src in ("historique", "direct"):
        m = out[src]
        print(f"\n== {src} : {m['coins']} coins avec trades bruts")
        if not m["coins"]:
            continue
        print("  dérive du prix après la décision à 20 s : " + " · ".join(
            f"{k} moy {v['moyenne']:+.2f} % (méd {v['mediane']:+.2f})" for k, v in m["derive_prix_apres_20s_pct"].items()))
        for s, d in m["achat_cout_pct"].items():
            print(f"  achat {s} : impact seul {d['impact']['moyenne']:+.2f} % ; avec latence " + " · ".join(
                f"{k[8:]} moy {v['moyenne']:+.2f} % (méd {v['mediane']:+.2f}, p90 {v['p90']:+.2f})"
                for k, v in d.items() if k != "impact"))
        print("  vente, impact seul : " + " · ".join(f"{k} {v['moyenne']:+.2f} %" for k, v in m["vente_impact_pct"].items()))
        print("  vente 0,1 SOL avec latence : " + " · ".join(
            f"{k[8:]} moy {v['moyenne']:+.2f} % (méd {v['mediane']:+.2f})" for k, v in m["vente_0.1_SOL_pct"].items()))
        print("  … juste après un repli de 10 % : " + " · ".join(
            f"{k[8:]} moy {v['moyenne']:+.2f} % ({v['n']} cas)" for k, v in m["vente_0.1_SOL_apres_repli_pct"].items()))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    show(run())
    print(f"\nDétail : {OUT}")


if __name__ == "__main__":
    main()
