"""Exécution des ordres et estimation de la valeur d'une position.

- Bonding curve : calcul direct sur les réserves de la courbe (simulation)
  ou transaction PumpPortal (réel).
- Tokens migrés : cotations / swaps Jupiter.
Les deux exécuteurs ont la même interface.
"""
from __future__ import annotations

import base64
import logging
import os
from dataclasses import dataclass

import requests

from .config import Config
from .jupiter import LAMPORTS, SOL_MINT, Jupiter
from .portfolio import Position
from .solana_rpc import SolanaRpc
from .tracker import PUMP_DECIMALS, TokenState, curve_buy_tokens, curve_sell_sol

log = logging.getLogger(__name__)

RAW = 10 ** PUMP_DECIMALS
LIVE_CONFIRM_ENV = "LIVE_TRADING_CONFIRM"
LIVE_CONFIRM_VALUE = "JE_COMPRENDS_LES_RISQUES"


@dataclass
class BuyFill:
    tokens_raw: int
    cost_sol: float


@dataclass
class SellFill:
    tokens_sold: int
    sol_received: float
    estimated: bool = False


def on_curve(t: TokenState | None) -> bool:
    return t is not None and not t.migrated and t.vsol > 0 and t.vtokens > 0


AMM_FEE_PCT = 0.3        # frais PumpSwap (pool + protocole + créateur), environ
AMM_FRESH_SEC = 10       # réserves du pool considérées à jour pendant X s


def amm_reserves(t: TokenState | None, now: float | None = None):
    """Réserves (SOL, tokens) du pool PumpSwap si elles ont été relues récemment."""
    import time as _t
    if t is None or not t.migrated or not t.amm_reserves:
        return None
    if (now or _t.time()) - t.amm_at > AMM_FRESH_SEC:
        return None
    sol, tok = t.amm_reserves
    return (sol, tok) if sol > 0 and tok > 0 else None


def amm_impact_pct(t: TokenState | None, sol_in: float) -> float | None:
    """Impact prix réel d'un achat, calculé avec les réserves du pool (Jupiter compare à un prix de référence
    qui retarde sur un coin qui monte vite : il affichait 5–8 % pour 0,1 SOL et bloquait des achats)."""
    r = amm_reserves(t)
    if r is None:
        return None
    return sol_in / (r[0] + sol_in) * 100


class _Common:
    cfg: Config
    jupiter: Jupiter

    @property
    def curve_fee_pct(self) -> float:
        e = self.cfg.execution
        return e.pump_fee_pct + e.router_fee_pct

    def estimate_value(self, pos: Position, t: TokenState | None, use_quote: bool = True) -> float | None:
        """Ce que rapporterait la vente de tout ce qu'il reste, frais déduits."""
        if pos.tokens_raw <= 0:
            return 0.0
        fee = self.cfg.fee_per_tx_sol
        if on_curve(t):
            sol = curve_sell_sol(t.vsol, t.vtokens, pos.tokens_raw / RAW, self.curve_fee_pct)
            return max(0.0, sol * self._haircut() - fee)
        r = amm_reserves(t)
        if r is not None:                     # pool relu à l'instant : pas besoin de cotation
            sol = curve_sell_sol(r[0], r[1], pos.tokens_raw / RAW, AMM_FEE_PCT)
            return max(0.0, sol * self._haircut() - fee)
        if use_quote:
            q = self.jupiter.quote(pos.mint, SOL_MINT, pos.tokens_raw, int(self.cfg.position.slippage_pct * 100))
            if q is not None and q.out_amount > 0:
                return max(0.0, q.out_amount / LAMPORTS * self._haircut() - fee)
        if t is not None and t.last_price_sol() > 0:
            return max(0.0, pos.tokens_raw / RAW * t.last_price_sol() * 0.97 * self._haircut() - fee)
        return None

    def _haircut(self) -> float:
        return 1.0


