"""Capital, positions et garde-fous de risque. L'état est sauvegardé sur disque."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config

log = logging.getLogger(__name__)

RELAUNCH_MEMORY_SEC = 7 * 24 * 3600   # mémoire des coins achetés (relances)


@dataclass
class Position:
    mint: str
    symbol: str
    source: str                   # bonding | migrated (au moment de l'achat)
    opened_at: float
    cost_sol: float               # SOL dépensés, frais inclus
    tokens_raw: int
    initial_tokens_raw: int
    remaining_cost_sol: float
    proceeds_sol: float = 0.0
    last_value_sol: float = 0.0   # valeur estimée de ce qu'il reste
    peak_value_sol: float = 0.0
    peak_multiple: float = 1.0
    tp_done: bool = False
    peak_price_x: float = 1.0     # plus haut atteint par le prix du token (x le prix d'achat)
    ladder_done: int = 0          # paliers de vente déjà exécutés après l'objectif
    entry_mcap_sol: float = 0.0
    entry_mcap_usd: float = 0.0
    entry_fill_mcap_usd: float = 0.0  # market cap au prix d'exécution de l'achat (journal), 2026.12.12-1
    entry_liquidity: float = 0.0  # SOL réels dans la courbe, ou $ de liquidité (migré)
    liquidity_unit: str = ""      # "curve" | "usd"
    entry_dev_tokens: float = 0.0
    entry_big_holders: dict = field(default_factory=dict)  # portefeuille -> tokens à l'achat
    creator: str = ""
    exit_name: str = ""           # façon de sortir choisie par le décideur IA ("" = sorties du profil)
    ai_mode: str = ""             # "rentable" | "exploration" | "" (achat par les règles)

    @property
    def multiple(self) -> float:
        """Valeur totale du trade / mise. 1,5 = +50 %."""
        if self.cost_sol <= 0:
            return 0.0
        return (self.proceeds_sol + self.last_value_sol) / self.cost_sol

    @property
    def price_x(self) -> float:
        """Prix actuel du token / prix d'achat (indépendant des ventes partielles déjà faites)."""
        if self.tokens_raw <= 0 or self.cost_sol <= 0 or self.initial_tokens_raw <= 0:
            return self.peak_price_x if self.tokens_raw <= 0 else 0.0
        return (self.last_value_sol / self.tokens_raw) / (self.cost_sol / self.initial_tokens_raw)

    def note_value(self, value: float):
        self.last_value_sol = value
        self.peak_value_sol = max(self.peak_value_sol, value)
        self.peak_multiple = max(self.peak_multiple, self.multiple)
        if self.tokens_raw > 0:
            self.peak_price_x = max(self.peak_price_x, self.price_x)

    @property
    def pnl_sol(self) -> float:
        return self.proceeds_sol + self.last_value_sol - self.cost_sol

    @property
    def held_minutes(self) -> float:
        return (time.time() - self.opened_at) / 60


@dataclass
class State:
    cash_sol: float
    positions: dict = field(default_factory=dict)
    day_key: str = ""
    day_start_equity: float = 0.0
    consecutive_losses: int = 0
    paused_until: float = 0.0
    total_closed: int = 0
    total_wins: int = 0
    total_realized_pnl_sol: float = 0.0
    seen_mints: dict = field(default_factory=dict)   # tokens déjà tradés -> horodatage
    bought_keys: dict = field(default_factory=dict)  # relances d'un coin déjà acheté (nom + lien X) -> horodatage


