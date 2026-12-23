"""Chart d'avant la décision (2026.12.13-1) : prix et volume seconde par seconde depuis la création du coin.

Champ `chart` des lignes de outcomes.jsonl (direct) et reconstitué à partir des trades bruts (`brut`) pour les coins
déjà enregistrés (tools/charts.py). Une ligne par seconde où il y a eu au moins un trade :
  [âge s (début de la seconde), mcap fin, mcap haut, mcap bas, SOL achetés, SOL vendus, nb achats, nb ventes,
   nb acheteurs distincts, plus gros achat d'un même portefeuille (SOL)]
Market cap en SOL (prix × 1 milliard de tokens). Les secondes sans trade ne sont pas écrites : la mcap y reste
celle de la seconde d'avant. `ouverture` = mcap avant le premier trade vu ; `age_fin` = âge jusqu'auquel tout est lu.
"""
from __future__ import annotations

from typing import Iterable

CHART_VERSION = 1
COLUMNS = ["age", "mcap", "haut", "bas", "achat_sol", "vente_sol", "n_achats", "n_ventes", "acheteurs", "plus_gros_achat"]
CURVE_START = (30.0, 1_073_000_000.0)          # réserves virtuelles d'un coin pump.fun à la création (SOL, tokens)
SUPPLY = 1_000_000_000.0
SLOT_SEC = 0.4


def start_mcap() -> float:
    return CURVE_START[0] / CURVE_START[1] * SUPPLY


def build(trades: Iterable[tuple], upto: float, ouverture: float | None = None, source: str = "direct") -> dict:
    """trades = (âge s, portefeuille, +1 achat / −1 vente, SOL, mcap en SOL après le trade), dans l'ordre."""
    rows: dict[int, list] = {}
    buyers: dict[int, dict] = {}
    first = None
    for age, wallet, side, sol, mcap in trades:
        if age > upto or mcap is None or mcap <= 0:
            continue
        s = max(0, int(age))
        r = rows.get(s)
        if r is None:
            r = rows[s] = [s, mcap, mcap, mcap, 0.0, 0.0, 0, 0, 0, 0.0]
            buyers[s] = {}
        if first is None:
            first = s
        r[1] = mcap
        r[2] = max(r[2], mcap)
        r[3] = min(r[3], mcap)
        if side > 0:
            r[4] += sol
            r[6] += 1
            b = buyers[s]
            b[wallet] = b.get(wallet, 0.0) + sol
        else:
            r[5] += sol
            r[7] += 1
    out = []
    for s in sorted(rows):
        r = rows[s]
        b = buyers[s]
        r[8] = len(b)
        r[9] = max(b.values()) if b else 0.0
        out.append([r[0], round(r[1], 2), round(r[2], 2), round(r[3], 2), round(r[4], 3), round(r[5], 3),
                    r[6], r[7], r[8], round(r[9], 3)])
    return {"v": CHART_VERSION, "colonnes": COLUMNS, "age_fin": float(upto), "source": source,
            "ouverture": round(ouverture if ouverture is not None else start_mcap(), 2), "s": out}


def from_token(t, upto: float) -> dict:
    """Chart d'un coin suivi en direct (TokenState) : trades du flux, mcap après chaque trade."""
    trades = [(tr.ts - t.first_seen, tr.wallet, 1 if tr.side == "buy" else -1, tr.sol, tr.mcap_sol)
              for tr in list(t.trades) if tr.ts - t.first_seen <= upto]
    trades.sort(key=lambda x: x[0])
    return build(trades, upto, source="direct")


def from_brut(brut: dict, anchor: tuple[float, float] | None = None) -> dict | None:
    """Chart reconstituée à partir des trades bruts compacts (direct depuis le 08/12 : 45 s ; historique : 45 s ou 3 min).
    Réserves de la courbe recalculées trade par trade depuis la création ; achats des premiers blocs (direct) comptés
    à l'âge 0.
    anchor = (âge, mcap en SOL connue à cet âge) : le flux du direct rate une partie des achats des premiers blocs
    (reconstitution ≈ 30 % trop basse, mesuré le 13/12) ; la réserve de départ est alors recalée pour que la mcap
    reconstituée à cet âge soit la bonne (même décalage pour tous les trades suivants)."""
    if not brut or not brut.get("trades"):
        return None
    k = CURVE_START[0] * CURVE_START[1]
    vtok = CURVE_START[1]
    ev = []
    wallets = brut.get("portefeuilles") or []
    for w, tok, *_ in brut.get("debut") or []:
        ev.append((-1.0, w, 1, None, float(tok)))
    for tr in brut["trades"]:
        age = tr[0]
        if len(tr) >= 6 and tr[5] is not None:                 # historique : temps au bloc près
            age = -1.0 + tr[5] * SLOT_SEC
        ev.append((age, tr[1], tr[2], tr[3], float(tr[4])))
    ev.sort(key=lambda x: x[0])
    if anchor and anchor[1] > 0:
        target = (k * SUPPLY / anchor[1]) ** 0.5            # réserve de tokens qui donne cette mcap
        bought = sum(side * tok for age, _w, side, _sol, tok in ev if age <= anchor[0])
        v0 = target + bought
        if v0 > 0:
            vtok = v0
    v_start = vtok
    trades = []
    for age, w, side, sol, tok in ev:
        vsol_before = k / vtok
        vtok = vtok - side * tok
        if vtok <= 0:
            break
        vsol_after = k / vtok
        if sol is None or sol <= 0:                             # SOL non fourni : déduit de la courbe
            sol = abs(vsol_after - vsol_before)
        mcap = vsol_after / vtok * SUPPLY
        trades.append((age, wallets[w] if isinstance(w, int) and w < len(wallets) else w, side, sol, mcap))
    out = build(trades, float(brut.get("age_fin") or 0), ouverture=k / v_start / v_start * SUPPLY,
                source=brut.get("source") or "historique")
    out["reconstituee"] = "recalee" if anchor else "oui"
    return out


def series(chart: dict, step: float = 1.0) -> list[float]:
    """Mcap à chaque seconde de 0 à age_fin (la dernière connue si pas de trade) : pour les variables de forme."""
    pts = {r[0]: r[1] for r in chart.get("s") or []}
    out, last = [], chart.get("ouverture") or start_mcap()
    for s in range(int(chart.get("age_fin") or 0)):
        last = pts.get(s, last)
        out.append(last)
    return out


def of_row(row: dict) -> dict | None:
    """Chart d'une ligne de outcomes.jsonl / historique.jsonl : enregistrée (direct depuis 2026.12.13-1), sinon
    reconstituée à partir des trades bruts (direct depuis le 08/12 : 45 s, recalée sur la photo à 45 s ; historique :
    45 s ou 3 min, complète au bloc près)."""
    c = row.get("chart")
    if c and c.get("s"):
        return c
    brut = row.get("brut") or {}
    if not brut:
        return None
    anchor = None
    if brut.get("source") == "direct":
        snap = (row.get("snapshots") or {}).get("45") or {}
        su = (row.get("context") or {}).get("sol_usd")
        if not snap.get("mcap_usd") or not su:
            return None                                       # sans recalage, la chart du direct est fausse
        anchor = (float(snap.get("age_photo") or 45), snap["mcap_usd"] / su)
    return from_brut(brut, anchor)
