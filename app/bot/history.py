"""Historique : reconstruire, à partir de la blockchain, ce que le bot AURAIT vu sur un coin passé.

Pourquoi : le décideur IA (bot/decider.py) n'apprend que sur les coins que le bot a vus en direct depuis le 06/12
(photo à 20 s + trajectoire). L'historique lui donne des milliers de coins de plus, avec leur fin connue.

Deux façons de lire la blockchain (08/12/2026) :
- **historique groupé Helius** (`getTransactionsForAddress`, plan gratuit) si la réserve de l'historique le permet
  (bot/credits.py, 30 000 crédits par cycle) : 100 transactions complètes par appel (10 crédits), dans l'ordre
  d'exécution, sans les transactions échouées. Quelques secondes et ≈ 30 à 60 crédits par coin ;
- sinon le **RPC public gratuit** de Solana, très lent pour getTransaction (≈ 0,1 à 0,4 par seconde).

Pour chaque coin :
1. sa transaction de création et TOUTES ses transactions jusqu'à 45 s d'âge : trades (événements TradeEvent des
   journaux, comme le flux en direct), soldes, bundlers / snipers / insiders (même méthode que bot/prescreen.py) ;
2. la « photo » à 20 s et 45 s, calculée comme le moteur (bot/engine.py `_features`), y compris ce que le bot
   en direct ne voit que par la pré-analyse (achats du bloc de création) ;
3. la trajectoire fine : un point par tranche de 5 s pendant les 2 min qui suivent la décision (en direct : 10 min) ;
4. la suite par les bougies 1 min (GeckoTerminal, comme le suivi après coup) → pic, creux, verdict ; et par les
   signatures seules (activité : un coin sans aucune transaction après 2 min est « mort ») ;
5. en option, les portefeuilles liés au moment de la décision (bot/linked.py, soldes reconstitués). Coûteux, et
   ils n'écartent que 0,1 % des coins en direct (2 sur 2 340 au 07/12) : désactivés par défaut ;
6. les ventes du créateur pendant 30 min, et le prix 1, 5 et 15 min après chacune ;
7. le résultat net rejoué (bot/replay.py) pour les règles du profil et pour les 3 sorties de l'IA.

La ligne produite a le même format qu'une ligne de data/outcomes.jsonl (`snapshots`, `fine_path`, `path`, `net`…),
avec `source: "historique"` et `decision: "historique"`. Le moment de « décision » est l'âge de 20 s.

Limites connues (à garder en tête) :
- l'âge « 0 » du bot en direct est le moment où il reçoit la création (≈ 1 s après le bloc) : LATENCE_SEC ;
- le flux en direct commence quelques instants après la création : FLUX_DES_BLOCS ;
- « portefeuille neuf » est jugé sur son historique AVANT son achat (en direct : au moment de la vérification) ;
- la variable « portefeuilles gagnants » (smart) n'est pas reconstituée : la liste est tirée des résultats
  eux-mêmes (fuite), elle reste vide ;
- RPC public : un coin trop actif dans ses 45 premières secondes (> MAX_TX_45S transactions) est écarté ;
- depuis HISTORY_VERSION 2, l'achat du créateur n'est compté qu'une fois dans son solde (correction du moteur du
  08/12) ; les photos du direct enregistrées avant le 08/12 le comptent deux fois.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from pathlib import Path

from .chainstream import decode_trade_events
from .http import ApiError, RateLimitedClient
from .fresh import first_buyers, measure as fresh_measure
from .linked import BUSY_SOURCE_TXS, FRESH_TXS, MIN_HOLDER_PCT, TOP_N, _first_funder
from .outcomes import GECKO, NOT_TRACKED, analyse_candles
from .solana_rpc import SolanaRpc, token_deltas
from .tracker import PUMP_SUPPLY

log = logging.getLogger(__name__)

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
SLOT_SEC = 0.4
SNAP_AGES = (20, 45)
DECISION_AGE = 20
LATENCE_SEC = 1.0           # le bot en direct reçoit la création ≈ 1 s après le bloc (âge 0 = réception)
FLUX_DES_BLOCS = 0          # le flux en direct (commitment « confirmed ») voit aussi le bloc de création, achat du
                            # créateur compris (essai du 07/12 : achats et volume identiques seulement ainsi)
FUSION_PRESCREEN_SEC = 3.0  # la pré-analyse rend ses résultats ≈ 3 s après la réception
FINE_STEP_SEC = 5           # trajectoire fine : un point par tranche de 5 s…
FINE_WINDOW_SEC = 120       # … pendant les 2 min qui suivent la décision ; ensuite bougies 1 min + signatures
HORIZON_MIN = 30
MAX_SIG_PAGES = 60          # 60 000 transactions au plus pour remonter jusqu'à la création
MAX_TX_45S = 400            # RPC public seulement : au-delà, coin trop actif (l'historique groupé Helius n'a pas de limite)
BATCH_PAGE = 100            # historique groupé Helius : 100 transactions complètes = 10 crédits
MAX_BATCH_PAGES = 15        # 1 500 transactions au plus dans les 2 min 20 détaillées (150 crédits)…
MAX_BATCH_PAGES_45S = 40    # … sauf pour finir les 45 premières secondes (photos) : 4 000 transactions (400 crédits)
MAX_CREATOR_READS = 30      # transactions du créateur lues au plus (ventes du créateur)
BATCH_MIN_LEFT = 500        # réserve Helius minimale pour commencer un coin par l'historique groupé
MAX_EARLY_TX = 25           # comme bot/prescreen.py
CURVE_START = (30.0, 1_073_000_000.0)   # réserves virtuelles d'une courbe neuve (SOL, tokens)
HISTORY_VERSION = 4         # 2 (08/12) : créateur compté une fois, 2 min détaillées ; 3 (08/12) : trades bruts, photos
                            # à 90 s et 3 min, passé du créateur et des premiers acheteurs ; 4 (08/12) : portefeuilles
                            # neufs parmi les 20 premiers acheteurs dans chaque photo (bot/fresh.py)
LATE_AGES = (90, 180)       # photos supplémentaires (décision possible plus tard), historique groupé seulement
DETAIL_AGE = 185            # historique groupé : toutes les transactions lues jusqu'à cet âge (s)
FIRST_BUYERS = 10           # premiers acheteurs dont on lit le passé (RPC public, gratuit)
CREATOR_PAST_TXS = 100      # dernières transactions du créateur avant ce coin (historique groupé : 10 crédits)


class CoinSkipped(Exception):
    """Coin écarté (raison lisible) : on ne réessaie pas."""


# ---------------------------------------------------------------------------- lecture des transactions
def _sig_time(s: dict, create_slot: int, create_bt: float) -> float:
    """Heure d'une transaction : par le numéro de bloc (≈ 0,4 s) près de la création, bornée par son blockTime."""
    bt = s.get("blockTime")
    est = create_bt + (s["slot"] - create_slot) * SLOT_SEC
    if bt is None:
        return est
    return min(max(est, float(bt)), float(bt) + 0.999)


