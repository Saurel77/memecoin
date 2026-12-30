"""Lecture on-chain via un RPC Solana (vérification des autorités du token)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import credits
from .http import ApiError, RateLimitedClient

log = logging.getLogger(__name__)

TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# Extensions Token-2022 qui permettent de bloquer/prendre/taxer tes tokens
DANGEROUS_EXTENSIONS = {
    "permanentDelegate", "transferHook", "nonTransferable",
    "defaultAccountState", "pausableConfig",
}


WSOL_MINT = "So11111111111111111111111111111111111111112"


@dataclass
class MintInfo:
    mint_authority: str | None
    freeze_authority: str | None
    decimals: int
    is_token_2022: bool
    dangerous_extensions: list[str] = field(default_factory=list)
    transfer_fee_bps: int = 0


class SolanaRpc:
    def __init__(self, url: str, max_rps: float = 8):
        self.client = RateLimitedClient(url, min_interval_sec=1 / max(0.5, max_rps))
        self.url = url
        self.metered = credits.is_helius(url)          # crédits Helius comptés (bot/credits.py)
        self.curve_creators: dict[str, str | None] = {}   # courbe -> créateur lu dans le compte (bot/creators.py)

    def call(self, method: str, params: list):
        if self.metered:
            credits.METER.note_rpc(method)
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        data = self.client.post(self.url, json=payload)
        if "error" in data:
            raise ApiError(f"RPC {method} : {data['error']}")
        return data.get("result")

    def get_curve_reserves(self, curve_key: str) -> tuple[float, float, bool] | None:
        """(SOL virtuels, tokens virtuels, terminée) lus directement dans le compte de la bonding curve."""
        import base64
        import struct
        res = self.call("getAccountInfo", [curve_key, {"encoding": "base64", "commitment": "processed"}])
        value = (res or {}).get("value")
        if not value:
            return None
        raw = base64.b64decode((value.get("data") or [""])[0])
        if len(raw) < 49:
            return None
        vtok, vsol = struct.unpack_from("<QQ", raw, 8)
        return vsol / 1e9, vtok / 1e6, bool(raw[48])

    def get_amm_price_sol(self, pool: str) -> float | None:
        """Prix d'un token migré (en SOL) lu directement dans les réserves de son pool PumpSwap."""
        r = self.get_amm_reserves(pool)
        return r[0] / r[1] if r and r[1] else None

    def get_amm_reserves(self, pool: str) -> tuple[float, float] | None:
        """Réserves (SOL, tokens) du pool PumpSwap d'un token migré."""
        vaults = self._pool_vaults(pool)
        if vaults is None:
            return None
        res = self.call("getMultipleAccounts", [list(vaults[2:]), {"encoding": "base64", "commitment": "processed"}])
        vals = (res or {}).get("value") or []
        return self._reserves(vaults, vals)

    def get_many_amm_reserves(self, pools: list[str]) -> dict[str, tuple[float, float]]:
        """Réserves de plusieurs pools en un appel pour 50 (adresses des coffres gardées en mémoire)."""
        known = [(p, v) for p, v in ((p, self._pool_vaults(p)) for p in pools) if v is not None]
        out: dict[str, tuple[float, float]] = {}
        for i in range(0, len(known), 50):
            part = known[i:i + 50]
            keys = [k for _p, v in part for k in v[2:]]
            res = self.call("getMultipleAccounts", [keys, {"encoding": "base64", "commitment": "processed"}])
            vals = (res or {}).get("value") or []
            for j, (pool, vaults) in enumerate(part):
                r = self._reserves(vaults, vals[2 * j:2 * j + 2])
                if r:
                    out[pool] = r
        return out

    def _pool_vaults(self, pool: str) -> tuple | None:
        """(mint base, mint quote, coffre base, coffre quote) d'un pool PumpSwap."""
        import base64
        from .chainstream import b58encode
        cache = self.__dict__.setdefault("_amm_vaults", {})
        vaults = cache.get(pool)
        if vaults is None:
            res = self.call("getAccountInfo", [pool, {"encoding": "base64"}])
            value = (res or {}).get("value")
            if not value:
                return None
            raw = base64.b64decode((value.get("data") or [""])[0])
            if len(raw) < 203:
                return None
            # Pool PumpSwap : discriminant(8) bump(1) index(2) creator(32) base_mint quote_mint lp_mint base_vault quote_vault
            vaults = (b58encode(raw[43:75]), b58encode(raw[75:107]), b58encode(raw[139:171]), b58encode(raw[171:203]))
            cache[pool] = vaults
        return vaults

    @staticmethod
    def _reserves(vaults: tuple, vals: list) -> tuple[float, float] | None:
        import base64
        import struct
        base_mint, quote_mint = vaults[:2]
        if len(vals) != 2 or not all(vals):
            return None
        amounts = []
        for v in vals:
            raw = base64.b64decode((v.get("data") or [""])[0])
            if len(raw) < 72:
                return None
            amounts.append(struct.unpack_from("<Q", raw, 64)[0])
        base_amt, quote_amt = amounts
        if not base_amt or not quote_amt:
            return None
        if quote_mint == WSOL_MINT:
            return quote_amt / 1e9, base_amt / 1e6
        if base_mint == WSOL_MINT:
            return base_amt / 1e9, quote_amt / 1e6
        return None

    def get_curves(self, curve_keys: list[str]) -> dict[str, tuple[float, float, bool]]:
        """Réserves de plusieurs bonding curves en un seul appel (getMultipleAccounts, 100 max)."""
        import base64
        import struct
        out: dict[str, tuple[float, float, bool]] = {}
        for i in range(0, len(curve_keys), 100):
            keys = curve_keys[i:i + 100]
            res = self.call("getMultipleAccounts", [keys, {"encoding": "base64", "commitment": "processed"}])
            for key, value in zip(keys, (res or {}).get("value") or []):
                if not value:
                    continue
                raw = base64.b64decode((value.get("data") or [""])[0])
                if len(raw) >= 49:
                    vtok, vsol = struct.unpack_from("<QQ", raw, 8)
                    out[key] = (vsol / 1e9, vtok / 1e6, bool(raw[48]))
                if len(raw) >= 81 and key not in self.curve_creators:     # créateur officiel (bot/creators.py)
                    from .creators import creator_from_curve
                    if len(self.curve_creators) > 20_000:
                        self.curve_creators.clear()
                    self.curve_creators[key] = creator_from_curve(raw)
        return out

    def get_mint_info(self, mint: str) -> MintInfo | None:
        try:
            res = self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        except ApiError as exc:
            log.warning("RPC getAccountInfo échoué pour %s : %s", mint[:8], exc)
            return None
        value = (res or {}).get("value")
        if not value:
            return None
        parsed = ((value.get("data") or {}).get("parsed") or {})
        info = parsed.get("info") or {}
        exts = info.get("extensions") or []
        dangerous, fee_bps = [], 0
        for ext in exts:
            name = ext.get("extension")
            if name in DANGEROUS_EXTENSIONS:
                dangerous.append(name)
            if name == "transferFeeConfig":
                state = ext.get("state") or {}
                newer = state.get("newerTransferFee") or {}
                older = state.get("olderTransferFee") or {}
                fee_bps = max(int(newer.get("transferFeeBasisPoints") or 0),
                              int(older.get("transferFeeBasisPoints") or 0))
        return MintInfo(
            mint_authority=info.get("mintAuthority"),
            freeze_authority=info.get("freezeAuthority"),
            decimals=int(info.get("decimals") or 0),
            is_token_2022=value.get("owner") == TOKEN_2022_PROGRAM,
            dangerous_extensions=dangerous,
            transfer_fee_bps=fee_bps,
        )

    def get_sol_balance(self, pubkey: str) -> float:
        res = self.call("getBalance", [pubkey, {"commitment": "confirmed"}])
        return int((res or {}).get("value", 0)) / 1e9

    def get_token_balance_raw(self, owner: str, mint: str) -> int:
        res = self.call("getTokenAccountsByOwner",
                        [owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = 0
        for acc in (res or {}).get("value", []):
            amt = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}) \
                .get("info", {}).get("tokenAmount", {}).get("amount")
            total += int(amt or 0)
        return total

    # ---------- envoi de transactions (mode live) ----------
    def send_transaction(self, signed_b64: str) -> str:
        return self.call("sendTransaction", [signed_b64, {
            "encoding": "base64", "skipPreflight": False, "maxRetries": 3, "preflightCommitment": "confirmed"}])

    def wait_confirmation(self, signature: str, timeout: float = 45) -> bool:
        import time as _t
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            res = self.call("getSignatureStatuses", [[signature], {"searchTransactionHistory": False}])
            status = ((res or {}).get("value") or [None])[0]
            if status:
                if status.get("err"):
                    return False
                if status.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True
            _t.sleep(1.5)
        return False

    def get_asset(self, mint: str) -> dict:
        """Infos d'un token via l'API DAS de Helius : nom, symbole, adresse des métadonnées."""
        res = self.call("getAsset", {"id": mint}) or {}
        content = res.get("content") or {}
        meta = content.get("metadata") or {}
        return {"name": meta.get("name") or "", "symbol": meta.get("symbol") or "",
                "uri": content.get("json_uri") or ""}

    # ---------- historique (pré-filtres bundlers / insiders) ----------
    def get_signatures(self, address: str, limit: int = 100, before: str | None = None) -> list[dict]:
        opts = {"limit": limit, "commitment": "confirmed"}
        if before:
            opts["before"] = before
        return self.call("getSignaturesForAddress", [address, opts]) or []

    def get_first_signatures(self, address: str, limit: int = 100) -> list[dict]:
        """Les premières transactions réussies d'une adresse, de la plus ancienne à la plus récente
        (getTransactionsForAddress, propre à Helius ; 10 crédits)."""
        res = self.call("getTransactionsForAddress", [address, {
            "transactionDetails": "signatures", "sortOrder": "asc", "limit": limit, "commitment": "confirmed",
            "filters": {"status": "succeeded"}}])
        return (res or {}).get("data") or []

    _tx_version = 0     # version de transaction max acceptée (Solana en ajoute de nouvelles)

    def get_transaction(self, signature: str) -> dict | None:
        import re as _re
        for _ in range(3):
            try:
                return self.call("getTransaction", [signature, {
                    "encoding": "jsonParsed", "commitment": "confirmed",
                    "maxSupportedTransactionVersion": self._tx_version}])
            except ApiError as exc:
                # -32015 : « Transaction version (N) is not supported » -> on réessaie avec la version N
                m = _re.search(r"-32015.*?version \(?(\d+)\)?", str(exc), _re.S)
                if not m or int(m.group(1)) <= self._tx_version:
                    raise
                SolanaRpc._tx_version = int(m.group(1))
                log.info("Le RPC utilise des transactions version %d : adaptation automatique", SolanaRpc._tx_version)
        return None


def token_deltas(tx: dict, mint: str) -> dict[str, float]:
    """Variation du solde (unités affichées) de `mint` pour chaque propriétaire dans une transaction."""
    meta = (tx or {}).get("meta") or {}
    if meta.get("err"):
        return {}

    def balances(key):
        out: dict[str, float] = {}
        for b in meta.get(key) or []:
            if b.get("mint") != mint or not b.get("owner"):
                continue
            ui = (b.get("uiTokenAmount") or {})
            amt = ui.get("uiAmount")
            if amt is None:
                try:
                    amt = int(ui.get("amount") or 0) / 10 ** int(ui.get("decimals") or 0)
                except (TypeError, ValueError):
                    amt = 0
            out[b["owner"]] = out.get(b["owner"], 0.0) + float(amt or 0)
        return out

    pre, post = balances("preTokenBalances"), balances("postTokenBalances")
    return {o: post.get(o, 0.0) - pre.get(o, 0.0) for o in set(pre) | set(post)}
