"""Traders connus (bot/wallets_connus.json) sur les coins déjà suivis : `python tools/wallets.py [dossier data]`.

1. Présence : résultat net des coins qu'un trader connu avait achetés AVANT la décision, contre des coins sans eux de
   market cap voisine (les 10 plus proches), pour ne pas confondre « trader connu » et « coin déjà plus gros ».
2. Copie : achat 2 s après leur premier achat, vente 2 s après qu'ils ont revendu la moitié, frais compris. Lu dans les
   trades bruts des 45 premières secondes : seuls les allers-retours finis dans ce délai sont vus."""
import json
import statistics as st
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot.kols import load_list, round_trip  # noqa: E402

DELAY = 2.0


def price(trades, t):
    p = None
    for x in trades:
        if x[0] > t:
            break
        p = x[3] / x[4]
    return p


def copies(r, names):
    """[(nom, leur résultat brut %, copie brute %, copie nette %, tenue s)]"""
    b, out = r["brut"], []
    tr = sorted((t for t in b["trades"] if t[3] > 0.001 and t[4] > 0), key=lambda t: t[0])
    for i, w in enumerate(b["portefeuilles"]):
        mine = [t for t in tr if t[1] == i] if w in names else []
        buys = [t for t in mine if t[2] > 0]
        if not buys:
            continue
        t0, bag, sold, t1 = buys[0][0], sum(t[4] for t in buys), 0, None
        sells = [t for t in mine if t[2] < 0 and t[0] > t0]
        for t in sells:
            sold += t[4]
            if sold >= bag / 2:
                t1 = t[0]
                break
        if t1 is None or t1 + DELAY > b["age_fin"]:
            continue
        x = price(tr, t1 + DELAY) / price(tr, t0 + DELAY)
        own = sum(t[3] for t in sells) / sum(t[4] for t in sells) / (sum(t[3] for t in buys) / bag)
        out.append((names[w], (own - 1) * 100, (x - 1) * 100, round_trip(x, r["costs"]), t1 - t0))
    return out


def main(data: Path):
    names = {a: w["nom"] for w in load_list(data) for a in w["adresses"]}
    known, others, cop = [], [], []
    with open(data / "outcomes.jsonl", encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            f, b, net = r.get("features") or {}, r.get("brut"), (r.get("net") or {}).get("pnl_pct")
            if not b or f.get("migrated"):
                continue
            if r.get("costs"):
                cop += copies(r, names)
            if net is None or not f.get("mcap_usd"):
                continue
            wl = b["portefeuilles"]
            seen = any(t[2] > 0 and t[0] <= (f.get("age") or 0) and wl[t[1]] in names for t in b["trades"]) \
                or any(wl[d[0]] in names for d in b.get("debut") or [])
            (known if seen else others).append((net, (r.get("peak_x") or 0) >= 1.5, f["mcap_usd"]))

    def show(title, rows):
        print(f"{title:44} {len(rows):5} coins · net {st.mean(x[0] for x in rows):+6.1f} % · "
              f"monte de x1,5 : {100 * sum(x[1] for x in rows) / len(rows):.0f} %")
    if known:
        show("avec un trader connu avant la décision", known)
        show("sans", others)
        show("sans, market cap voisine", [o for k in known for o in sorted(others, key=lambda x: abs(x[2] / k[2] - 1))[:10]])
    if cop:
        print(f"\nCopie ({len(cop)} allers-retours) : eux {st.mean(c[1] for c in cop):+.1f} % avant frais, copie "
              f"{st.mean(c[2] for c in cop):+.1f} % avant frais, {st.mean(c[3] for c in cop):+.1f} % net "
              f"({100 * sum(c[3] > 0 for c in cop) / len(cop):.0f} % de gagnantes), tenue médiane {st.median(c[4] for c in cop):.0f} s")


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data")