def _fee_payer(tx: dict) -> str:
    keys = (((tx or {}).get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    if not keys:
        return ""
    k0 = keys[0]
    return (k0.get("pubkey") if isinstance(k0, dict) else k0) or ""


def _is_create(tx: dict) -> bool:
    logs = ((tx or {}).get("meta") or {}).get("logMessages") or []
    return any(l.startswith("Program log: Instruction: Create") for l in logs)


def parse_tx(tx: dict, mint: str) -> dict:
    """{"trades": [...], "deltas": {propriétaire: variation}, "create": bool, "payer": str}"""
    meta = (tx or {}).get("meta") or {}
    trades = []
    for e in decode_trade_events(meta.get("logMessages") or []):
        if e["mint"] != mint:
            continue
        vsol, vtok = e["vsol"] / 1e9, e["vtok"] / 1e6
        if not (20 <= vsol <= 1000 and 1e6 <= vtok <= 1.2e9):
            continue
        trades.append({"side": "buy" if e["is_buy"] else "sell", "wallet": e["user"], "sol": e["sol"] / 1e9,
                       "tokens": e["tokens"] / 1e6, "vsol": vsol, "vtok": vtok})
    return {"trades": trades, "deltas": token_deltas(tx, mint), "create": _is_create(tx), "payer": _fee_payer(tx)}


# ---------------------------------------------------------------------------- photo « comme le moteur »
class LiveView:
    """Ce que le TokenState du moteur contiendrait à un instant donné (sans dépendre de l'horloge)."""

    def __init__(self, creator: str, curve_key: str, first_seen: float, dev_initial: float, vsol: float, vtok: float):
        self.creator, self.curve_key, self.first_seen = creator, curve_key, first_seen
        self.dev_initial = dev_initial
        self.dev_peak = dev_initial
        self.balances: dict[str, float] = {creator: dev_initial} if creator and dev_initial > 0 else {}
        self.trades: list[dict] = []
        self.vsol, self.vtok = vsol, vtok
        self.mcap_sol = vsol / vtok * PUMP_SUPPLY if vtok else 0.0
        self.mcap_history = [(first_seen, self.mcap_sol)]
        self.early: dict[str, float] = {}
        self.merged = False

    def apply(self, tr: dict, ts: float, balance: bool = True):
        """balance=False : trade compté (achats, volume, prix) sans toucher au solde — l'achat du créateur dans la
        transaction de création, déjà compté par « initialBuy » (comme bot/tracker.py depuis le 08/12)."""
        self.vsol, self.vtok = tr["vsol"], tr["vtok"]
        self.mcap_sol = self.vsol / self.vtok * PUMP_SUPPLY
        self.mcap_history.append((ts, self.mcap_sol))
        w = tr["wallet"]
        delta = tr["tokens"] if tr["side"] == "buy" else -tr["tokens"]
        if balance:
            self.balances[w] = max(0.0, self.balances.get(w, 0.0) + delta)
        if w == self.creator:
            self.dev_peak = max(self.dev_peak, self.balances.get(w, 0.0))
        self.trades.append({**tr, "ts": ts})

    def merge_early(self, early: dict[str, float]):
        self.early = dict(early)
        for w, b in early.items():
            if w not in self.balances:
                self.balances[w] = b
        self.merged = True

    def features(self, now: float, pre: dict, sol_usd: float) -> dict:
        buys = sells = 0
        bvol = svol = 0.0
        for t in self.trades:
            if t["side"] == "buy":
                buys, bvol = buys + 1, bvol + t["sol"]
            else:
                sells, svol = sells + 1, svol + t["sol"]
        ratio = buys / sells if sells else float(buys)
        early_set = set(self.early) if self.merged else set()
        buyers = {t["wallet"] for t in self.trades if t["side"] == "buy" and t["wallet"]} | early_set
        buyers.discard(self.creator)
        pcts = sorted((b / PUMP_SUPPLY * 100 for w, b in self.balances.items() if b > 0 and w != self.curve_key),
                      reverse=True)
        target, past = now - 30, self.mcap_history[0][1]
        for ts, m in self.mcap_history:
            if ts <= target:
                past = m
            else:
                break
        dev_bal = self.balances.get(self.creator, 0.0)
        f = {"dev_pct": round(self.dev_initial / 1e7, 2), "buyers": len(buyers), "buys": buys,
             "volume": round(bvol + svol, 2), "ratio": round(min(ratio, 99), 2),
             "mcap_usd": round(self.mcap_sol * sol_usd) if sol_usd > 0 and self.mcap_sol > 0 else None,
             "age": round(now - self.first_seen, 1), "snipe": False, "migrated": False,
             "sells": sells, "top10_pct": round(sum(pcts[:10]), 2), "max_wallet_pct": round(pcts[0] if pcts else 0.0, 2),
             "change30": round((self.mcap_sol / past - 1) * 100 if past > 0 and self.mcap_sol > 0 else 0.0, 1),
             "dev_sold_pct": round(max(0.0, (self.dev_peak - dev_bal) / self.dev_peak * 100) if self.dev_peak > 0 else 0.0, 1)}
        if self.merged:
            f.update({"bundle_pct": round(pre["bundle_pct"], 2), "insider_pct": round(pre["insider_pct"], 2),
                      "snipe_pct": round(pre["snipe_pct"], 2)})
        early = []
        for t in self.trades:
            if t["side"] == "buy" and t["wallet"] and t["wallet"] != self.creator and t["wallet"] not in early:
                early.append(t["wallet"])
                if len(early) >= 20:
                    break
        for w in early_set:
            if len(early) >= 20:
                break
            if w and w != self.creator and w not in early:
                early.append(w)
        f["early_wallets"] = early
        f["age_photo"] = f["age"]
        return f


# ---------------------------------------------------------------------------- prix du SOL
class SolPrice:
    """Prix du SOL en $ à une heure donnée : journal de marché du bot, sinon bougies 1 h publiques (Binance)."""

    def __init__(self, data_dir: Path, cache: dict | None = None):
        self.cache: dict[str, float] = dict(cache or {})
        self.client = RateLimitedClient("https://api.binance.com", min_interval_sec=1.0, timeout=15, retries=3)
        self.market: list[tuple[float, float]] = []
        try:
            with open(Path(data_dir) / "market.jsonl", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                        if d.get("sol_usd"):
                            self.market.append((float(d["ts"]), float(d["sol_usd"])))
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass

    def at(self, ts: float) -> float:
        hour = int(ts // 3600 * 3600)
        key = str(hour)
        if key in self.cache:
            return self.cache[key]
        near = [p for t, p in self.market if abs(t - ts) <= 1800]
        price = 0.0
        if near:
            price = sum(near) / len(near)
        else:
            try:
                rows = self.client.get("/api/v3/klines", params={"symbol": "SOLUSDT", "interval": "1h",
                                                                   "startTime": hour * 1000, "limit": 24})
                for r in rows or []:
                    self.cache[str(int(r[0]) // 1000)] = round((float(r[2]) + float(r[3])) / 2, 3)
                price = self.cache.get(key, 0.0)
            except (ApiError, ValueError, TypeError, IndexError) as exc:
                log.debug("prix du SOL introuvable (%s)", exc)
        if price > 0:
            self.cache[key] = round(price, 3)
        return price


# ---------------------------------------------------------------------------- RPC public + secours Helius
class PublicRpc:
    """RPC public de Solana, avec un débit qui s'adapte : il refuse vite (« Too many requests for a specific RPC
    call »), surtout getTransaction (mesuré le 07/12/2026 : ≈ 0,1 à 0,4 par seconde, les lots n'aident pas).
    Chaque méthode a son propre intervalle : doublé à chaque refus, réduit doucement après chaque succès."""

    def __init__(self, url: str = PUBLIC_RPC, min_interval: float = 0.34, max_wait: float = 600):
        import requests
        self.url, self.min_interval, self.max_wait = url, min_interval, max_wait
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json", "User-Agent": "memebot/1.0"})
        self.interval: dict[str, float] = defaultdict(lambda: 1.0)
        self.last: dict[str, float] = defaultdict(float)
        self.refused = 0
        self.tx_version = 0

    def call(self, method: str, params: list):
        import requests
        waited, deadline = 0.0, time.time() + self.max_wait
        while True:
            pause = self.last[method] + self.interval[method] - time.time()
            if pause > 0:
                time.sleep(pause)
            self.last[method] = time.time()
            try:
                r = self.session.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                      timeout=30)
                data = r.json() if r.status_code in (200, 429) else None
            except (requests.RequestException, ValueError) as exc:
                data, r = None, None
                err = str(exc)[:120]
            err_obj = (data or {}).get("error") if isinstance(data, dict) else None
            limited = (r is not None and r.status_code == 429) or (isinstance(err_obj, dict) and err_obj.get("code") == 429)
            if limited or data is None:
                self.refused += limited
                self.interval[method] = min(self.interval[method] * 2, 30.0)
                if time.time() > deadline:
                    raise ApiError(f"RPC public : {method} refusé trop longtemps")
                continue
            if err_obj:
                raise ApiError(f"RPC {method} : {err_obj}")
            self.interval[method] = max(self.min_interval, self.interval[method] * 0.93)
            return data.get("result")

    def get_signatures(self, address: str, limit: int = 100, before: str | None = None) -> list[dict]:
        opts = {"limit": limit, "commitment": "confirmed"}
        if before:
            opts["before"] = before
        return self.call("getSignaturesForAddress", [address, opts]) or []

    def get_transaction(self, sig: str):
        import re
        for _ in range(3):
            try:
                return self.call("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                          "maxSupportedTransactionVersion": self.tx_version}])
            except ApiError as exc:
                m = re.search(r"-32015.*?version \(?(\d+)\)?", str(exc), re.S)
                if not m or int(m.group(1)) <= self.tx_version:
                    raise
                self.tx_version = int(m.group(1))
        return None


class RpcSource:
    """RPC public d'abord ; Helius seulement en secours, et dans la réserve de l'historique (bot/credits.py)."""

    def __init__(self, public, helius: SolanaRpc | None = None, budget=None):
        self.public, self.helius, self.budget = public, helius, budget
        self.calls = defaultdict(int)          # par source
        self.by_method = defaultdict(int)
        self.credits = 0                       # crédits Helius dépensés (réserve de l'historique)
        self.batch_enabled = True              # historique groupé Helius permis (option --sans-groupe)

    def _pick(self, fn_name: str, *args, **kw):
        try:
            self.calls["public"] += 1
            return getattr(self.public, fn_name)(*args, **kw)
        except ApiError as exc:
            if self.helius is None or self.budget is None or not self.budget.allowed() or "refusé" not in str(exc):
                raise
            log.info("RPC public bloqué (%s) : secours Helius (%d crédits restants)", exc, self.budget.left())
            self.calls["helius"] += 1
            self.budget.spend(1)
            return getattr(self.helius, fn_name)(*args, **kw)

    def get_signatures(self, address: str, limit: int = 100, before: str | None = None, until: str | None = None):
        self.by_method["getSignaturesForAddress"] += 1
        if until is None:
            return self._pick("get_signatures", address, limit=limit, before=before)
        opts = {"limit": limit, "commitment": "confirmed", "until": until}
        if before:
            opts["before"] = before
        return self._pick("call", "getSignaturesForAddress", [address, opts]) or []

    def get_transaction(self, sig: str, helius: bool = False):
        """helius=True : directement par Helius (1 crédit), quand l'historique groupé est déjà utilisé pour ce coin."""
        self.by_method["getTransaction"] += 1
        if helius and self.batch_ok(1):
            self.calls["helius"] += 1
            self.budget.spend(1)
            self.credits += 1
            return self.helius.get_transaction(sig)
        return self._pick("get_transaction", sig)

    # -------- historique groupé Helius (getTransactionsForAddress)
    def batch_ok(self, need: int = BATCH_MIN_LEFT) -> bool:
        return (self.helius is not None and self.budget is not None and self.batch_enabled
                and self.budget.left() >= need)

    def batch(self, address: str, opts: dict) -> dict:
        """getTransactionsForAddress (méthode Helius, accessible au plan gratuit — essai du 08/12/2026) :
        jusqu'à 100 transactions COMPLÈTES par appel, dans l'ordre d'exécution, échecs filtrables. Coût (docs
        Helius) : 10 crédits par tranche de 100 transactions complètes ; 10 crédits pour une liste de signatures.
        Compté dans la réserve de l'historique."""
        self.by_method["getTransactionsForAddress"] += 1
        self.calls["helius"] += 1
        res = self.helius.call("getTransactionsForAddress", [address, opts]) or {}
        n = len(res.get("data") or [])
        cost = max(10, 10 * -(-n // 100)) if opts.get("transactionDetails") == "full" else 10
        self.budget.spend(cost)
        self.credits += cost
        return res


# ---------------------------------------------------------------------------- collecte d'un coin
class Collector:
    def __init__(self, rpc: RpcSource, cfg, sol: SolPrice, gecko: RateLimitedClient | None = None,
                 with_linked: bool = False):
        self.rpc, self.cfg, self.sol = rpc, cfg, sol
        self.gecko = gecko or RateLimitedClient(GECKO, min_interval_sec=4.0, timeout=20, retries=4)
        self.with_linked = with_linked
        self.allow_no_candles = False         # True : sans bougies, on se contente des 2 min détaillées
        self._txc: dict[str, dict | None] = {}
        # portefeuilles neufs, d'un coin à l'autre : w -> [neuf jusqu'à (horodatage), plus neuf à partir de]
        self._fresh_known: dict[str, list] = {}

    def _fresh_at(self, w: str, sig: str | None, t: float) -> bool | None:
        """Neuf au moment de son 1er achat (t) : au plus fresh_wallet_max_txs transactions, son achat compris
        (même seuil que la pré-analyse). Neuf à t → neuf avant ; pas neuf à t → plus jamais (cache sans lecture)."""
        k = self._fresh_known.get(w)
        if k is not None:
            if k[0] is not None and t <= k[0]:
                return True
            if k[1] is not None and t >= k[1]:
                return False
        if not sig:
            return None
        max_txs = int(self.cfg.prefilter.fresh_wallet_max_txs)
        try:
            hist = self.rpc.get_signatures(w, limit=max_txs + 1, before=sig)
        except ApiError:
            return None
        fresh = len(hist) + 1 <= max_txs
        k = self._fresh_known.setdefault(w, [None, None])
        if fresh:
            k[0] = max(k[0] or t, t)
        else:
            k[1] = min(k[1] or t, t)
        if len(self._fresh_known) > 200_000:
            self._fresh_known.clear()
        return fresh

    def _tx(self, sig: str, helius: bool = False) -> dict | None:
        if sig not in self._txc:
            try:
                self._txc[sig] = self.rpc.get_transaction(sig, helius=helius)
            except ApiError as exc:
                log.debug("transaction %s illisible : %s", sig[:8], exc)
                self._txc[sig] = None
        return self._txc[sig]

    # -------- chargement : historique groupé Helius si la réserve le permet, sinon RPC public
    def _signatures(self, mint: str) -> list[dict]:
        out, before = [], None
        for _ in range(MAX_SIG_PAGES):
            page = self.rpc.get_signatures(mint, limit=1000, before=before)
            if not page:
                break
            out.extend(page)
            if len(page) < 1000:
                return out
            before = page[-1]["signature"]
        raise CoinSkipped(f"plus de {MAX_SIG_PAGES * 1000} transactions : création hors d'atteinte")

    def _load(self, mint: str) -> dict:
        """→ {"cs": signature de création, "ctx": sa transaction, "timed": [(signature, heure)] de TOUTES les
        transactions réussies jusqu'à l'horizon, "mode": "groupé" | "public", "detail_end": heure jusqu'à laquelle
        toutes les transactions sont déjà lues (groupé) ou None (public : lues à la demande)}."""
        if self.rpc.batch_ok():
            return self._load_batch(mint)
        return self._load_public(mint)

    def _load_public(self, mint: str) -> dict:
        sigs = self._signatures(mint)
        # ordre chronologique : bloc croissant ; dans un bloc, le RPC rend du plus récent au plus ancien
        order = {s["signature"]: i for i, s in enumerate(sigs)}
        sigs = sorted(sigs, key=lambda s: (s["slot"], -order[s["signature"]]))
        ok = [s for s in sigs if not s.get("err")]
        if not ok:
            raise CoinSkipped("aucune transaction réussie")
        first_slot = ok[0]["slot"]
        create = None
        for s in [s for s in ok if s["slot"] <= first_slot + 2]:
            tx = self._tx(s["signature"])
            if tx is not None and _is_create(tx):
                create = (s, tx)
                break
        if create is None:
            raise CoinSkipped("transaction de création introuvable")
        cs, ctx = create
        create_bt = float(cs.get("blockTime") or 0)
        if not create_bt:
            raise CoinSkipped("heure de création inconnue")
        timed = [(s, _sig_time(s, cs["slot"], create_bt)) for s in ok if s["slot"] >= cs["slot"]]
        return {"cs": cs, "ctx": ctx, "timed": timed, "mode": "public", "detail_end": None}

    def _load_batch(self, mint: str) -> dict:
        """Historique groupé Helius : toutes les transactions réussies des 2 min 20 premières (décision à 20 s
        + 2 min détaillées), complètes, dans l'ordre d'exécution ; puis les seules signatures jusqu'à 30 min."""
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": BATCH_PAGE, "encoding": "jsonParsed",
                "maxSupportedTransactionVersion": 1, "commitment": "confirmed", "filters": {"status": "succeeded"}}
        entries: list[dict] = []
        token, cut, passed = None, None, False
        for page in range(1, MAX_BATCH_PAGES_45S + 1):
            res = self.rpc.batch(mint, dict(opts, paginationToken=token) if token else opts)
            data = res.get("data") or []
            entries.extend(data)
            if cut is None and entries:
                bt0 = float(entries[0].get("blockTime") or 0)
                cut = bt0 + LATENCE_SEC + max(DECISION_AGE + FINE_WINDOW_SEC, DETAIL_AGE) + 1
                cut45 = bt0 + LATENCE_SEC + SNAP_AGES[1] + 1
            token = res.get("paginationToken")
            if not data or not token:
                token = None
                break
            last_bt = float(data[-1].get("blockTime") or 0)
            if last_bt > cut:
                passed = True
                break
            if page >= MAX_BATCH_PAGES and last_bt > cut45:      # coin très actif : 45 s complètes, la suite en bougies
                break
        if not entries:
            raise CoinSkipped("aucune transaction réussie")
        sigl = []
        for e in entries:
            sig = (((e.get("transaction") or {}).get("signatures")) or [""])[0]
            self._txc[sig] = e                    # même forme qu'une réponse de getTransaction
            sigl.append({"signature": sig, "slot": e["slot"], "blockTime": e.get("blockTime"), "err": None})
        cs, ctx = sigl[0], entries[0]
        if not _is_create(ctx):
            raise CoinSkipped("transaction de création introuvable")
        create_bt = float(cs.get("blockTime") or 0)
        if not create_bt:
            raise CoinSkipped("heure de création inconnue")
        timed = [(s, _sig_time(s, cs["slot"], create_bt)) for s in sigl]
        if token is None or passed:
            detail_end = float("inf") if token is None else cut      # tout est lu jusqu'à la coupure (ou tout court)
        else:
            detail_end = timed[-1][1]                                 # plafond de pages atteint
        end = int(create_bt + LATENCE_SEC + DECISION_AGE + HORIZON_MIN * 60)
        if token is not None and float(sigl[-1]["blockTime"] or 0) < end:   # la suite : signatures seules
            sopts = {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1000, "commitment": "confirmed",
                     "filters": {"status": "succeeded", "slot": {"gt": sigl[-1]["slot"]}, "blockTime": {"lte": end}}}
            stoken = None
            for _ in range(3):
                res = self.rpc.batch(mint, dict(sopts, paginationToken=stoken) if stoken else sopts)
                for s in res.get("data") or []:
                    if not s.get("err"):
                        timed.append((s, _sig_time(s, cs["slot"], create_bt)))
                stoken = res.get("paginationToken")
                if not stoken:
                    break
        return {"cs": cs, "ctx": ctx, "timed": timed, "mode": "groupé", "detail_end": detail_end}

    def raw_only(self, mint: str, upto_age: float = SNAP_AGES[1]) -> dict:
        """Trades bruts seuls des `upto_age` premières secondes (compléter une ligne d'historique collectée avant la
        version 3), par l'historique groupé Helius : ≈ 10 crédits par tranche de 100 transactions réussies."""
        if not self.rpc.batch_ok(need=50):
            raise RuntimeError("réserve Helius de l'historique épuisée")
        self._txc = {}
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": BATCH_PAGE, "encoding": "jsonParsed",
                "maxSupportedTransactionVersion": 1, "commitment": "confirmed", "filters": {"status": "succeeded"}}
        entries: list[dict] = []
        token, cut, complete = None, None, False
        for _page in range(MAX_BATCH_PAGES_45S):
            res = self.rpc.batch(mint, dict(opts, paginationToken=token) if token else opts)
            data = res.get("data") or []
            entries.extend(data)
            if cut is None and entries:
                cut = float(entries[0].get("blockTime") or 0) + LATENCE_SEC + upto_age + 1
            token = res.get("paginationToken")
            if not data or not token or float(data[-1].get("blockTime") or 0) > cut:
                complete = True
                break
        if not entries:
            raise CoinSkipped("aucune transaction réussie")
        if not complete:
            raise CoinSkipped(f"plus de {MAX_BATCH_PAGES_45S * BATCH_PAGE} transactions en {upto_age:g} s")
        ctx = entries[0]
        if not _is_create(ctx):
            raise CoinSkipped("transaction de création introuvable")
        sigl = [{"signature": (((e.get("transaction") or {}).get("signatures")) or [""])[0], "slot": e["slot"],
                 "blockTime": e.get("blockTime"), "err": None} for e in entries]
        cs = sigl[0]
        create_slot, create_bt = cs["slot"], float(cs.get("blockTime") or 0)
        creator = _fee_payer(ctx)
        cparsed = parse_tx(ctx, mint)
        curve_key = max(cparsed["deltas"], key=lambda o: cparsed["deltas"][o]) if cparsed["deltas"] else ""
        if curve_key and cparsed["deltas"][curve_key] < PUMP_SUPPLY * 0.5:
            curve_key = ""
        first_seen = create_bt + LATENCE_SEC
        upto = first_seen + upto_age
        parsed = []
        for s, e in zip(sigl, entries):
            t = _sig_time(s, create_slot, create_bt)
            if t <= upto:
                parsed.append((s, t, cparsed if s is cs else parse_tx(e, mint)))
        brut = raw_trades(parsed, first_seen, create_slot, creator, curve_key, upto)
        brut["complete_apres_coup"] = time.strftime("%Y-%m-%d")
        return brut

    def collect(self, mint: str, symbol: str = "?") -> dict:
        self._txc = {}
        ld = self._load(mint)
        cs, ctx, timed, batch = ld["cs"], ld["ctx"], ld["timed"], ld["mode"] == "groupé"
        create_slot, create_bt = cs["slot"], float(cs["blockTime"])
        creator = _fee_payer(ctx)
        cparsed = parse_tx(ctx, mint)
        curve_key = max(cparsed["deltas"], key=lambda o: cparsed["deltas"][o]) if cparsed["deltas"] else ""
        if curve_key and cparsed["deltas"][curve_key] < PUMP_SUPPLY * 0.5:
            curve_key = ""
        first_seen = create_bt + LATENCE_SEC
        t20, t45 = first_seen + SNAP_AGES[0], first_seen + SNAP_AGES[1]
        early45 = [(s, t) for s, t in timed if t <= t45]
        if not batch and len(early45) > MAX_TX_45S:
            raise CoinSkipped(f"{len(early45)} transactions en 45 s : coin trop actif pour le RPC public")
        if batch and ld["detail_end"] < t45:
            raise CoinSkipped(f"plus de {MAX_BATCH_PAGES_45S * BATCH_PAGE} transactions en 45 s")

        # toutes les transactions jusqu'à 45 s (RPC public) ou 3 min (historique groupé : déjà lues)
        upto = t45
        if batch:
            upto = min(ld["detail_end"], first_seen + max(LATE_AGES))
        parsed: list[tuple[dict, float, dict]] = []
        for s, t in (early45 if not batch else [(s, t) for s, t in timed if t <= upto]):
            tx = self._tx(s["signature"])
            if tx is None:
                continue
            parsed.append((s, t, cparsed if s["signature"] == cs["signature"] else parse_tx(tx, mint)))

        # créateur : achat initial dans la transaction de création (« initialBuy » du flux de création)
        dev_initial = sum(tr["tokens"] for tr in cparsed["trades"] if tr["side"] == "buy" and tr["wallet"] == creator)
        last_c = cparsed["trades"][-1] if cparsed["trades"] else None
        vsol0, vtok0 = (last_c["vsol"], last_c["vtok"]) if last_c else CURVE_START

        pre = self._prescreen(parsed, create_slot, creator, curve_key)
        # Deux vues : `view` = le moteur corrigé (08/12 : l'achat du créateur, déjà compté par « initialBuy », n'est
        # plus ajouté une 2e fois quand le flux le renvoie) ; `old` = le moteur d'avant, pour comparer aux photos
        # du direct enregistrées avant la correction (essai seulement, pas écrit dans la ligne).
        view = LiveView(creator, curve_key, first_seen, dev_initial, vsol0, vtok0)
        old = LiveView(creator, curve_key, first_seen, dev_initial, vsol0, vtok0)
        stream, init_done = [], False
        for s, t, p in parsed:
            if s["slot"] < create_slot + FLUX_DES_BLOCS:
                continue
            for tr in p["trades"]:
                init = (not init_done and s["signature"] == cs["signature"] and tr["side"] == "buy"
                        and tr["wallet"] == creator and dev_initial > 0)
                init_done = init_done or init
                stream.append((t, tr, init))
        stream.sort(key=lambda x: x[0])
        late = [(first_seen + a, "snap", a) for a in LATE_AGES if batch and first_seen + a <= upto]
        events = [(first_seen + FUSION_PRESCREEN_SEC, "merge", None)] + [(t, "trade", (tr, i)) for t, tr, i in stream] \
            + [(t20, "snap", 20), (t45, "snap", 45)] + late
        events.sort(key=lambda e: (e[0], {"trade": 0, "merge": 1, "snap": 2}[e[1]]))
        sol20 = self.sol.at(t20)
        if sol20 <= 0:
            raise RuntimeError("prix du SOL introuvable")
        snaps: dict[str, dict] = {}
        snaps_old: dict[str, dict] = {}
        snap_first: dict[str, tuple[list, dict]] = {}     # photo -> (20 premiers acheteurs, leurs soldes)
        for ts, kind, x in events:
            if kind == "trade":
                view.apply(x[0], ts, balance=not x[1])
                old.apply(x[0], ts)
            elif kind == "merge":
                view.merge_early(pre["early_balances"])
                old.merge_early(pre["early_balances"])
            else:
                snaps[str(x)] = view.features(ts, pre, sol20)
                # comme le moteur : achats des premiers blocs (pré-analyse), puis le flux ; sans créateur ni bundlers
                order = (list(view.early) if view.merged else []) +                     [t["wallet"] for t in view.trades if t["side"] == "buy" and t["wallet"]]
                first = first_buyers(order, creator, pre["bundlers"], exclude=(curve_key,))
                snap_first[str(x)] = (first, {w: view.balances.get(w, 0.0) for w in first})
                if x in SNAP_AGES:
                    snaps_old[str(x)] = old.features(ts, pre, sol20)
        stream = [(t, tr) for t, tr, _i in stream]
        first_buy: dict[str, tuple[str, float]] = {}
        for s, t, p in parsed:
            for tr in p["trades"]:
                if tr["side"] == "buy" and tr["wallet"]:
                    first_buy.setdefault(tr["wallet"], (s["signature"], t))
        fresh: dict[str, bool | None] = {}
        for a, (first, bal) in snap_first.items():
            for w in first:
                if w not in fresh:
                    sig, t = first_buy.get(w, (pre["first_sig"].get(w), first_seen))
                    fresh[w] = self._fresh_at(w, sig, t)
            snaps[a].update(fresh_measure(first, bal, fresh))
        brut = raw_trades(parsed, first_seen, create_slot, creator, curve_key, upto)
        brut["premiers_acheteurs"] = self._buyers_past(parsed, brut, creator, curve_key)

        # prix réel (toutes transactions) à 20 s : sert à la trajectoire ; prix « vu par le bot » : à la référence
        p_live20 = view_price_at(stream, t20, vsol0, vtok0)
        ref_mcap = snaps["20"]["mcap_usd"] or 0
        linked = self._linked(parsed, t20, creator, curve_key) if self.with_linked else None
        if linked is not None and linked.get("ok"):
            for a in ("20", "45"):
                snaps[a]["linked_pct"], snaps[a]["fresh_pct"] = linked["max_group_pct"], linked["fresh_pct"]

        fine, mig_seen = self._fine_path(timed, t20, p_live20, mint, ld["detail_end"])
        candles, pools = self._candles(mint, t20, curve_key)
        res = None
        if candles:
            try:
                res = analyse_candles(candles, t20, ref_mcap, self.cfg.exit.stop_loss_pct, self.cfg.exit.take_profit_multiple)
                res["path_source"] = "geckoterminal"
            except ValueError:
                res = None
        active_after = any(t > t20 + FINE_WINDOW_SEC for _s, t in timed)
        if res is None and active_after and not mig_seen:
            # GeckoTerminal indisponible (quota partagé avec le bot en direct) : bougies reconstituées, minute par
            # minute, avec la dernière transaction de chaque minute active (≤ 30 lectures ; 1 crédit chacune en groupé)
            try:
                sparse = self._sparse_candles(mint, timed, t20, sol20, batch)
                res = analyse_candles(sparse, t20, ref_mcap, self.cfg.exit.stop_loss_pct, self.cfg.exit.take_profit_multiple)
                res["path_source"] = "lectures 1/min"
            except ValueError:
                res = None
        if res is None:
            if active_after and not mig_seen and not self.allow_no_candles:
                # sans bougies, la suite (après 2 min) est inconnue : on réessaiera plus tard
                raise RuntimeError("bougies GeckoTerminal indisponibles et coin encore actif après 2 min")
            res = _analyse_fine(fine, ref_mcap, self.cfg.exit.stop_loss_pct, self.cfg.exit.take_profit_multiple)
        creator_sells = self._creator_sells(mint, creator, cs, timed, t20, fine, res, batch)

        reasons = []
        limit = self.cfg.safety.max_linked_pct
        if linked and linked.get("ok") and linked["max_group_pct"] > limit:
            g = linked["groups"][0]
            reasons.append(f"portefeuilles liés : {len(g['wallets'])} portefeuilles financés par la même source "
                           f"détiennent {g['pct']:.1f} % (max {limit:g} %)")
        migrated = mig_seen or any(p.get("dex") not in ("pump-fun", "pumpfun", None) for p in pools)
        ends = _fin(res, migrated, quiet=not active_after)
        entry = {
            "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t20)), "mint": mint, "symbol": symbol,
            "decision": "historique", "reasons": reasons, "profile": "", "source": "historique",
            "ref_mcap_usd": round(ref_mcap), "stop_pct": self.cfg.exit.stop_loss_pct,
            "tp_multiple": self.cfg.exit.take_profit_multiple, "horizon_min": HORIZON_MIN,
            "features": dict(snaps["20"], age=float(DECISION_AGE)), "checked_at": round(time.time()),
            **res, "snapshots": snaps, "fine_path": fine, "context": {"sol_usd": sol20},
            "historique": {
                "creation": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(create_bt)), "creation_slot": create_slot,
                "createur": creator, "courbe": curve_key, "transactions": len(timed), "tx_45s": len(early45),
                "bundlers": sorted(pre["bundlers"]), "snipers": sorted(pre["snipers"]), "insiders": sorted(pre["insiders"]),
                "lies": linked, "ventes_createur": creator_sells, "fin": ends, "migre": migrated,
                "lecture": ld["mode"], "version": HISTORY_VERSION,
                "passe_createur": self._creator_past(creator, cs, create_bt, batch),
            },
            "brut": brut,
            "_ancien_moteur": snaps_old,          # retiré par tools/historique.py (comparaison avec le direct)
        }
        return entry

    # -------- pré-analyse (bot/prescreen.py, sur les transactions déjà lues)
    def _prescreen(self, parsed, create_slot: int, creator: str, curve_key: str) -> dict:
        p = self.cfg.prefilter
        window = max(1, int(round(p.snipe_window_sec / SLOT_SEC)))
        early = [(s, t, x) for s, t, x in parsed if create_slot <= s["slot"] <= create_slot + window][:MAX_EARLY_TX]
        bal: dict[str, float] = {}
        first_sig: dict[str, str] = {}
        bundlers, snipers = set(), set()
        btok = stok = 0.0
        for s, _t, x in early:
            for owner, delta in x["deltas"].items():
                if delta <= 0 or owner in (curve_key, creator) or delta >= PUMP_SUPPLY * 0.5:
                    continue
                bal[owner] = bal.get(owner, 0.0) + delta
                first_sig.setdefault(owner, s["signature"])
                if s["slot"] == create_slot:
                    bundlers.add(owner)
                    btok += delta
                else:
                    snipers.add(owner)
                    stok += delta
        snipers -= bundlers
        insiders = set(bundlers)
        cands = sorted((w for w in bal if w not in bundlers), key=lambda w: bal[w], reverse=True)[:p.insider_check_wallets]
        for w in cands:
            try:
                hist = self.rpc.get_signatures(w, limit=p.fresh_wallet_max_txs + 1, before=first_sig[w])
            except ApiError:
                continue
            if len(hist) + 1 <= p.fresh_wallet_max_txs:       # + son achat sur ce coin
                insiders.add(w)
        return {"early_balances": bal, "bundlers": bundlers, "snipers": snipers, "insiders": insiders,
                "bundle_pct": btok / PUMP_SUPPLY * 100, "snipe_pct": stok / PUMP_SUPPLY * 100,
                "insider_pct": sum(bal.get(w, 0.0) for w in insiders) / PUMP_SUPPLY * 100,
                "first_sig": first_sig}

    # -------- portefeuilles liés à 20 s (bot/linked.py, soldes reconstitués)
    def _linked(self, parsed, t20: float, creator: str, curve_key: str) -> dict:
        hold: dict[str, float] = defaultdict(float)
        first_sig: dict[str, str] = {}
        for s, t, x in parsed:
            if t > t20:
                break
            for owner, d in x["deltas"].items():
                hold[owner] += d
                if d > 0:
                    first_sig.setdefault(owner, s["signature"])
        holders = {}
        for w, amt in sorted(hold.items(), key=lambda kv: -kv[1])[:TOP_N]:
            pct = amt / PUMP_SUPPLY * 100
            if w == curve_key or pct >= 50 or pct < MIN_HOLDER_PCT:
                continue
            holders[w] = pct
        try:
            funder: dict[str, str] = {}
            fresh_pct = 0.0
            for w, pct in holders.items():
                sig = first_sig.get(w)
                before = self.rpc.get_signatures(w, limit=100, before=sig) if sig else []
                n = len(before) + 1
                if n < FRESH_TXS:
                    fresh_pct += pct
                if n >= 100:
                    continue
                oldest = before[-1]["signature"] if before else sig
                src = _first_funder(self._tx(oldest), w) if oldest else None
                if src:
                    funder[w] = src
            by_src: dict[str, list] = defaultdict(list)
            for w, src in funder.items():
                by_src[src].append(w)
            groups = []
            for src, ws in by_src.items():
                members = set(ws) | ({src} if src in holders else set())
                if len(members) < 2:
                    continue
                if src not in holders and len(self.rpc.get_signatures(src, limit=BUSY_SOURCE_TXS)) >= BUSY_SOURCE_TXS:
                    continue
                groups.append({"source": src, "wallets": sorted(members),
                               "pct": round(sum(holders.get(m, 0.0) for m in members), 2)})
            groups.sort(key=lambda g: -g["pct"])
            return {"ok": True, "max_group_pct": groups[0]["pct"] if groups else 0.0, "groups": groups[:3],
                    "fresh_pct": round(fresh_pct, 2), "holders": len(holders)}
        except ApiError as exc:
            return {"ok": False, "error": str(exc)[:120]}

    # -------- trajectoire fine : une transaction par tranche de 5 s, pendant 2 min (ensuite : bougies 1 min)
    def _fine_path(self, timed, t20: float, p0: float, mint: str, detail_end: float | None = None) -> tuple[list, bool]:
        """detail_end : historique groupé, transactions déjà lues jusque-là (au-delà, pas de lecture)."""
        buckets: dict[int, list] = {}
        for s, t in timed:
            if t20 < t <= t20 + FINE_WINDOW_SEC and (detail_end is None or t <= detail_end):
                buckets.setdefault(int((t - t20) // FINE_STEP_SEC), []).append((s, t))
        pts = [[0, 1.0]]
        migrated = False
        last_x = 1.0
        for b in sorted(buckets):
            for s, t in reversed(buckets[b][-2:]):       # la dernière transaction de la tranche (sinon l'avant-dernière)
                tx = self._tx(s["signature"])
                if tx is None:
                    continue
                logs = ((tx.get("meta") or {}).get("logMessages") or [])
                if any("Instruction: Migrate" in l for l in logs):
                    migrated = True
                tr = parse_tx(tx, mint)["trades"]
                if tr and p0 > 0:
                    last_x = (tr[-1]["vsol"] / tr[-1]["vtok"]) / p0
                    pts.append([round(t - t20, 1), round(last_x, 4)])
                    break
            if migrated:
                break
        end = FINE_WINDOW_SEC if detail_end is None else min(FINE_WINDOW_SEC, detail_end - t20)
        if not migrated and pts[-1][0] < end:
            pts.append([round(end, 1), round(last_x, 4)])          # plus de trade : prix inchangé (comme en direct)
        return pts, migrated

    # -------- bougies 1 min (comme bot/outcomes.py)
    def _candles(self, mint: str, t0: float, curve_key: str) -> tuple[list, list]:
        try:
            data = self.gecko.get(f"/networks/solana/tokens/{mint}/pools")
            pools = [{"address": (d.get("attributes") or {}).get("address"),
                      "dex": (((d.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id")}
                     for d in data.get("data") or []]
            pools = [p for p in pools if p["address"]]
            if not pools and curve_key:
                pools = [{"address": curve_key, "dex": None}]
            candles: dict[int, list] = {}
            for p in pools[:2]:
                d = self.gecko.get(f"/networks/solana/pools/{p['address']}/ohlcv/minute",
                                   params={"aggregate": 1, "limit": HORIZON_MIN + 5, "currency": "usd", "token": "base",
                                           "before_timestamp": int(t0 + HORIZON_MIN * 60 + 60)})
                for c in ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []:
                    ts = int(c[0])
                    if ts in candles:
                        o = candles[ts]
                        candles[ts] = [ts, o[1], max(o[2], c[2]), min(o[3], c[3]), c[4], o[5] + c[5]]
                    else:
                        candles[ts] = [ts, *c[1:6]]
            end = t0 + HORIZON_MIN * 60 + 60
            return [c for c in candles.values() if c[0] <= end], pools
        except ApiError as exc:
            log.debug("bougies introuvables pour %s : %s", mint[:8], exc)
            return [], []

    # -------- passé du créateur et des premiers acheteurs
    def _creator_past(self, creator: str, cs: dict, create_bt: float, batch: bool) -> dict:
        """Avant ce coin : nombre de transactions du créateur (≤ 1 000) et âge de son portefeuille (RPC public) ;
        historique groupé : ses lancements de coins parmi ses 100 dernières transactions (heures avant, mint)."""
        out: dict = {}
        if not creator:
            return out
        try:
            sigs = self.rpc.get_signatures(creator, limit=1000, before=cs["signature"])
            out["tx_avant"] = len(sigs)
            if sigs and len(sigs) < 1000 and sigs[-1].get("blockTime"):
                out["age_h"] = round((create_bt - float(sigs[-1]["blockTime"])) / 3600, 2)
        except ApiError:
            pass
        if batch and self.rpc.batch_ok(50):
            try:
                res = self.rpc.batch(creator, {
                    "transactionDetails": "full", "sortOrder": "desc", "limit": CREATOR_PAST_TXS,
                    "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed",
                    "filters": {"status": "succeeded", "blockTime": {"lt": int(create_bt)}}})
                data = res.get("data") or []
                launches = []
                for e in data:
                    if _is_create(e) and _fee_payer(e) == creator:
                        launches.append([round((create_bt - float(e.get("blockTime") or create_bt)) / 3600, 3),
                                         _created_mint(e)])
                out["txs_lus"] = len(data)
                out["lancements"] = launches[:40]
                if len(data) >= CREATOR_PAST_TXS and data[-1].get("blockTime"):
                    out["fenetre_h"] = round((create_bt - float(data[-1]["blockTime"])) / 3600, 2)
            except ApiError as exc:
                log.debug("passé du créateur illisible : %s", exc)
        return out

    def _buyers_past(self, parsed, brut: dict, creator: str, curve_key: str) -> list:
        """Les FIRST_BUYERS premiers acheteurs : [index dans brut.portefeuilles, âge de leur 1er achat (s),
        transactions avant (≤ 1 000), âge du portefeuille (h, None si ≥ 1 000 transactions)]. RPC public."""
        index = {w: i for i, w in enumerate(brut["portefeuilles"])}
        first: dict[str, tuple[str, float]] = {}
        first_seen = brut["t0"]
        for s, t, p in parsed:
            for tr in p["trades"]:
                w = tr["wallet"]
                if tr["side"] == "buy" and w and w not in (creator, curve_key) and w not in first:
                    first[w] = (s["signature"], t)
            if len(first) >= FIRST_BUYERS:
                break
        out = []
        for w, (sig, t) in list(first.items())[:FIRST_BUYERS]:
            try:
                sigs = self.rpc.get_signatures(w, limit=1000, before=sig)
            except ApiError:
                continue
            age_h = None
            if len(sigs) < 1000:
                old = sigs[-1].get("blockTime") if sigs else None
                age_h = round((t - float(old)) / 3600, 2) if old else 0.0
            out.append([index.get(w, -1), round(t - first_seen, 2), len(sigs), age_h])
        return out

    # -------- bougies reconstituées (secours de GeckoTerminal)
    def _sparse_candles(self, mint: str, timed, t20: float, sol_usd: float, batch: bool) -> list:
        """Minute entièrement lue (2 min détaillées) : vraie bougie ; sinon la dernière transaction de la minute
        (ouverture = haut = bas = clôture : le pic entre deux lectures est sous-estimé)."""
        by_min: dict[int, list] = {}
        for s, t in timed:
            if t20 - 60 <= t <= t20 + HORIZON_MIN * 60:
                by_min.setdefault(int(t // 60 * 60), []).append((s, t))
        out = []
        for m in sorted(by_min):
            items = sorted(by_min[m], key=lambda x: x[1])
            prices: list[float] = []
            if all(s["signature"] in self._txc for s, _t in items):
                for s, _t in items:
                    tx = self._txc[s["signature"]]
                    prices += [tr["vsol"] / tr["vtok"] for tr in (parse_tx(tx, mint)["trades"] if tx else [])]
            else:
                for s, _t in reversed(items[-3:]):
                    tx = self._tx(s["signature"], helius=batch)
                    tr = parse_tx(tx, mint)["trades"] if tx else []
                    if tr:
                        prices = [tr[-1]["vsol"] / tr[-1]["vtok"]]
                        break
            if prices:
                out.append([m, prices[0] * sol_usd, max(prices) * sol_usd, min(prices) * sol_usd,
                            prices[-1] * sol_usd, 0.0])
        return out

    # -------- ventes du créateur (30 min)
    def _creator_sells(self, mint, creator, cs, timed, t20, fine, res, batch: bool = False) -> list:
        if not creator:
            return []
        end = t20 + HORIZON_MIN * 60
        mint_sigs = {s["signature"]: t for s, t in timed if t <= end}
        try:
            # signatures du créateur depuis la création : RPC public (gratuit, getSignaturesForAddress y passe bien)
            mine = list(reversed(self.rpc.get_signatures(creator, limit=1000, until=cs["signature"])))
        except ApiError:
            return []
        out, reads = [], 0
        for s in mine:
            t = mint_sigs.get(s["signature"])
            if t is None or s.get("err"):
                continue
            if s["signature"] not in self._txc:
                reads += 1
                if reads > MAX_CREATOR_READS:      # créateur qui trade sans arrêt (MrBeast : 1 000 lectures) : on s'arrête
                    break
            tx = self._tx(s["signature"], helius=batch)
            for tr in parse_tx(tx, mint)["trades"] if tx else []:
                if tr["wallet"] == creator and tr["side"] == "sell":
                    out.append({"apres_s": round(t - t20, 1), "tokens": round(tr["tokens"]), "sol": round(tr["sol"], 3),
                                "x": round((tr["vsol"] / tr["vtok"]) * PUMP_SUPPLY, 1)})
            if len(out) >= 20:
                break
        pts = _price_points(fine, res)
        for o in out:
            base = _x_at(pts, o["apres_s"] / 60)
            o.pop("x", None)
            for m in (1, 5, 15):
                v = _x_at(pts, o["apres_s"] / 60 + m)
                o[f"prix_{m}min"] = None if v is None or not base else round(v / base, 3)
        return out


def _created_mint(tx: dict) -> str:
    mints = [b.get("mint") for b in ((tx.get("meta") or {}).get("postTokenBalances") or []) if b.get("mint")]
    pump = [m for m in mints if m.endswith("pump")]
    return (pump or mints or [""])[0]


def raw_trades(parsed, first_seen: float, create_slot: int, creator: str, curve_key: str, upto: float) -> dict:
    """Trades bruts compacts (pour calculer de nouvelles variables sans recollecter) :
    trades = [[âge en s (depuis la réception, création ≈ −1), index du portefeuille, +1 achat / −1 vente, SOL,
    tokens, blocs depuis la création]] ; portefeuilles = liste des adresses ; age_fin = âge jusqu'auquel tout est lu."""
    wallets: list[str] = []
    index: dict[str, int] = {}
    trades = []
    for s, t, p in parsed:
        for tr in p["trades"]:
            w = tr["wallet"]
            if w not in index:
                index[w] = len(wallets)
                wallets.append(w)
            trades.append([round(t - first_seen, 2), index[w], 1 if tr["side"] == "buy" else -1, round(tr["sol"], 4),
                           int(round(tr["tokens"])), int(s["slot"] - create_slot)])
    return {"t0": first_seen, "age_fin": round(upto - first_seen, 1), "createur": creator, "courbe": curve_key,
            "portefeuilles": wallets, "trades": trades}


def view_price_at(stream, t: float, vsol0: float, vtok0: float) -> float:
    vs, vt = vsol0, vtok0
    for ts, tr in stream:
        if ts > t:
            break
        vs, vt = tr["vsol"], tr["vtok"]
    return vs / vt if vt else 0.0


def _price_points(fine: list, res: dict) -> list:
    from .replay import merge_paths
    return [(t, cl) for t, _h, _l, cl in merge_paths(res.get("path"), fine)]


def _x_at(pts: list, minute: float):
    v = None
    for t, x in pts:
        if t > minute:
            break
        v = x
    return v


def _analyse_fine(fine: list, ref_mcap: float, stop_pct: float, tp: float) -> dict:
    """Sans bougies : pic / creux / verdict à partir des points fins seuls (10 min)."""
    xs = [x for _, x in fine] or [1.0]
    peak_i = max(range(len(xs)), key=lambda i: xs[i])
    tp_i = next((i for i, x in enumerate(xs) if x >= tp), None)
    stop_i = next((i for i, x in enumerate(xs) if x <= 1 - stop_pct / 100), None)
    verdict = "gagnant" if tp_i is not None and (stop_i is None or tp_i < stop_i) else "perdant"
    return {"peak_x": round(xs[peak_i], 3), "peak_mcap_usd": round(ref_mcap * xs[peak_i]),
            "peak_after_min": round(fine[peak_i][0] / 60, 1), "low_before_peak_x": round(min(xs[:peak_i + 1]), 3),
            "stop_hit": stop_i is not None, "stop_before_peak": stop_i is not None and stop_i < peak_i,
            "tp_hit_min": round(fine[tp_i][0] / 60, 1) if tp_i is not None else None, "verdict": verdict,
            "final_x": round(xs[-1], 3), "candles": 0, "path_source": "points fins (2 min)"}


def _fin(res: dict, migrated: bool, quiet: bool = False) -> str:
    """migré | rug (monté puis −80 % depuis le pic) | mort (abandonné ou divisé par 2) | vivant."""
    if migrated:
        return "migré"
    peak, final = res.get("peak_x") or 1, res.get("final_x") or 1
    if peak >= 1.3 and final <= peak * 0.2:
        return "rug"
    if final < 0.5 or quiet:
        return "mort"
    return "vivant"


# ---------------------------------------------------------------------------- résultats nets
def add_nets(entry: dict, cfg) -> dict:
    """Résultat net rejoué : règles du profil (`net`) et les 3 sorties de l'IA (`nets_ia`)."""
    from . import decider, replay
    pol, costs = replay.policy_from_cfg(cfg), replay.costs_from_cfg(cfg)
    entry["policy"], entry["costs"] = pol, costs
    if entry.get("verdict") != "aberrant":
        net = replay.net_result(entry, pol, costs)
        if net is not None:
            entry["net"] = net
        pts = decider.aligned_points(entry)
        if pts:
            entry["nets_ia"] = {n: (replay.simulate(pts, p, costs) or {}).get("pnl_pct")
                                for n, p in decider.policies(cfg).items()}
        later = {}
        for age in (SNAP_AGES[1], *LATE_AGES):          # décision plus tardive (étude : variable 4)
            pts = decider.aligned_points(entry, age) if (entry.get("snapshots") or {}).get(str(age)) else None
            if pts:
                later[str(age)] = {n: (replay.simulate(pts, p, costs) or {}).get("pnl_pct")
                                   for n, p in decider.policies(cfg).items()}
        if later:
            entry["nets_ia_age"] = later
    return entry


# ---------------------------------------------------------------------------- coins à collecter
def candidates(data_dir: Path) -> list[dict]:
    """Coins de la bonding curve vus par le bot, avec un lien X et sans Mayhem (decisions.jsonl), du plus ancien
    au plus récent. `live` : le bot en direct a déjà leur photo à 20 s (sert à comparer)."""
    live = set()
    try:
        with open(Path(data_dir) / "outcomes.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (r.get("snapshots") or {}).get("20"):
                    live.add(r["mint"])
    except OSError:
        pass
    seen: dict[str, dict] = {}
    try:
        with open(Path(data_dir) / "decisions.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("mint")
                if not m or m in seen:
                    continue
                first = (d.get("reasons") or [""])[0]
                ok = d.get("source") == "courbe" and not any(k in first for k in NOT_TRACKED)
                seen[m] = {"mint": m, "symbol": d.get("symbol") or "?", "date": d.get("date", ""), "ok": ok,
                           "live": m in live}
    except OSError:
        pass
    return [c for c in seen.values() if c["ok"]]


def compare_snapshots(hist: dict, live: dict) -> dict:
    """Écart historique / direct sur les variables du décideur (pour l'essai)."""
    keys = ("buyers", "buys", "sells", "volume", "mcap_usd", "top10_pct", "max_wallet_pct", "dev_pct",
            "bundle_pct", "insider_pct", "snipe_pct", "change30", "dev_sold_pct")
    return {k: (hist.get(k), live.get(k)) for k in keys}
