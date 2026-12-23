"""Journal du contexte de marché : toutes les 5 min, une ligne dans data/market.jsonl.

Sert plus tard à détecter que « la situation a changé » (périodes actives ou calmes, rugs en série…).
Tout vient de ce que le bot voit déjà : flux PumpPortal, prix du SOL, résultats du suivi après coup.
Rien n'est utilisé pour décider pour l'instant.

Champs :
- nouveaux_min      : tokens pump.fun créés par minute (sur 5 min), tous, pas seulement ceux observés
- migrations_h      : migrations sur la dernière heure
- trades_min        : achats/ventes reçus par minute (tokens suivis par le bot)
- sol_usd, sol_1h_pct : prix du SOL et variation sur 1 h
- suivis_3h, gagnants_3h_pct : coins dont le suivi après coup s'est terminé dans les 3 dernières heures
  (hors « mort » / introuvable) et part de gagnants. Décalé de 30 min : c'est ce qu'on sait à cet instant.
- net_3h_pct        : P&L net moyen (frais compris) qu'auraient donné ces coins avec les règles de sortie
- migres_6h, rugs_migres_6h_pct : migrés suivis sur 6 h et part finie sous x0,1 au bout de 30 min
"""
from __future__ import annotations

import json
import logging
import time
from collections import deque
from pathlib import Path

log = logging.getLogger(__name__)

EVERY_SEC = 300


class MarketContext:
    def __init__(self, path: Path | None = None, every_sec: float = EVERY_SEC):
        self.path = Path(path) if path else None
        self.every = every_sec
        self.creates: deque = deque(maxlen=50000)
        self.migrations: deque = deque(maxlen=20000)
        self.sol: deque = deque(maxlen=200)          # (horodatage, prix)
        self.last: dict = {}
        self._last_write = time.time()               # première ligne après 5 min de données

    # -------- alimentation par le moteur
    def note(self, kind: str, now: float | None = None):
        now = now or time.time()
        if kind == "create":
            self.creates.append(now)
        elif kind == "migrate":
            self.migrations.append(now)

    def note_sol(self, price: float, now: float | None = None):
        if price and price > 0:
            self.sol.append((now or time.time(), price))

    # -------- calcul
    @staticmethod
    def _since(dq: deque, limit: float) -> int:
        return sum(1 for t in reversed(dq) if t >= limit) if dq else 0

    def compute(self, now: float | None = None, outcomes: list[dict] | None = None, trades_min=None,
                extra: dict | None = None) -> dict:
        now = now or time.time()
        win = min(self.every, max(now - (self.creates[0] if self.creates else now), 60))
        ctx = {"date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "ts": round(now),
               "heure": time.localtime(now).tm_hour, "jour_semaine": time.localtime(now).tm_wday,
               "nouveaux_min": round(self._since(self.creates, now - win) / win * 60, 2),
               "migrations_h": self._since(self.migrations, now - 3600)}
        if trades_min is not None:
            ctx["trades_min"] = trades_min
        if self.sol:
            price = self.sol[-1][1]
            ctx["sol_usd"] = round(price, 2)
            old = next((p for t, p in self.sol if t >= now - 3900), None)
            if old and self.sol[0][0] <= now - 3000:
                ctx["sol_1h_pct"] = round((price / old - 1) * 100, 2)
        rows = outcomes or []
        recent = [r for r in rows if (r.get("checked_at") or 0) >= now - 3 * 3600
                  and r.get("verdict") in ("gagnant", "perdant", "incertain")]
        ctx["suivis_3h"] = len(recent)
        if recent:
            ctx["gagnants_3h_pct"] = round(sum(r["verdict"] == "gagnant" for r in recent) / len(recent) * 100, 1)
            nets = [r["net"]["pnl_pct"] for r in recent if isinstance(r.get("net"), dict)]
            if nets:
                ctx["net_3h_pct"] = round(sum(nets) / len(nets), 2)
        mig = [r for r in rows if (r.get("checked_at") or 0) >= now - 6 * 3600
               and str(r.get("source", "")).startswith("migr") and r.get("final_x") is not None]
        ctx["migres_6h"] = len(mig)
        if mig:
            ctx["rugs_migres_6h_pct"] = round(sum(r["final_x"] < 0.1 for r in mig) / len(mig) * 100, 1)
        ctx.update(extra or {})
        self.last = ctx
        return ctx

    def maybe_write(self, now: float, outcomes: list[dict] | None = None, trades_min=None,
                    extra: dict | None = None) -> dict | None:
        if now - self._last_write < self.every:
            return None
        self._last_write = now
        ctx = self.compute(now, outcomes, trades_min, extra)
        if self.path is not None:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ctx, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.debug("contexte de marché non écrit : %s", exc)
        return ctx

    def current(self) -> dict:
        """Dernier contexte calculé, sans date (copié dans chaque coin suivi)."""
        return {k: v for k, v in self.last.items() if k not in ("date",)}
