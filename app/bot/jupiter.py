"""Cotations et swaps via l'API Swap V2 de Jupiter."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .http import ApiError, RateLimitedClient

log = logging.getLogger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000


@dataclass
class Quote:
    in_amount: int
    out_amount: int
    price_impact_pct: float | None
    transaction: str | None
    request_id: str | None
    raw: dict


def _price_impact(data: dict) -> float | None:
    """Impact prix en % (valeur absolue). Jupiter le renvoie sous plusieurs formes."""
    if data.get("priceImpactPct") not in (None, ""):
        try:
            return abs(float(data["priceImpactPct"])) * 100  # fraction -> %
        except (TypeError, ValueError):
            pass
    if data.get("priceImpact") not in (None, ""):
        try:
            return abs(float(data["priceImpact"]))  # déjà en %
        except (TypeError, ValueError):
            pass
    return None


class Jupiter:
    def __init__(self, base_url: str, api_key: str | None = None):
        headers = {"x-api-key": api_key} if api_key else None
        # sans clé : 0,5 req/s ; clé gratuite : 1 req/s
        interval = 1.05 if api_key else 2.1
        self.client = RateLimitedClient(base_url, min_interval_sec=interval, headers=headers)
        self.exec_client = RateLimitedClient(base_url, min_interval_sec=0.1, headers=headers)

    def quote(self, input_mint: str, output_mint: str, amount: int,
              slippage_bps: int, taker: str | None = None) -> Quote | None:
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(int(amount)),
            "slippageBps": str(int(slippage_bps)),
        }
        if taker:
            params["taker"] = taker
        try:
            data = self.client.get("/order", params=params)
        except ApiError as exc:
            log.debug("Jupiter /order échoué : %s", exc)
            return None
        if not isinstance(data, dict) or data.get("errorCode") or not data.get("outAmount"):
            log.debug("Pas de route Jupiter : %s", (data or {}).get("errorMessage") if isinstance(data, dict) else data)
            return None
        return Quote(
            in_amount=int(data.get("inAmount") or amount),
            out_amount=int(data["outAmount"]),
            price_impact_pct=_price_impact(data),
            transaction=data.get("transaction") or None,
            request_id=data.get("requestId"),
            raw=data,
        )

    def execute(self, signed_tx_b64: str, request_id: str) -> dict:
        return self.exec_client.post("/execute", json={
            "signedTransaction": signed_tx_b64,
            "requestId": request_id,
        })
