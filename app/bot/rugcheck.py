"""Rapports de risque RugCheck (api.rugcheck.xyz, lecture sans clé)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .http import ApiError, RateLimitedClient

log = logging.getLogger(__name__)

# Types de comptes connus à exclure du calcul de concentration des holders
POOL_ACCOUNT_TYPES = {"AMM", "LOCKER", "BURN", "PUMPFUN"}


@dataclass
class RugReport:
    score_normalised: float | None
    total_holders: int | None
    top10_pct_ex_pools: float | None
    creator_pct: float | None
    lp_locked_pct: float | None
    rugged: bool
    danger_risks: list[str] = field(default_factory=list)
    mint_authority: str | None = None
    freeze_authority: str | None = None
    insider_pct: float | None = None    # part détenue par les holders marqués « insider »


def _pool_addresses(report: dict) -> set[str]:
    addrs: set[str] = set()
    for addr, info in (report.get("knownAccounts") or {}).items():
        if str((info or {}).get("type", "")).upper() in POOL_ACCOUNT_TYPES:
            addrs.add(addr)
    for market in report.get("markets") or []:
        if not isinstance(market, dict):
            continue
        for key in ("pubkey", "liquidityA", "liquidityB", "liquidityAAccount", "liquidityBAccount"):
            v = market.get(key)
            if isinstance(v, dict):                 # format récent : objet {"pubkey": …} ou {"address": …}
                v = v.get("pubkey") or v.get("address") or v.get("account")
            if isinstance(v, str) and v:
                addrs.add(v)
    return addrs


def parse_report(report: dict) -> RugReport:
    pools = _pool_addresses(report)
    holders = [h for h in report.get("topHolders") or [] if isinstance(h, dict)]
    non_pool = [h for h in holders
                if h.get("owner") not in pools and h.get("address") not in pools]
    top10 = None
    if holders:
        top10 = sum(float(h.get("pct") or 0) for h in non_pool[:10])

    token = report.get("token") or {}
    creator_pct = None
    supply = token.get("supply")
    creator_balance = report.get("creatorBalance")
    if supply and creator_balance is not None:
        try:
            creator_pct = 100 * float(creator_balance) / float(supply)
        except (TypeError, ValueError, ZeroDivisionError):
            creator_pct = None

    lp_locked = None
    markets = [m for m in report.get("markets") or [] if isinstance(m, dict)]
    if markets:
        # marché principal = celui qui a le plus de liquidité verrouillée en USD, sinon le 1er
        def _lp(m):
            return (m.get("lp") or {})
        main = max(markets, key=lambda m: float(_lp(m).get("quoteUSD") or _lp(m).get("lpLockedUSD") or 0))
        val = _lp(main).get("lpLockedPct")
        lp_locked = float(val) if val is not None else None

    danger = [r.get("name", "?") for r in report.get("risks") or []
              if str(r.get("level", "")).lower() == "danger"]

    insider_pct = None
    if holders:
        insider_pct = sum(float(h.get("pct") or 0) for h in non_pool if h.get("insider"))

    total_holders = report.get("totalHolders")
    return RugReport(
        score_normalised=report.get("score_normalised"),
        total_holders=int(total_holders) if total_holders is not None else None,
        top10_pct_ex_pools=top10,
        creator_pct=creator_pct,
        lp_locked_pct=lp_locked,
        rugged=bool(report.get("rugged")),
        danger_risks=danger,
        mint_authority=token.get("mintAuthority"),
        freeze_authority=token.get("freezeAuthority"),
        insider_pct=insider_pct,
    )


class RugCheck:
    def __init__(self):
        self.client = RateLimitedClient("https://api.rugcheck.xyz", min_interval_sec=2.5)

    def report(self, mint: str) -> RugReport | None:
        try:
            data = self.client.get(f"/v1/tokens/{mint}/report")
        except ApiError as exc:
            log.warning("RugCheck indisponible pour %s : %s", mint[:8], exc)
            return None
        if not isinstance(data, dict):
            return None
        return parse_report(data)
