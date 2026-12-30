"""Rattrapage (2026.12.31-2) : mesurer la copie d'un trader connu aussi pour les heures où le bot était éteint.

bot/kols.py écoute les wallets en direct : PC éteint = trades manqués. Ici, on relit après coup sur la blockchain
(historique groupé Helius, 10 crédits par appel) ce que le trader a fait depuis le dernier passage, 3 jours en
arrière au plus, et on refait la même copie fictive : achat COPY_SLOTS blocs (≈ 2 s) après son premier achat d'un
coin, vente autant de blocs après qu'il a revendu la moitié de son sac (30 min au plus), mêmes frais. Les lignes vont
dans le même fichier que le direct (`copies_wallets.jsonl`, avec `rattrapage: true`), jamais deux fois le même coin.
MODE FANTÔME : aucun achat, et le solde simulé n'est pas touché.

Budget : CATCHUP_CREDITS par jour, à part du plafond du direct. Une copie coûte 20 crédits : si tout ne tient pas dans
le budget, les coins sont tirés AU HASARD dans la période (prendre les plus récents ou les plus gros fausserait la
moyenne) et le total affiché ne porte que sur les coins mesurés.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from pathlib import Path

from . import credits
from .chainstream import decode_trade_events
from .kols import CURVE_END_PRICE, HOLD_MAX_SEC, MIN_BUY_SOL, KolWatch, round_trip

log = logging.getLogger(__name__)

TRADERS = ("decu",)             # demandé le 31/12/2026 ; chaque trader ajouté partage le même budget
USAGE = "rattrapage des copies (bot éteint)"
CATCHUP_CREDITS = 1_500         # par jour : ≈ 5 % de l'offre gratuite sur un mois
LOOKBACK_SEC = 3 * 86400
EVERY_SEC = 30 * 60
FIRST_RUN_SEC = 60              # laisse le bot démarrer
SLOT_SEC = 0.4
COPY_SLOTS = 5                  # ≈ 2 s, comme la copie en direct
PAGE = 100
CALL_COST = 10
COPY_COST = 2 * CALL_COST
MARGIN_SEC = 60                 # laisse le temps à l'historique d'être complet
CURVE_FULL_SOL = 114.9          # réserve de SOL d'une courbe terminée (migration)


def trades_of(entry: dict) -> list[dict]:
    """Trades de la bonding curve d'une transaction de l'historique groupé, dans l'ordre."""
    slot, bt = entry.get("slot"), entry.get("blockTime")
    out = []
    for e in decode_trade_events(((entry.get("meta") or {}).get("logMessages")) or []):
        vsol, vtok = e["vsol"] / 1e9, e["vtok"] / 1e6
        if slot and bt and 20 <= vsol <= 1000 and 1e6 <= vtok <= 1.2e9 and e["sol"] > 0 and e["tokens"] > 0:
            out.append({"mint": e["mint"], "wallet": e["user"], "buy": e["is_buy"], "sol": e["sol"] / 1e9,
                        "tok": e["tokens"] / 1e6, "vsol": vsol, "vtok": vtok, "slot": int(slot), "t": float(bt)})
    return out


def round_trips(trades: list[dict], since: float, until: float) -> list[dict]:
    """Premier aller-retour du trader sur chaque coin dont le premier achat tombe dans [since, until[ (mêmes règles que
    `KolWatch.on_trade`). `trades` commence avant `since` : un coin déjà acheté avant est donc reconnu et écarté."""
    coins: dict[str, dict] = {}
    for t in trades:
        c = coins.get(t["mint"])
        if c is None:
            if t["buy"] and t["sol"] < MIN_BUY_SOL:
                continue
            c = coins[t["mint"]] = {"mint": t["mint"], "ok": t["buy"], "t0": t["t"], "slot0": t["slot"], "sol": 0.0,
                                    "tok": 0.0, "vsol": 0.0, "vtok": 0.0, "slot1": None, "t1": None}
        if c["slot1"] is not None:
            continue
        if t["buy"]:
            c["sol"], c["tok"] = c["sol"] + t["sol"], c["tok"] + t["tok"]
            continue
        c["vsol"], c["vtok"] = c["vsol"] + t["sol"], c["vtok"] + t["tok"]
        if c["vtok"] >= c["tok"] / 2 and t["t"] - c["t0"] < HOLD_MAX_SEC:
            c["slot1"], c["t1"] = t["slot"], t["t"]
    return [c for c in coins.values() if c["ok"] and since <= c["t0"] < until]


