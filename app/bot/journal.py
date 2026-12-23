"""Journal des trades (CSV ouvrable dans Excel) + derniers trades gardés en mémoire pour l'interface."""
from __future__ import annotations

import csv
from collections import deque
from datetime import datetime
from pathlib import Path

FIELDS = ["date", "mode", "action", "symbol", "mint", "source", "raison", "sol", "tokens_raw",
          "multiple", "pnl_sol", "pnl_pct", "cash_apres_sol", "trade_ferme", "estime",
          "mcap_achat_usd", "mcap_vente_usd"]


class Journal:
    def __init__(self, path: Path, mode: str, tz):
        self.path = path
        self.mode = mode
        self.tz = tz
        self.recent: deque = deque(maxlen=200)
        self.fields = list(FIELDS)
        if not path.exists():
            with path.open("w", newline="", encoding="utf-8") as fh:
                csv.writer(fh, delimiter=";").writerow(FIELDS)
        else:
            with path.open(encoding="utf-8") as fh:
                reader = csv.DictReader(fh, delimiter=";")
                rows = list(reader)
                header = reader.fieldnames or []
            if header != FIELDS:
                self._upgrade(rows, header)
            for row in rows[-200:]:
                self.recent.append(row)

    def _upgrade(self, rows: list[dict], header: list[str]):
        """Ancien journal sans les nouvelles colonnes : on le réécrit avec toutes les colonnes."""
        try:
            tmp = self.path.with_suffix(".tmp")
            with tmp.open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=FIELDS, delimiter=";", extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k) or "" for k in FIELDS})
            tmp.replace(self.path)
        except OSError:          # fichier ouvert dans Excel, par exemple : on garde ses colonnes actuelles
            self.fields = header or list(FIELDS)

    def write(self, **row):
        row.setdefault("date", datetime.now(self.tz).strftime("%Y-%m-%d %H:%M:%S"))
        row.setdefault("mode", self.mode)
        out = {k: _fmt(row.get(k, "")) for k in FIELDS}
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=self.fields, delimiter=";", extrasaction="ignore").writerow(out)
        self.recent.append(out)

    def calendar(self, year: int, month: int) -> dict:
        """P&L réalisé jour par jour pour un mois (ventes uniquement), lu dans le fichier complet."""
        days: dict[int, dict] = {}
        prefix = f"{year:04d}-{month:02d}-"
        try:
            with self.path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh, delimiter=";"):
                    date = row.get("date") or ""
                    if not date.startswith(prefix) or row.get("action") == "ACHAT" or row.get("pnl_sol") in ("", None):
                        continue
                    d = days.setdefault(int(date[8:10]), {"pnl_sol": 0.0, "ventes": 0, "trades_fermes": 0,
                                                         "trades": []})
                    pnl = num(row.get("pnl_sol"))
                    d["pnl_sol"] += pnl
                    d["ventes"] += 1
                    d["trades_fermes"] += row.get("trade_ferme") == "oui"
                    d["trades"].append({"heure": date[11:16], "symbol": row.get("symbol"), "mint": row.get("mint"),
                                        "pnl_sol": round(pnl, 6), "raison": row.get("raison"),
                                        "mcap_achat_usd": num(row.get("mcap_achat_usd")) or None,
                                        "mcap_vente_usd": num(row.get("mcap_vente_usd")) or None})
        except OSError:
            pass
        for d in days.values():
            d["pnl_sol"] = round(d["pnl_sol"], 6)
        for day, st in self.daily().items():                  # % de réussite du jour
            if day.startswith(prefix) and int(day[8:10]) in days:
                days[int(day[8:10])].update(nb_trades=st["trades"], gagnants=st["gagnants"], taux=st["taux"])
        win = [d["pnl_sol"] for d in days.values() if d["pnl_sol"] > 0]
        loss = [d["pnl_sol"] for d in days.values() if d["pnl_sol"] < 0]
        return {"annee": year, "mois": month, "jours": days, "total_sol": round(sum(win) + sum(loss), 6),
                "jours_gagnants": len(win), "gains_sol": round(sum(win), 6),
                "jours_perdants": len(loss), "pertes_sol": round(sum(loss), 6)}

    def daily(self) -> dict[str, dict]:
        """Par jour (date de clôture du trade) : trades fermés, gagnants, % de réussite, P&L.
        Un trade = l'achat et toutes ses ventes (prise de profit partielle comprise)."""
        open_pnl: dict[str, float] = {}
        days: dict[str, dict] = {}
        try:
            with self.path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh, delimiter=";"):
                    mint = row.get("mint") or row.get("symbol") or "?"
                    if row.get("action") == "ACHAT":
                        open_pnl[mint] = 0.0
                        continue
                    open_pnl[mint] = open_pnl.get(mint, 0.0) + num(row.get("pnl_sol"))
                    if row.get("trade_ferme") != "oui":
                        continue
                    pnl = open_pnl.pop(mint, 0.0)
                    day = (row.get("date") or "")[:10]
                    d = days.setdefault(day, {"trades": 0, "gagnants": 0, "pnl_sol": 0.0})
                    d["trades"] += 1
                    d["gagnants"] += pnl > 0
                    d["pnl_sol"] += pnl
        except OSError:
            pass
        for d in days.values():
            d["taux"] = round(d["gagnants"] / d["trades"] * 100, 1) if d["trades"] else None
            d["pnl_sol"] = round(d["pnl_sol"], 6)
        return days

    def winrate(self, period_sec: float = 0) -> dict:
        """Trades fermés sur la période (date de la dernière vente) : gagnants, perdants, P&L.
        Un trade = un achat et toutes ses ventes (prise de profit partielle comprise)."""
        import time as _t
        since = _t.time() - period_sec if period_sec else 0
        open_pnl: dict[str, float] = {}
        closed = wins = 0
        pnl_total = 0.0
        try:
            with self.path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh, delimiter=";"):
                    mint = row.get("mint") or row.get("symbol") or "?"
                    if row.get("action") == "ACHAT":
                        open_pnl[mint] = 0.0
                        continue
                    open_pnl[mint] = open_pnl.get(mint, 0.0) + num(row.get("pnl_sol"))
                    if row.get("trade_ferme") != "oui":
                        continue
                    pnl = open_pnl.pop(mint, 0.0)
                    try:
                        when = _t.mktime(_t.strptime(row.get("date") or "", "%Y-%m-%d %H:%M:%S"))
                    except ValueError:
                        continue
                    if when < since:
                        continue
                    closed += 1
                    wins += pnl > 0
                    pnl_total += pnl
        except OSError:
            pass
        return {"trades": closed, "gagnants": wins, "taux": round(wins / closed * 100, 1) if closed else None,
                "pnl_sol": round(pnl_total, 6)}

    def trades_by_buy_reason(self, prefix: str) -> dict:
        """Trades fermés dont l'achat a une raison qui commence par `prefix` (ex. « IA » : achats du décideur)."""
        cost: dict[str, float] = {}
        pnl: dict[str, float] = {}
        out = []
        try:
            with self.path.open(encoding="utf-8") as fh:
                for row in csv.DictReader(fh, delimiter=";"):
                    mint = row.get("mint") or row.get("symbol") or "?"
                    if row.get("action") == "ACHAT":
                        cost.pop(mint, None)
                        pnl.pop(mint, None)
                        if (row.get("raison") or "").startswith(prefix):
                            cost[mint], pnl[mint] = abs(num(row.get("sol"))), 0.0
                        continue
                    if mint not in cost:
                        continue
                    pnl[mint] += num(row.get("pnl_sol"))
                    if row.get("trade_ferme") == "oui":
                        c, v = cost.pop(mint), pnl.pop(mint)
                        out.append((v, v / c * 100 if c > 0 else 0.0))
        except OSError:
            pass
        n = len(out)
        return {"trades": n, "pnl_sol": round(sum(v for v, _ in out), 6),
                "pnl_moyen_pct": round(sum(p for _, p in out) / n, 1) if n else None,
                "gagnants_pct": round(sum(v > 0 for v, _ in out) / n * 100, 1) if n else None}

    def clear(self):
        self.path.unlink(missing_ok=True)
        self.recent.clear()
        with self.path.open("w", newline="", encoding="utf-8") as fh:
            csv.writer(fh, delimiter=";").writerow(FIELDS)
        self.fields = list(FIELDS)


def _fmt(v):
    if isinstance(v, bool):
        return "oui" if v else "non"
    if isinstance(v, float):
        return f"{v:.8g}".replace(".", ",")
    if isinstance(v, int):
        return str(v)
    return "" if v is None else v


def num(v) -> float:
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return 0.0
