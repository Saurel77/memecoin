"""Portefeuilles liés : repérer quelqu'un qui découpe un gros paquet de tokens sur plusieurs portefeuilles
pour que ça ne se voie pas (ex. ALFRED le 01/12 : top 10 à 9 %, puis −98 % d'un coup).

Méthode (gratuite, via le RPC) :
1. les plus gros détenteurs actuels du token (getTokenLargestAccounts) et leurs propriétaires ;
2. pour chaque portefeuille récent (peu de transactions), sa toute première transaction : qui lui a envoyé
   ses premiers SOL (« la source ») ;
3. les portefeuilles financés par la même source, ou financés par un autre détenteur, forment un groupe :
   on additionne ce qu'ils détiennent.
Les sources très actives (plateformes d'échange, gros services) sont ignorées : elles financent des milliers
de gens sans lien entre eux.
Limites : un vendeur prudent qui passe par une plateforme d'échange ou par plusieurs intermédiaires n'est
pas repéré. C'est un filtre en plus, pas une garantie.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

TOP_N = 20               # détenteurs examinés
FRESH_TXS = 40           # moins de transactions que ça = portefeuille récent
BUSY_SOURCE_TXS = 1000   # source avec au moins autant de transactions = plateforme / service, ignorée
MIN_HOLDER_PCT = 0.2     # on ignore les poussières


@dataclass
class LinkedResult:
    ok: bool
    max_group_pct: float = 0.0
    groups: list = field(default_factory=list)       # [{"source", "wallets", "pct"}]
    fresh_pct: float = 0.0
    holders: int = 0
    error: str = ""

    def summary(self) -> str:
        if not self.ok:
            return f"non vérifié ({self.error[:60]})"
        if not self.groups:
            return f"aucun groupe parmi les {self.holders} plus gros détenteurs"
        g = self.groups[0]
        return f"{len(g['wallets'])} portef. financés par la même source : {g['pct']:.1f} %"


def _first_funder(tx: dict, wallet: str) -> str | None:
    """Qui a envoyé des SOL à `wallet` dans cette transaction (sinon : qui l'a payée)."""
    if not tx:
        return None
    msg = ((tx.get("transaction") or {}).get("message") or {})
    instrs = list(msg.get("instructions") or [])
    for inner in ((tx.get("meta") or {}).get("innerInstructions") or []):
        instrs += inner.get("instructions") or []
    for ins in instrs:
        p = ins.get("parsed")
        if not isinstance(p, dict) or ins.get("program") != "system":
            continue
        info = p.get("info") or {}
        if p.get("type") in ("transfer", "transferWithSeed", "createAccount", "createAccountWithSeed") \
                and wallet in (info.get("destination"), info.get("newAccount")):
            src = info.get("source")
            if src and src != wallet:
                return src
    keys = msg.get("accountKeys") or []
    if keys:
        k0 = keys[0].get("pubkey") if isinstance(keys[0], dict) else keys[0]
        if k0 and k0 != wallet:
            return k0
    return None


def find_linked(rpc, mint: str, exclude: set | None = None, top_n: int = TOP_N) -> LinkedResult:
    exclude = set(exclude or ())
    try:
        supply_ui = float((((rpc.call("getTokenSupply", [mint]) or {}).get("value") or {}).get("uiAmount")) or 0)
        largest = ((rpc.call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}]) or {}).get("value") or [])
        if not supply_ui or not largest:
            return LinkedResult(False, error="détenteurs illisibles")
        accts = [a["address"] for a in largest[:top_n]]
        infos = (rpc.call("getMultipleAccounts", [accts, {"encoding": "jsonParsed"}]) or {}).get("value") or []
        holders: dict[str, float] = {}
        for a, info in zip(largest[:top_n], infos):
            owner = ((((info or {}).get("data") or {}).get("parsed") or {}).get("info") or {}).get("owner")
            pct = float(a.get("uiAmount") or 0) / supply_ui * 100
            if not owner or owner in exclude or pct >= 50 or pct < MIN_HOLDER_PCT:
                continue                       # courbe / pool / poussière
            holders[owner] = holders.get(owner, 0.0) + pct
        funder: dict[str, str] = {}
        fresh_pct = 0.0
        for w, pct in holders.items():
            sigs = rpc.get_signatures(w, limit=100)
            if len(sigs) < FRESH_TXS:
                fresh_pct += pct
            if not sigs or len(sigs) >= 100:
                continue                       # portefeuille ancien : on ne remonte pas à sa création
            src = _first_funder(rpc.get_transaction(sigs[-1]["signature"]), w)
            if src:
                funder[w] = src
        # sources partagées par au moins 2 détenteurs (ou source = un autre détenteur)
        by_src: dict[str, list[str]] = {}
        for w, src in funder.items():
            by_src.setdefault(src, []).append(w)
        groups = []
        for src, ws in by_src.items():
            members = set(ws) | ({src} if src in holders else set())
            if len(members) < 2:
                continue
            if src not in holders and len(rpc.get_signatures(src, limit=BUSY_SOURCE_TXS)) >= BUSY_SOURCE_TXS:
                continue                       # plateforme d'échange / service : pas un lien
            groups.append({"source": src, "wallets": sorted(members),
                           "pct": round(sum(holders.get(m, 0.0) for m in members), 2)})
        groups.sort(key=lambda g: -g["pct"])
        return LinkedResult(True, groups[0]["pct"] if groups else 0.0, groups, round(fresh_pct, 2), len(holders))
    except Exception as exc:
        log.debug("Portefeuilles liés illisibles pour %s : %s", mint[:8], exc)
        return LinkedResult(False, error=str(exc)[:120])
