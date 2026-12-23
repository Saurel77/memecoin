"""Analyse d'un token avant achat.

Chaque critère produit soit un rejet DÉFINITIF (le token est abandonné),
soit une ATTENTE (le critère pourrait être rempli plus tard : le bot réessaie
jusqu'à la durée max de surveillance).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import requests

from .config import Config
from .dexscreener import BONDING_DEX, DexScreener
from .jupiter import LAMPORTS, SOL_MINT, Jupiter
from .rugcheck import RugCheck
from .solana_rpc import SolanaRpc
from .tracker import TokenState

log = logging.getLogger(__name__)


@dataclass
class Evaluation:
    decision: str                    # buy | wait | reject
    reasons: list[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


class Analyzer:
    def __init__(self, cfg: Config, rpc: SolanaRpc, rugcheck: RugCheck, dex: DexScreener, jupiter: Jupiter):
        self.cfg = cfg
        self.rpc = rpc
        self.rugcheck = rugcheck
        self.dex = dex
        self.jupiter = jupiter
        self._rug_cache: dict[str, tuple[float, object]] = {}
        self.sol_usd = 0.0          # mis à jour par le moteur
        self._socials_cache: dict[str, bool] = {}

    # ------------------------------------------------------------------
    def precheck_new_token(self, t: TokenState) -> list[str]:
        """Filtre instantané à la création (évite d'observer des tokens perdus d'avance)."""
        b, s = self.cfg.prefilter, self.cfg.safety
        reasons = []
        if t.creator in s.creator_blacklist:
            reasons.append("créateur banni")
        dev_pct = t.dev_initial_tokens / 1e9 * 100
        if dev_pct > b.max_dev_initial_buy_pct:
            reasons.append(f"le créateur a acheté {dev_pct:.1f} % au lancement")
        return reasons

    def evaluate(self, t: TokenState) -> Evaluation:
        if t.source == "bonding" and not t.migrated:
            return self._eval_bonding(t)
        return self._eval_migrated(t)

    # ------------------------------------------------------------------
    def _eval_bonding(self, t: TokenState) -> Evaluation:
        b = self.cfg.bonding
        st = t.stats()
        dev_sold = t.dev_sold_pct()
        insider_now = t.insider_pct()
        mcap_usd = t.mcap_sol * self.sol_usd if self.sol_usd > 0 else None
        details = {**t.prescreen_details,
            "Acheteurs": st["unique_buyers"], "Achats/Ventes": f"{st['buys']}/{st['sells']}",
            "Volume": f"{st['volume']:.1f} SOL",
            "Market cap": (f"{mcap_usd:,.0f} $ ({t.mcap_sol:.0f} SOL)" if mcap_usd else f"{t.mcap_sol:.0f} SOL"),
            "Top 10": f"{t.top10_pct():.0f} %", "Plus gros": f"{t.max_wallet_pct():.1f} %",
            "Créateur a vendu": f"{dev_sold:.0f} %", "Insiders (maintenant)": f"{insider_now:.1f} %",
            "30 s": f"{t.mcap_change_pct(30):+.0f} %",
        }
        idle = t.idle_sec()
        if idle is not None and idle > b.max_idle_sec:
            return Evaluation("reject", [f"plus aucun trade depuis {idle:.0f} s"], details)
        if t.age_sec < b.observe_sec:
            return Evaluation("wait", [f"observation ({t.age_sec:.0f}/{b.observe_sec} s)"], details)

        hard, soft = [], []
        if b.reject_if_dev_sells and dev_sold > 1:
            hard.append(f"le créateur a vendu {dev_sold:.0f} % de ses tokens")
        if insider_now > self.cfg.prefilter.max_insider_pct:
            hard.append(f"les insiders détiennent {insider_now:.1f} % de l'offre")
        if mcap_usd is None:
            soft.append("prix du SOL inconnu (market cap en $ impossible à calculer)")
        elif mcap_usd > b.max_mcap_usd:
            hard.append(f"market cap {mcap_usd:,.0f} $ > {b.max_mcap_usd:,.0f} $ (trop tard)")
        if st["unique_buyers"] < b.min_unique_buyers:
            soft.append(f"{st['unique_buyers']} acheteurs < {b.min_unique_buyers}")
        if st["buys"] < b.min_buys:
            soft.append(f"{st['buys']} achats < {b.min_buys}")
        if st["volume"] < b.min_volume_sol:
            soft.append(f"volume {st['volume']:.1f} SOL < {b.min_volume_sol}")
        if st["ratio"] < b.min_buy_sell_ratio:
            soft.append(f"ratio achats/ventes {st['ratio']:.2f} < {b.min_buy_sell_ratio}")
        if mcap_usd is not None and mcap_usd < b.min_mcap_usd:
            soft.append(f"market cap {mcap_usd:,.0f} $ < {b.min_mcap_usd:,.0f} $")
        if t.top10_pct() > b.max_top10_pct:
            soft.append(f"top 10 détient {t.top10_pct():.0f} % > {b.max_top10_pct:.0f} %")
        if t.max_wallet_pct() > b.max_single_wallet_pct:
            soft.append(f"un portefeuille détient {t.max_wallet_pct():.1f} %")
        change30 = t.mcap_change_pct(30)
        if change30 < b.min_recent_change_pct:
            soft.append(f"en baisse sur 30 s ({change30:+.0f} %)")
        return self._finish(t, hard, soft, b.max_watch_sec, details)

    # ------------------------------------------------------------------
    def _eval_migrated(self, t: TokenState) -> Evaluation:
        m = self.cfg.migrated
        st = t.stats(since=t.first_seen)
        details = {**({"Lien X": t.social_link} if t.social_link else {}),
                   "Achats/Ventes": f"{st['buys']}/{st['sells']} (blockchain, depuis la migration)",
                   "Migration": "confirmée sur la blockchain" if t.migration_confirmed else "en attente"}
        if t.age_sec < m.observe_sec:
            return Evaluation("wait", [f"observation ({t.age_sec:.0f}/{m.observe_sec} s)"], details)

        hard, soft = [], []
        if t.creator and t.creator in self.cfg.safety.creator_blacklist:
            return Evaluation("reject", ["créateur banni"], details)

        names: dict = {}
        market = self.dex.get_markets([t.mint], exclude_dex=BONDING_DEX, names=names).get(t.mint)
        if t.mint in names and t.symbol in ("?", ""):
            t.symbol, t.name = names[t.mint]
        if market is None:
            # DexScreener met souvent 1 à 3 minutes à lister un nouveau pool : on attend
            if t.migration_confirmed:
                if t.age_sec >= m.max_watch_sec:
                    return Evaluation("reject", ["pool toujours absent de DexScreener (liquidité invérifiable)"], details)
                return Evaluation("wait", [f"migration confirmée ({st['buys']} achats / {st['sells']} ventes), "
                                           "pool pas encore listé sur DexScreener"], details)
            if t.age_sec >= m.max_watch_sec:
                return Evaluation("reject", ["migration non confirmée : aucun swap ni pool de liquidité"], details)
            return Evaluation("wait", ["migration pas encore confirmée"], details)
        t.migration_confirmed = True
        t.mcap_usd = market.market_cap
        t.pair_address = market.pair_address or t.pair_address
        buys, sells = st["buys"], st["sells"]
        if buys + sells == 0:
            # aucun swap vu par le bot (abonnement tardif) : on prend l'activité de DexScreener
            buys, sells = market.buys_h1, market.sells_h1
            details["Achats/Ventes"] = f"{buys}/{sells} (DexScreener, 1 h)"
        ratio = buys / sells if sells else float(buys)
        if buys < m.min_buys:
            soft.append(f"{buys} achats < {m.min_buys}")
        if ratio < m.min_buy_sell_ratio:
            soft.append(f"ratio achats/ventes {ratio:.2f} < {m.min_buy_sell_ratio}")
        if True:
            details.update({"Liquidité": f"{market.liquidity_usd:,.0f} $", "Market cap": f"{market.market_cap:,.0f} $"})
            if market.liquidity_usd < m.min_liquidity_usd:
                hard.append(f"liquidité {market.liquidity_usd:,.0f} $ < {m.min_liquidity_usd:,.0f} $")
            if market.market_cap < m.min_mcap_usd:
                hard.append(f"market cap {market.market_cap:,.0f} $ < {m.min_mcap_usd:,.0f} $")
            idle = t.idle_sec() if t.trades else None
            if market.buys_m5 + market.sells_m5 == 0 and t.age_sec >= m.observe_sec and (idle is None or idle > 300):
                hard.append("aucune transaction depuis 5 min")
            if market.market_cap > m.max_mcap_usd:
                hard.append(f"market cap {market.market_cap:,.0f} $ trop élevée")
        if hard or soft:
            return self._finish(t, hard, soft, m.max_watch_sec, details)

        rep = self._rug(t.mint)
        if rep is None:
            soft.append("rapport RugCheck pas encore disponible")
        else:
            details.update({"Holders": rep.total_holders, "Score risque": rep.score_normalised,
                            "Insiders": f"{rep.insider_pct or 0:.1f} %",
                            "Top 10": f"{rep.top10_pct_ex_pools or 0:.0f} %",
                            "LP verrouillée": f"{rep.lp_locked_pct or 0:.0f} %"})
            if rep.rugged:
                hard.append("marqué « rugged »")
            if rep.danger_risks:
                hard.append("risques graves : " + ", ".join(rep.danger_risks))
            if rep.creator_pct is not None and rep.creator_pct > m.max_creator_pct:
                hard.append(f"le créateur détient {rep.creator_pct:.1f} %")
            if rep.insider_pct is not None and rep.insider_pct > m.max_insider_pct:
                hard.append(f"les insiders détiennent {rep.insider_pct:.1f} % (RugCheck)")
            if rep.lp_locked_pct is not None and rep.lp_locked_pct < m.min_lp_locked_pct:
                hard.append(f"liquidité verrouillée {rep.lp_locked_pct:.0f} % seulement")
            if rep.score_normalised is not None and rep.score_normalised > m.max_rugcheck_score:
                hard.append(f"score de risque {rep.score_normalised} > {m.max_rugcheck_score:.0f}")
            if rep.total_holders is not None and rep.total_holders < m.min_holders:
                soft.append(f"{rep.total_holders} holders < {m.min_holders}")
            if rep.top10_pct_ex_pools is not None and rep.top10_pct_ex_pools > m.max_top10_pct:
                soft.append(f"top 10 détient {rep.top10_pct_ex_pools:.0f} %")
        if hard or soft:
            return self._finish(t, hard, soft, m.max_watch_sec, details)

        loss = self._roundtrip_loss(t.mint, t.pair_address)
        if loss is None:
            soft.append("revente impossible à coter pour l'instant")
        elif loss > m.max_roundtrip_loss_pct:
            hard.append(f"un aller-retour coûterait {loss:.1f} %")
        else:
            details["Coût aller-retour"] = f"{loss:.1f} %"
        return self._finish(t, hard, soft, m.max_watch_sec, details)

    # ------------------------------------------------------------------
    def _finish(self, t: TokenState, hard: list, soft: list, max_watch: float, details: dict) -> Evaluation:
        if hard:
            return Evaluation("reject", hard, details)
        if soft:
            if t.age_sec >= max_watch:
                return Evaluation("reject", ["délai dépassé : " + soft[0]] + soft[1:], details)
            return Evaluation("wait", soft, details)
        # Tout est bon : derniers contrôles on-chain
        onchain = self._onchain_checks(t)
        if onchain:
            return Evaluation("reject", onchain, details)
        if t.source == "bonding" and self.cfg.bonding.require_socials and not self._has_socials(t):
            return Evaluation("reject", ["aucun site / Twitter / Telegram"], details)
        return Evaluation("buy", ["tous les critères sont remplis"], details)

    def _onchain_checks(self, t: TokenState) -> list[str]:
        s = self.cfg.safety
        info = self.rpc.get_mint_info(t.mint)
        if info is None:
            return ["impossible de lire le token sur la blockchain"]
        out = []
        if s.require_mint_authority_revoked and info.mint_authority:
            out.append("mint authority active")
        if s.require_freeze_authority_revoked and info.freeze_authority:
            out.append("freeze authority active")
        if s.reject_dangerous_token2022 and (info.dangerous_extensions or info.transfer_fee_bps):
            out.append("extensions Token-2022 dangereuses : " +
                       ", ".join(info.dangerous_extensions + (["taxe de transfert"] if info.transfer_fee_bps else [])))
        return out

    def _rug(self, mint: str):
        cached = self._rug_cache.get(mint)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        try:
            rep = self.rugcheck.report(mint)
        except Exception as exc:              # format de rapport inattendu : traité comme « pas encore disponible »
            log.warning("Rapport RugCheck illisible pour %s : %s", mint[:8], exc)
            rep = None
        self._rug_cache[mint] = (time.time(), rep)
        return rep

    def _roundtrip_loss(self, mint: str, pool: str | None = None) -> float | None:
        """Ce que coûterait un achat suivi d'une revente immédiate (frais + impact prix des deux côtés).
        Calculé sur les réserves du pool PumpSwap quand on le connaît : deux cotations Jupiter prises à 2 s
        d'intervalle mesuraient surtout la variation du prix entre les deux (ça rejetait des coins qui montaient)."""
        size = self.cfg.position.trade_size_sol
        if pool and hasattr(self.rpc, "get_amm_reserves"):
            try:
                res = self.rpc.get_amm_reserves(pool)
            except Exception:
                res = None
            if res and res[0] > 0 and res[1] > 0:
                from .executors import AMM_FEE_PCT
                from .tracker import curve_buy_tokens, curve_sell_sol
                sol_r, tok_r = res
                got = curve_buy_tokens(sol_r, tok_r, size, AMM_FEE_PCT)
                back = curve_sell_sol(sol_r + size * (1 - AMM_FEE_PCT / 100), tok_r - got, got, AMM_FEE_PCT)
                return max(0.0, (1 - back / size) * 100)
        slip = int(self.cfg.position.slippage_pct * 100)
        lamports = int(size * LAMPORTS)
        buy = self.jupiter.quote(SOL_MINT, mint, lamports, slip)
        if buy is None or buy.out_amount <= 0:
            return None
        sell = self.jupiter.quote(mint, SOL_MINT, buy.out_amount, slip)
        if sell is None or sell.out_amount <= 0:
            return None
        return max(0.0, (1 - sell.out_amount / lamports) * 100)

    def _has_socials(self, t: TokenState) -> bool:
        if t.mint in self._socials_cache:
            return self._socials_cache[t.mint]
        ok = False
        if t.uri:
            try:
                meta = requests.get(t.uri, timeout=4).json()
                ok = any(meta.get(k) for k in ("twitter", "telegram", "website"))
            except Exception:
                ok = False
        self._socials_cache[t.mint] = ok
        return ok

    def forget(self, mint: str):
        self._rug_cache.pop(mint, None)
        self._socials_cache.pop(mint, None)