class PaperExecutor(_Common):
    name = "paper"

    def __init__(self, cfg: Config, jupiter: Jupiter):
        self.cfg = cfg
        self.jupiter = jupiter

    def _haircut(self) -> float:
        return 1 - self.cfg.paper.extra_slippage_pct / 100

    def buy(self, t: TokenState, sol: float) -> BuyFill | None:
        fee = self.cfg.fee_per_tx_sol
        if on_curve(t):
            tokens = curve_buy_tokens(t.vsol, t.vtokens, sol, self.curve_fee_pct) * self._haircut()
            if self.cfg.snipe.enabled:          # en réel, les snipers pros passent avant toi
                tokens *= 1 - self.cfg.snipe.paper_latency_pct / 100
            raw = int(tokens * RAW)
        elif amm_reserves(t) is not None:            # token migré : calcul direct sur le pool PumpSwap
            impact = amm_impact_pct(t, sol)
            if impact > self.cfg.position.max_price_impact_pct:
                log.info("  [simulation] impact prix %.1f %% trop élevé (pool) : achat annulé", impact)
                return None
            psol, ptok = amm_reserves(t)
            raw = int(curve_buy_tokens(psol, ptok, sol, AMM_FEE_PCT) * self._haircut() * RAW)
        else:
            q = self.jupiter.quote(SOL_MINT, t.mint, int(sol * LAMPORTS), int(self.cfg.position.slippage_pct * 100))
            if q is None or q.out_amount <= 0:
                log.info("  [simulation] pas de cotation pour %s : achat annulé", t.symbol)
                return None
            if q.price_impact_pct is not None and q.price_impact_pct > self.cfg.position.max_price_impact_pct:
                log.info("  [simulation] impact prix %.1f %% trop élevé : achat annulé", q.price_impact_pct)
                return None
            raw = int(q.out_amount * self._haircut())
        if raw <= 0:
            return None
        # loyer du compte de tokens créé au 1er achat (en réel, il est dans le solde dépensé)
        return BuyFill(raw, sol + fee + self.cfg.execution.token_account_rent_sol)

    def sell(self, pos: Position, t: TokenState | None, tokens_raw: int) -> SellFill | None:
        fee = self.cfg.fee_per_tx_sol
        if on_curve(t):
            sol = curve_sell_sol(t.vsol, t.vtokens, tokens_raw / RAW, self.curve_fee_pct) * self._haircut() - fee
            return SellFill(tokens_raw, max(0.0, sol))
        r = amm_reserves(t)
        if r is not None:
            sol = curve_sell_sol(r[0], r[1], tokens_raw / RAW, AMM_FEE_PCT) * self._haircut() - fee
            return SellFill(tokens_raw, max(0.0, sol))
        q = self.jupiter.quote(pos.mint, SOL_MINT, tokens_raw, int(self.cfg.position.slippage_pct * 100))
        if q is not None and q.out_amount > 0:
            return SellFill(tokens_raw, max(0.0, q.out_amount / LAMPORTS * self._haircut() - fee))
        # Pas de cotation : estimation pessimiste
        frac = tokens_raw / pos.tokens_raw if pos.tokens_raw else 1.0
        est = (pos.last_value_sol * frac) * 0.9
        log.warning("  [simulation] vente de %s estimée (pas de cotation)", pos.symbol)
        return SellFill(tokens_raw, max(0.0, est), estimated=True)


