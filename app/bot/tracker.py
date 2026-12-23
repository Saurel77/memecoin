"""Suivi en temps réel de chaque token à partir des événements PumpPortal."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

PUMP_SUPPLY = 1_000_000_000      # offre totale d'un token pump.fun (unités affichées)
PUMP_DECIMALS = 6


def _f(v, default=0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


@dataclass
class Trade:
    ts: float
    side: str          # buy | sell
    wallet: str
    sol: float
    tokens: float      # unités affichées
    mcap_sol: float


@dataclass
class TokenState:
    mint: str
    source: str                      # bonding | migrated
    symbol: str = "?"
    name: str = ""
    uri: str = ""
    creator: str = ""
    bonding_curve_key: str = ""
    created_at: float = field(default_factory=time.time)
    first_seen: float = field(default_factory=time.time)
    migrated: bool = False
    pool: str = "pump"
    dev_initial_tokens: float = 0.0
    dev_peak_tokens: float = 0.0
    vsol: float = 0.0
    vtokens: float = 0.0
    mcap_sol: float = 0.0
    balances: dict[str, float] = field(default_factory=dict)
    unique_buyers: set = field(default_factory=set)
    trades: deque = field(default_factory=lambda: deque(maxlen=5000))
    mcap_history: deque = field(default_factory=lambda: deque(maxlen=2000))
    create_sig: str = ""
    _initial_seen: bool = False      # achat initial du créateur déjà reçu par le flux des trades
    # pré-analyse on-chain (bundlers / snipers / insiders)
    prescreen: str = ""              # "" | pending | ok | fail
    prescreen_details: dict = field(default_factory=dict)
    mcap_usd: float = 0.0            # market cap en $ (DexScreener, tokens migrés)
    migration_confirmed: bool = False
    social: str = ""                 # "" | pending | ok
    social_link: str = ""
    insiders: set = field(default_factory=set)
    bundlers: set = field(default_factory=set)
    mayhem: bool = False
    amm_reserves: tuple | None = None  # (SOL, tokens) du pool PumpSwap, relu chaque seconde (token migré)
    amm_at: float = 0.0
    linked: object = None            # None | "pending" | LinkedResult (portefeuilles liés)
    last_new_buyer_at: float = 0.0
    pair_address: str = ""          # pool PumpSwap (tokens migrés), pour lire le prix sur la blockchain
    image: str = ""
    early_buyers: set = field(default_factory=set)
    early_order: list = field(default_factory=list)   # premiers acheteurs de la pré-analyse, dans l'ordre des blocs
    early_tokens: dict = field(default_factory=dict)  # leurs achats (tokens) dans les premiers blocs
    bundle_pct: float | None = None
    insider_pct_early: float | None = None
    snipe_pct: float | None = None
    # suivi après coup : coin noté (décision enregistrée) et « photo standard » à âge fixe (âge s -> variables)
    tracked: bool = False
    snaps: dict = field(default_factory=dict)
    ai_exit: str = ""               # façon de sortir choisie par le décideur IA (achat)
    ai_mode: str = ""
    # pour l'interface
    status: str = "observation"
    reasons: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)
    last_eval: float = 0.0

    # ------------------------------------------------------------------
    @classmethod
    def from_create(cls, ev: dict) -> "TokenState":
        now = time.time()
        t = cls(
            mint=ev["mint"], source="bonding",
            symbol=str(ev.get("symbol") or "?")[:20], name=str(ev.get("name") or "")[:60],
            uri=ev.get("uri") or "", creator=ev.get("traderPublicKey") or "",
            bonding_curve_key=ev.get("bondingCurveKey") or "", created_at=now, first_seen=now,
            pool=ev.get("pool") or "pump", create_sig=ev.get("signature") or "",
        )
        t.mayhem = bool(ev.get("is_mayhem_mode") or ev.get("isMayhemMode") or ev.get("mayhem_mode"))
        initial = _f(ev.get("initialBuy"))
        t.dev_initial_tokens = initial
        t.dev_peak_tokens = initial
        if t.creator and initial > 0:
            t.balances[t.creator] = initial
        t._update_reserves(ev, now)
        return t

    @classmethod
    def from_migration(cls, ev: dict) -> "TokenState":
        now = time.time()
        return cls(mint=ev["mint"], source="migrated", migrated=True,
                   pool=ev.get("pool") or "pump-amm", created_at=now, first_seen=now,
                   symbol=str(ev.get("symbol") or "?")[:20], name=str(ev.get("name") or "")[:60])

    def _update_reserves(self, ev: dict, now: float):
        if ev.get("vSolInBondingCurve") is not None:
            self.vsol = _f(ev.get("vSolInBondingCurve"))
            self.vtokens = _f(ev.get("vTokensInBondingCurve"))
        mcap = _f(ev.get("marketCapSol"))
        if mcap > 0:
            self.mcap_sol = mcap
            self.mcap_history.append((now, mcap))

    def apply_trade(self, ev: dict, now: float | None = None):
        now = now or time.time()
        side = ev.get("txType")
        if side not in ("buy", "sell"):
            return
        wallet = ev.get("traderPublicKey") or ""
        tokens = _f(ev.get("tokenAmount"))
        sol = _f(ev.get("solAmount"))
        pool = ev.get("pool")
        if pool and pool != "pump":
            self.pool = pool
            self.migrated = True
            if ev.get("source") == "chain-amm":
                self.migration_confirmed = True     # un swap a eu lieu sur le pool PumpSwap
        self._update_reserves(ev, now)
        if not wallet:                              # swap compté sans détail (PumpSwap)
            self.trades.append(Trade(now, side, wallet, sol, tokens, self.mcap_sol))
            return
        if ev.get("newTokenBalance") is not None:
            self.balances[wallet] = _f(ev.get("newTokenBalance"))
        elif self._is_initial_buy(ev, wallet, side):
            pass        # déjà compté par « initialBuy » de la création (avant le 08/12 : compté deux fois)
        else:
            delta = tokens if side == "buy" else -tokens
            self.balances[wallet] = max(0.0, self.balances.get(wallet, 0.0) + delta)
        if wallet == self.creator:
            self.dev_peak_tokens = max(self.dev_peak_tokens, self.balances.get(wallet, 0.0))
        if side == "buy":
            if wallet and wallet not in self.unique_buyers and wallet != self.creator:
                self.last_new_buyer_at = now
            self.unique_buyers.add(wallet)
        self.trades.append(Trade(now, side, wallet, sol, tokens, self.mcap_sol))

    def _is_initial_buy(self, ev: dict, wallet: str, side: str) -> bool:
        """L'achat du créateur dans la transaction de création, reçu une 2e fois par le flux des trades."""
        if side != "buy" or wallet != self.creator or self.dev_initial_tokens <= 0 or self._initial_seen:
            return False
        sig = ev.get("signature") or ""
        if not (sig and sig == self.create_sig):
            return False
        self._initial_seen = True
        return True

    def mark_migrated(self, ev: dict):
        self.migrated = True
        self.pool = ev.get("pool") or "pump-amm"

    # ------------------------------------------------------------------
    @property
    def age_sec(self) -> float:
        return time.time() - self.first_seen

    def stats(self, since: float = 0.0) -> dict:
        buys = sells = 0
        buy_vol = sell_vol = 0.0
        buyers = set()
        for t in self.trades:
            if t.ts < since:
                continue
            if t.side == "buy":
                buys += 1
                buy_vol += t.sol
                buyers.add(t.wallet)
            else:
                sells += 1
                sell_vol += t.sol
        return {
            "buys": buys, "sells": sells, "buy_vol": buy_vol, "sell_vol": sell_vol,
            "volume": buy_vol + sell_vol, "unique_buyers": len(buyers),
            "ratio": buys / sells if sells else float(buys),
        }

    def idle_sec(self) -> float | None:
        """Secondes depuis le dernier trade vu (depuis la création s'il n'y en a aucun)."""
        if self.trades:
            return time.time() - self.trades[-1].ts
        return time.time() - self.first_seen

    def holder_pcts(self) -> list[float]:
        """Parts de l'offre détenues, du plus gros au plus petit (hors courbe)."""
        vals = [b for w, b in self.balances.items() if b > 0 and w != self.bonding_curve_key]
        return sorted((b / PUMP_SUPPLY * 100 for b in vals), reverse=True)

    def top10_pct(self) -> float:
        return sum(self.holder_pcts()[:10])

    def max_wallet_pct(self) -> float:
        p = self.holder_pcts()
        return p[0] if p else 0.0

    def merge_early_balances(self, early: dict[str, float]):
        """Ajoute les achats des premiers blocs, invisibles pour le flux temps réel."""
        for w, b in early.items():
            if w not in self.balances:
                self.balances[w] = b
                self.unique_buyers.add(w)

    def mcap_at(self, when: float) -> float:
        """Market cap (SOL) à un instant passé, d'après l'historique des trades."""
        val = 0.0
        for ts, mc in self.mcap_history:
            if ts > when:
                break
            val = mc
        return val or (self.mcap_history[0][1] if self.mcap_history else self.mcap_sol)

    def momentum(self, now: float, window: float) -> dict:
        """L'élan du coin sur les `window` dernières secondes : nouveaux acheteurs, flux net de SOL, tendance du prix."""
        since = now - window
        seen: set = set()
        new: set = set()
        buys = sells = 0.0
        last_buy = 0.0
        for tr in self.trades:
            if tr.side == "buy" and tr.ts > last_buy:
                last_buy = tr.ts
            if tr.ts < since:
                if tr.side == "buy":
                    seen.add(tr.wallet)
                continue
            if tr.side == "buy":
                buys += tr.sol
                if tr.wallet and tr.wallet not in seen and tr.wallet != self.creator:
                    new.add(tr.wallet)
            else:
                sells += tr.sol
        then = self.mcap_at(since) if self.mcap_history else self.mcap_sol
        trend = (self.mcap_sol / then - 1) * 100 if then else 0.0
        return {"new_buyers": len(new), "buy_sol": round(buys, 3), "sell_sol": round(sells, 3),
                "net_sol": round(buys - sells, 3), "trend_pct": round(trend, 1),
                "last_buy_sec": round(now - last_buy) if last_buy else None, "window": window}

    def stale_for(self, now: float, window: float, min_move_pct: float = 1.0) -> bool:
        """Vrai si, sur les `window` dernières secondes, ni nouvel acheteur ni variation de market cap."""
        if now - self.first_seen < window:
            return False
        if now - max(self.last_new_buyer_at, self.first_seen) < window:
            return False
        then = self.mcap_at(now - window)
        return not then or abs(self.mcap_sol / then - 1) * 100 < min_move_pct

    def insider_pct(self) -> float:
        """Part de l'offre détenue MAINTENANT par les insiders identifiés."""
        return sum(self.balances.get(w, 0.0) for w in self.insiders) / PUMP_SUPPLY * 100

    def dev_balance(self) -> float:
        return self.balances.get(self.creator, 0.0) if self.creator else 0.0

    def dev_sold_pct(self, reference: float | None = None) -> float:
        ref = reference if reference is not None else self.dev_peak_tokens
        if ref <= 0:
            return 0.0
        return max(0.0, (ref - self.dev_balance()) / ref * 100)

    def mcap_change_pct(self, seconds: float) -> float:
        if not self.mcap_history or self.mcap_sol <= 0:
            return 0.0
        target = time.time() - seconds
        past = self.mcap_history[0][1]
        for ts, m in self.mcap_history:
            if ts <= target:
                past = m
            else:
                break
        return (self.mcap_sol / past - 1) * 100 if past > 0 else 0.0

    def last_price_sol(self) -> float:
        """Prix d'un token en SOL (dernier trade connu)."""
        if self.vsol > 0 and self.vtokens > 0 and not self.migrated:
            return self.vsol / self.vtokens
        if self.mcap_sol > 0:
            return self.mcap_sol / PUMP_SUPPLY
        return 0.0


# ---------------------------------------------------------------------------
# Calculs de la bonding curve (produit constant sur réserves virtuelles)
# ---------------------------------------------------------------------------
def curve_buy_tokens(vsol: float, vtokens: float, sol_in: float, fee_pct: float) -> float:
    if vsol <= 0 or vtokens <= 0 or sol_in <= 0:
        return 0.0
    eff = sol_in * (1 - fee_pct / 100)
    k = vsol * vtokens
    return vtokens - k / (vsol + eff)


def curve_sell_sol(vsol: float, vtokens: float, tokens_in: float, fee_pct: float) -> float:
    if vsol <= 0 or vtokens <= 0 or tokens_in <= 0:
        return 0.0
    k = vsol * vtokens
    gross = vsol - k / (vtokens + tokens_in)
    return gross * (1 - fee_pct / 100)