class Portfolio:
    def __init__(self, cfg: Config, state_path: Path, starting_cash: float):
        self.cfg = cfg
        self.path = state_path
        self.state = self._load(starting_cash)

    @property
    def tz(self):
        return ZoneInfo(self.cfg.risk.timezone)

    def _load(self, starting_cash: float) -> State:
        if self.path.exists():
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            raw["positions"] = {k: Position(**v) for k, v in raw.get("positions", {}).items()}
            st = State(**raw)
            if st.positions:
                log.info("État repris : %d position(s) ouverte(s)", len(st.positions))
            return st
        return State(cash_sol=starting_cash)

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    @property
    def positions(self) -> dict[str, Position]:
        return self.state.positions

    def equity_sol(self) -> float:
        return self.state.cash_sol + sum(p.last_value_sol for p in self.positions.values())

    def roll_day(self, now: float | None = None):
        key = datetime.fromtimestamp(now or time.time(), self.tz).strftime("%Y-%m-%d")
        if key != self.state.day_key:
            self.state.day_key = key
            self.state.day_start_equity = self.equity_sol()
            log.info("Nouvelle journée %s — capital : %.4f SOL", key, self.state.day_start_equity)
            self.save()

    def day_pnl_pct(self) -> float:
        start = self.state.day_start_equity
        return (self.equity_sol() / start - 1) * 100 if start > 0 else 0.0

    def buy_blockers(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        r, p = self.cfg.risk, self.cfg.position
        out = []
        if len(self.positions) >= p.max_open_positions:
            out.append("position déjà ouverte" if p.max_open_positions == 1 else "nombre max de positions atteint")
        if now < self.state.paused_until:
            out.append(f"pause après pertes consécutives ({(self.state.paused_until - now) / 60:.0f} min restantes)")
        if -self.day_pnl_pct() >= r.max_daily_loss_pct:
            out.append(f"perte du jour {self.day_pnl_pct():.1f} % : limite atteinte")
        need = p.trade_size_sol + r.sol_reserve + 2 * self.cfg.fee_per_tx_sol + self.cfg.execution.token_account_rent_sol
        if self.state.cash_sol < need:
            out.append(f"capital insuffisant ({self.state.cash_sol:.3f} SOL)")
        return out

    def note_bought(self, keys: list[str], now: float | None = None):
        """Retient l'identité d'un coin acheté (nom + lien X) pour ne pas racheter une relance."""
        now = now or time.time()
        bk = self.state.bought_keys
        for k in keys:
            bk[k] = now
        for k in [k for k, ts in bk.items() if now - ts > RELAUNCH_MEMORY_SEC]:
            bk.pop(k, None)

    def bought_before(self, mint: str, keys: list[str], now: float | None = None) -> str | None:
        """Raison du refus si ce coin (ou une relance du même coin) a déjà été acheté, sinon None."""
        now = now or time.time()
        if mint in self.positions or mint in self.state.seen_mints:
            return "coin déjà acheté"
        for k in keys:
            ts = self.state.bought_keys.get(k)
            if ts is not None and now - ts <= RELAUNCH_MEMORY_SEC:
                return "coin déjà acheté (relance : même nom et même lien X)"
        return None

    def record_buy(self, pos: Position):
        self.state.cash_sol -= pos.cost_sol
        pos.last_value_sol = pos.cost_sol
        pos.peak_value_sol = pos.cost_sol
        self.positions[pos.mint] = pos
        self.state.seen_mints[pos.mint] = time.time()
        self.save()

    def record_sell(self, mint: str, tokens_sold: int, sol_received: float, now: float | None = None):
        """Renvoie (pnl_sol de cette vente, position fermée ?)."""
        now = now or time.time()
        pos = self.positions[mint]
        frac = min(1.0, tokens_sold / pos.tokens_raw) if pos.tokens_raw else 1.0
        cost_part = pos.remaining_cost_sol * frac
        pnl = sol_received - cost_part
        pos.tokens_raw = max(0, pos.tokens_raw - tokens_sold)
        pos.remaining_cost_sol -= cost_part
        pos.proceeds_sol += sol_received
        pos.last_value_sol *= (1 - frac)
        pos.peak_value_sol = pos.last_value_sol
        self.state.cash_sol += sol_received
        closed = pos.tokens_raw <= 0 or frac >= 0.999
        if closed:
            total = pos.proceeds_sol - pos.cost_sol
            st = self.state
            st.total_closed += 1
            st.total_realized_pnl_sol += total
            if total < 0:
                st.consecutive_losses += 1
                if st.consecutive_losses >= self.cfg.risk.max_consecutive_losses:
                    st.paused_until = now + self.cfg.risk.pause_after_losses_min * 60
                    log.warning("⏸  %d pertes d'affilée → pause de %.0f min",
                                st.consecutive_losses, self.cfg.risk.pause_after_losses_min)
                    st.consecutive_losses = 0
            else:
                st.total_wins += 1
                st.consecutive_losses = 0
            del self.positions[mint]
        self.save()
        return pnl, closed