class LiveExecutor(_Common):
    """Trading RÉEL. ⚠️ Écrit mais jamais testé avec de l'argent réel :
    à valider avec de très petites mises avant toute utilisation."""
    name = "live"
    PUMPPORTAL_TRADE = "https://pumpportal.fun/api/trade-local"

    def __init__(self, cfg: Config, jupiter: Jupiter, rpc: SolanaRpc):
        if os.environ.get(LIVE_CONFIRM_ENV) != LIVE_CONFIRM_VALUE:
            raise RuntimeError(f"Mode réel refusé : ajoute {LIVE_CONFIRM_ENV}={LIVE_CONFIRM_VALUE} dans le fichier mes-cles.txt")
        try:
            import base58
            from solders.keypair import Keypair
            from solders.transaction import VersionedTransaction
        except ImportError as exc:
            raise RuntimeError("Mode réel : installe d'abord `pip install solders base58`") from exc
        key = os.environ.get("WALLET_PRIVATE_KEY", "").strip()
        if not key:
            raise RuntimeError("Mode réel : WALLET_PRIVATE_KEY manquante dans mes-cles.txt")
        self._kp = Keypair.from_bytes(base58.b58decode(key))
        self._VT = VersionedTransaction
        self.pubkey = str(self._kp.pubkey())
        self.cfg, self.jupiter, self.rpc = cfg, jupiter, rpc
        log.warning("⚠️  MODE RÉEL — portefeuille %s…%s", self.pubkey[:4], self.pubkey[-4:])

    def sol_balance(self) -> float:
        return self.rpc.get_sol_balance(self.pubkey)

    def _sign(self, raw_tx: bytes) -> str:
        tx = self._VT.from_bytes(raw_tx)
        return base64.b64encode(bytes(self._VT(tx.message, [self._kp]))).decode()

    # --- bonding curve via PumpPortal ---
    def _pump_trade(self, action: str, mint: str, amount, in_sol: bool) -> bool:
        resp = requests.post(self.PUMPPORTAL_TRADE, data={
            "publicKey": self.pubkey, "action": action, "mint": mint, "amount": amount,
            "denominatedInSol": "true" if in_sol else "false",
            "slippage": self.cfg.position.slippage_pct,
            "priorityFee": self.cfg.execution.priority_fee_sol, "pool": "auto",
        }, timeout=15)
        if resp.status_code != 200:
            log.error("  [réel] PumpPortal a refusé l'ordre : %s %s", resp.status_code, resp.text[:200])
            return False
        sig = self.rpc.send_transaction(self._sign(resp.content))
        log.info("  [réel] transaction https://solscan.io/tx/%s", sig)
        ok = self.rpc.wait_confirmation(sig)
        if not ok:
            log.error("  [réel] transaction non confirmée ou échouée")
        return ok

    # --- tokens migrés via Jupiter ---
    def _jup_swap(self, input_mint: str, output_mint: str, amount: int, pool_impact: float | None = None) -> bool:
        q = self.jupiter.quote(input_mint, output_mint, amount, int(self.cfg.position.slippage_pct * 100), taker=self.pubkey)
        if q is None or not q.transaction or not q.request_id:
            log.error("  [réel] Jupiter n'a pas fourni de transaction")
            return False
        impact = pool_impact if pool_impact is not None else q.price_impact_pct
        if input_mint == SOL_MINT and impact and impact > self.cfg.position.max_price_impact_pct:
            log.info("  [réel] impact prix %.1f %% trop élevé : achat annulé", impact)
            return False
        res = self.jupiter.execute(self._sign(base64.b64decode(q.transaction)), q.request_id)
        if str(res.get("status", "")).lower() != "success":
            log.error("  [réel] swap échoué : %s", res.get("error") or res)
            return False
        log.info("  [réel] transaction https://solscan.io/tx/%s", res.get("signature"))
        return True

    def buy(self, t: TokenState, sol: float) -> BuyFill | None:
        sol_before = self.sol_balance()
        tok_before = self.rpc.get_token_balance_raw(self.pubkey, t.mint)
        ok = (self._pump_trade("buy", t.mint, sol, True) if on_curve(t)
              else self._jup_swap(SOL_MINT, t.mint, int(sol * LAMPORTS), amm_impact_pct(t, sol)))
        if not ok:
            return None
        got = self.rpc.get_token_balance_raw(self.pubkey, t.mint) - tok_before
        spent = max(sol, sol_before - self.sol_balance())
        if got <= 0:
            log.error("  [réel] achat confirmé mais aucun token reçu : vérifie ton portefeuille !")
            return None
        return BuyFill(got, spent)

    def sell(self, pos: Position, t: TokenState | None, tokens_raw: int) -> SellFill | None:
        held = self.rpc.get_token_balance_raw(self.pubkey, pos.mint)
        tokens_raw = min(tokens_raw, held)
        if tokens_raw <= 0:
            log.error("  [réel] plus aucun token %s dans le portefeuille", pos.symbol)
            return SellFill(0, 0.0, estimated=True)
        sol_before = self.sol_balance()
        ok = (self._pump_trade("sell", pos.mint, tokens_raw / RAW, False) if on_curve(t)
              else self._jup_swap(pos.mint, SOL_MINT, tokens_raw))
        if not ok:
            return None
        return SellFill(tokens_raw, max(0.0, self.sol_balance() - sol_before))