class CatchUp:
    def __init__(self, kols: KolWatch, rpc, traders=TRADERS):
        self.kols, self.rpc, self.traders = kols, rpc, traders
        self.path = Path(kols.data) / "rattrapage_wallets.json" if kols.data else None
        self._stop = threading.Event()
        self.state = {"jour": "", "credits": 0, "jusqua": {}}
        try:
            self.state.update(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    # -------- budget
    def left(self, now: float) -> int:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        if self.state["jour"] != day:
            self.state["jour"], self.state["credits"] = day, 0
        return CATCHUP_CREDITS - self.state["credits"]

    def _save(self):
        if self.path is None:
            return
        try:
            self.path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            log.debug("rattrapage_wallets.json : %s", exc)

    def _call(self, address: str, order: str, filters: dict, token: str | None = None) -> dict:
        opts = {"transactionDetails": "full", "sortOrder": order, "limit": PAGE, "encoding": "jsonParsed",
                "maxSupportedTransactionVersion": 1, "commitment": "confirmed",
                "filters": {"status": "succeeded", **filters}}
        if token:
            opts["paginationToken"] = token
        with credits.usage(USAGE):
            res = self.rpc.call("getTransactionsForAddress", [address, opts]) or {}
        self.state["credits"] += CALL_COST              # un appel en échec n'est pas facturé
        return res

    # -------- lecture
    def _wallet(self, addresses: list[str], since: float, now: float) -> tuple[list[dict], float]:
        """(trades du trader, heure jusqu'à laquelle tout a été lu). Au plus la moitié du budget du jour."""
        out, read_to = [], now
        floor = self.left(now) - CATCHUP_CREDITS // 2
        for a in addresses:
            token, last = None, since
            while True:
                if self.left(now) - CALL_COST < floor:
                    read_to = min(read_to, last)
                    break
                res = self._call(a, "asc", {"blockTime": {"gte": int(since), "lte": int(now)}}, token)
                data = res.get("data") or []
                out += [t for e in data for t in trades_of(e) if t["wallet"] == a]
                token = res.get("paginationToken")
                if not data or not token:
                    break
                last = float(data[-1].get("blockTime") or last)
        out.sort(key=lambda t: t["slot"])               # tri stable : ordre d'exécution gardé dans un bloc
        return out, read_to

    def _price(self, mint: str, curve: str, filters: dict) -> tuple[float, bool] | None:
        """(prix en SOL, courbe terminée) après le dernier trade de la courbe qui passe le filtre."""
        for e in self._call(curve, "desc", filters).get("data") or []:
            tr = [t for t in trades_of(e) if t["mint"] == mint]
            if tr:
                full = tr[-1]["vsol"] >= CURVE_FULL_SOL
                return (CURVE_END_PRICE if full else tr[-1]["vsol"] / tr[-1]["vtok"]), full
        return None

    def _copy(self, name: str, c: dict) -> dict | None:
        from .creators import curve_address
        curve = curve_address(c["mint"])
        a = self._price(c["mint"], curve, {"slot": {"gte": c["slot0"], "lte": c["slot0"] + COPY_SLOTS}})
        if a is None or a[1]:                           # illisible, ou migré avant notre achat
            return None
        if c["slot1"] is not None:
            # comme en direct : on ne vend jamais avant d'avoir acheté (il a parfois tout revendu en 1 s)
            b = self._price(c["mint"], curve, {"slot": {"gte": c["slot0"], "lte": max(c["slot1"], c["slot0"] + 2)
                                                        + COPY_SLOTS}})
            held, why = (c["slot1"] - c["slot0"]) * SLOT_SEC, "revente"
            if held > 60:
                held = c["t1"] - c["t0"]
        else:
            b = self._price(c["mint"], curve, {"slot": {"gte": c["slot0"]},
                                               "blockTime": {"lte": int(c["t0"] + HOLD_MAX_SEC)}})
            held, why = float(HOLD_MAX_SEC), "30 min"
        if b is None:
            return None
        own = round(((c["vsol"] / c["vtok"]) / (c["sol"] / c["tok"]) - 1) * 100, 1) if c["vtok"] > 0 else None
        x = b[0] / a[0]
        return {"date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c["t0"])), "nom": name, "mint": c["mint"],
                "mise_sol": round(c["sol"], 3), "tenue_s": round(held, 1), "eux_pct": own, "copie_x": round(x, 4),
                "copie_pct": round(round_trip(x, self.kols.costs()), 1), "sortie": "migré" if b[1] else why,
                "rattrapage": True}

    # -------- un passage
    def run_once(self, now: float | None = None) -> int:
        now = now or time.time()
        n = 0
        for name in self.traders:
            w = next((w for w in self.kols.list if w["nom"] == name), None)
            if w is not None:                           # retiré de la liste par l'utilisateur : rien à faire
                n += self._run_trader(name, w["adresses"], now)
        return n

    def _run_trader(self, name: str, addresses: list[str], now: float) -> int:
        since = max(float(self.state["jusqua"].get(name) or 0), now - LOOKBACK_SEC)
        until = now - HOLD_MAX_SEC - MARGIN_SEC         # les copies plus récentes ne sont peut-être pas finies
        if until - since < 60 or self.left(now) < 2 * CALL_COST + COPY_COST:
            return 0
        try:
            trades, read_to = self._wallet(addresses, since - HOLD_MAX_SEC, now)
            until = min(until, read_to - HOLD_MAX_SEC)
            if until <= since:
                return 0
            coins = [c for c in round_trips(trades, since, until) if not self.kols.known(name, c["mint"])]
            total, n = len(coins), 0
            random.Random(int(since)).shuffle(coins)
            for c in coins:
                if self.left(now) < COPY_COST or self._stop.is_set():
                    break
                row = self._copy(name, c)
                if row is not None and self.kols.add_row(row):
                    n += 1
                self._stop.wait(0.2)                    # le bot en direct passe avant
            if self._stop.is_set():
                return n                                # arrêt en cours de route : la période sera relue
            self.state["jusqua"][name] = until
            if total:
                log.info("👑 Rattrapage de %s : %d copies mesurées sur %d coins manqués", name, n, total)
            return n
        finally:
            self._save()

    def status(self) -> dict:
        return {"traders": list(self.traders), "jusqua": dict(self.state["jusqua"]),
                "credits": self.state["credits"] if self.left(time.time()) is not None else 0,
                "plafond": CATCHUP_CREDITS}

    # -------- tâche de fond
    def start(self):
        if not credits.is_helius(getattr(self.rpc, "url", "")):
            return                                      # méthode propre à Helius
        threading.Thread(target=self._run, name="rattrapage", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(FIRST_RUN_SEC)
        while not self._stop.is_set():
            try:
                if self.kols.enabled():
                    self.run_once()
            except Exception as exc:
                # le message peut contenir l'adresse du RPC, donc la clé : jamais écrit tel quel
                log.warning("Rattrapage des copies remis à plus tard : %s", re.sub(r"api-key=[^\s&)'\"]+", "api-key=…", str(exc))[:200])
            self._stop.wait(EVERY_SEC)
