"""Données de marché via l'API publique DexScreener."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .http import ApiError, RateLimitedClient

log = logging.getLogger(__name__)

CHAIN = "solana"
BONDING_DEX = {"pumpfun"}          # paire de la bonding curve pump.fun sur DexScreener
WSOL = "So11111111111111111111111111111111111111112"
MAX_ADDRESSES_PER_CALL = 30


@dataclass
class TokenMarket:
    mint: str
    symbol: str
    name: str
    pair_address: str
    dex_id: str
    quote_symbol: str
    price_usd: float
    liquidity_usd: float
    volume_h24: float
    volume_h1: float
    change_m5: float
    change_h1: float
    buys_h1: int
    sells_h1: int
    market_cap: float
    created_at_ms: int | None
    url: str
    buys_m5: int = 0
    sells_m5: int = 0

    @property
    def age_hours(self) -> float | None:
        if not self.created_at_ms:
            return None
        return (time.time() * 1000 - self.created_at_ms) / 3_600_000

    @property
    def buy_sell_ratio_h1(self) -> float:
        if self.sells_h1 <= 0:
            return float(self.buys_h1) if self.buys_h1 else 0.0
        return self.buys_h1 / self.sells_h1


def _num(value, default=0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def parse_pair(pair: dict) -> TokenMarket | None:
    try:
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        txns_h1 = (pair.get("txns") or {}).get("h1") or {}
        volume = pair.get("volume") or {}
        change = pair.get("priceChange") or {}
        liq = pair.get("liquidity") or {}
        price = _num(pair.get("priceUsd"))
        if not base.get("address") or price <= 0:
            return None
        return TokenMarket(
            mint=base["address"],
            symbol=base.get("symbol") or "?",
            name=base.get("name") or "",
            pair_address=pair.get("pairAddress") or "",
            dex_id=pair.get("dexId") or "",
            quote_symbol=(quote.get("symbol") or "").upper(),
            price_usd=price,
            liquidity_usd=_num(liq.get("usd")),
            volume_h24=_num(volume.get("h24")),
            volume_h1=_num(volume.get("h1")),
            change_m5=_num(change.get("m5")),
            change_h1=_num(change.get("h1")),
            buys_h1=int(_num(txns_h1.get("buys"))),
            sells_h1=int(_num(txns_h1.get("sells"))),
            market_cap=_num(pair.get("marketCap")) or _num(pair.get("fdv")),
            created_at_ms=int(pair["pairCreatedAt"]) if pair.get("pairCreatedAt") else None,
            url=pair.get("url") or "",
            buys_m5=int(_num(((pair.get("txns") or {}).get("m5") or {}).get("buys"))),
            sells_m5=int(_num(((pair.get("txns") or {}).get("m5") or {}).get("sells"))),
        )
    except Exception as exc:  # données malformées : on ignore la paire
        log.debug("Paire illisible ignorée : %s", exc)
        return None


class DexScreener:
    def __init__(self):
        # 60 req/min sur les endpoints "boosts/profiles", 300 req/min sur les paires
        self.slow = RateLimitedClient("https://api.dexscreener.com", min_interval_sec=1.1)
        self.fast = RateLimitedClient("https://api.dexscreener.com", min_interval_sec=0.25)

    def discover_mints(self) -> list[str]:
        """Adresses de tokens Solana mises en avant récemment sur DexScreener."""
        mints: list[str] = []
        for path in ("/token-boosts/latest/v1", "/token-boosts/top/v1", "/token-profiles/latest/v1"):
            try:
                data = self.slow.get(path)
            except ApiError as exc:
                log.warning("DexScreener %s indisponible : %s", path, exc)
                continue
            if isinstance(data, dict):
                data = data.get("data") or []
            for item in data or []:
                if item.get("chainId") == CHAIN and item.get("tokenAddress"):
                    mints.append(item["tokenAddress"])
        return list(dict.fromkeys(mints))  # dédoublonne en gardant l'ordre

    def get_markets(self, mints: list[str], preferred_pairs: dict[str, str] | None = None,
                    exclude_dex: set[str] | None = None,
                    names: dict[str, tuple[str, str]] | None = None) -> dict[str, TokenMarket]:
        """Pour chaque token : la paire préférée si fournie (celle de l'achat), sinon la plus liquide.
        exclude_dex : types de paires ignorés (ex. la bonding curve « pumpfun » pour un token migré).
        names : rempli avec (symbole, nom) trouvés sur n'importe quelle paire."""
        preferred_pairs = preferred_pairs or {}
        exclude_dex = exclude_dex or set()
        best: dict[str, TokenMarket] = {}
        locked: set[str] = set()
        mints = list(dict.fromkeys(mints))
        for i in range(0, len(mints), MAX_ADDRESSES_PER_CALL):
            chunk = mints[i:i + MAX_ADDRESSES_PER_CALL]
            try:
                data = self.fast.get(f"/tokens/v1/{CHAIN}/{','.join(chunk)}")
            except ApiError as exc:
                log.warning("DexScreener paires indisponibles : %s", exc)
                continue
            if isinstance(data, dict):
                data = data.get("pairs") or []
            for pair in data or []:
                if pair.get("chainId") not in (None, CHAIN):
                    continue
                m = parse_pair(pair)
                if m is None or m.mint not in chunk:
                    continue
                if names is not None and m.symbol and m.symbol != "?":
                    names.setdefault(m.mint, (m.symbol, m.name))
                if m.mint in locked or m.dex_id in exclude_dex:
                    continue
                if preferred_pairs.get(m.mint) == m.pair_address:
                    best[m.mint] = m
                    locked.add(m.mint)
                elif m.mint not in best or m.liquidity_usd > best[m.mint].liquidity_usd:
                    best[m.mint] = m
        return best
