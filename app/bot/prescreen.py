"""Pré-analyse on-chain des premières secondes d'un token : bundlers, snipers, insiders.

Pourquoi passer par la blockchain ? Les achats « bundlés » ont lieu dans le même bloc
que la création : ils sont déjà passés quand le bot s'abonne aux trades du token,
le flux temps réel ne les voit donc jamais. On relit l'historique du token via le RPC.

Définitions utilisées :
- bundler : portefeuille (autre que le créateur) qui achète dans le même bloc que la création ;
- sniper  : portefeuille qui achète juste après, dans la « fenêtre snipers » ;
- insider : bundler, ou premier acheteur dont le portefeuille est « neuf »
            (quasiment aucune transaction avant ce token : créé pour l'occasion).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .config import Config
from .solana_rpc import SolanaRpc, token_deltas
from .tracker import PUMP_SUPPLY

log = logging.getLogger(__name__)

SLOT_SEC = 0.4          # durée moyenne d'un bloc Solana
MAX_PAGES = 5
SIG_PAGE = 1000        # signatures par page (même coût qu'une page de 100 : 1 crédit)
MAX_EARLY_TX = 25
ASC_PAGE = 200         # lecture dans l'ordre (Helius) quand la création n'est pas retrouvée en remontant

@dataclass
class EarlyData:
    """Ce que le moteur transmet à la pré-analyse (copie : le moteur continue de son côté)."""
    mint: str
    creator: str
    create_sig: str
    curve_key: str


@dataclass
class PrescreenResult:
    mint: str
    ok: bool
    reasons: list[str] = field(default_factory=list)
    error: str = ""
    bundlers: set = field(default_factory=set)
    snipers: set = field(default_factory=set)
    insiders: set = field(default_factory=set)
    early_balances: dict = field(default_factory=dict)   # portefeuille -> tokens achetés tôt
    bundle_pct: float = 0.0
    snipe_pct: float = 0.0
    insider_pct: float = 0.0
    details: dict = field(default_factory=dict)


def _oldest_first(rpc: SolanaRpc, d: EarlyData) -> tuple[int | None, list[dict]]:
    """Coins très actifs : des bots remplissent l'historique de milliers de transactions et la création n'est plus
    retrouvée en remontant (73 coins refusés ainsi au 30/12, dont beaucoup montaient). Helius sait lire dans l'ordre,
    depuis la création. Renvoie (slot de création ou None, signatures réussies)."""
    if not getattr(rpc, "metered", False):          # méthode propre à Helius
        return None, []
    try:
        sigs = rpc.get_first_signatures(d.mint, ASC_PAGE)
    except Exception as exc:
        log.debug("lecture dans l'ordre impossible pour %s : %s", d.mint, exc)
        return None, []
    slot = next((s.get("slot") for s in sigs if s.get("signature") == d.create_sig), None)
    return slot, sigs


def _find_early_signatures(rpc: SolanaRpc, d: EarlyData, window_slots: int) -> tuple[int, list[dict]]:
    """Renvoie (slot de création, signatures des blocs [création, création + fenêtre])."""
    collected: list[dict] = []
    before = None
    create_slot = None
    for _ in range(MAX_PAGES):
        page = rpc.get_signatures(d.mint, limit=SIG_PAGE, before=before)
        if not page:
            break
        collected.extend(page)
        for s in page:
            if s.get("signature") == d.create_sig:
                create_slot = s.get("slot")
        if create_slot is not None or len(page) < SIG_PAGE:
            break
        before = page[-1].get("signature")
    if create_slot is None and len(collected) >= SIG_PAGE * MAX_PAGES:
        create_slot, first = _oldest_first(rpc, d)
        if create_slot is not None:
            collected = first
    if create_slot is None:
        if not collected:
            raise RuntimeError("historique du token introuvable")
        if len(collected) >= SIG_PAGE * MAX_PAGES:
            # Avant le 08/12 : on prenait alors le plus ancien bloc LU, qui n'était pas celui de la création quand
            # des bots remplissaient les pages de transactions échouées (KOLO : 1 910 signatures, 133 réussies)
            # -> bundlers à 0 % au lieu de 19 %. Mieux vaut « vérification impossible » qu'un faux 0 %.
            raise RuntimeError("création introuvable dans l'historique du token")
        create_slot = min(s.get("slot", 0) for s in collected)      # tout l'historique est lu : le plus ancien bloc
    early = [s for s in collected
             if s.get("slot") is not None and create_slot <= s["slot"] <= create_slot + window_slots
             and not s.get("err")]
    early.sort(key=lambda s: s["slot"])
    return create_slot, early[:MAX_EARLY_TX]


def run_prescreen(cfg: Config, rpc: SolanaRpc, d: EarlyData, snipe: bool = False) -> PrescreenResult:
    """snipe=True : version rapide (bloc de création uniquement, pas de vérification des portefeuilles neufs,
    pas de critère « snipers » puisqu'on achète soi-même dans les premières secondes)."""
    p = cfg.prefilter
    res = PrescreenResult(mint=d.mint, ok=True)
    try:
        # snipe : on lit tout ce qui s'est passé depuis la création (quelques secondes) pour compter
        # les premiers acheteurs que le flux temps réel a pu rater ; ils ne comptent pas comme « snipers ».
        window_slots = 50 if snipe else max(1, int(round(p.snipe_window_sec / SLOT_SEC)))
        create_slot, early = _find_early_signatures(rpc, d, window_slots)

        bundle_tokens = snipe_tokens = 0.0
        failures = 0
        for s in early:
            try:
                tx = rpc.get_transaction(s["signature"])
            except Exception as exc:          # une transaction illisible ne bloque pas toute l'analyse
                failures += 1
                last_error = exc
                continue
            if not tx:
                continue
            for owner, delta in token_deltas(tx, d.mint).items():
                # la bonding curve elle-même (reçoit presque toute l'offre à la création) n'est pas un acheteur
                if delta <= 0 or owner in (d.curve_key, d.creator) or delta >= PUMP_SUPPLY * 0.5:
                    continue
                res.early_balances[owner] = res.early_balances.get(owner, 0.0) + delta
                if s["slot"] == create_slot:
                    res.bundlers.add(owner)
                    bundle_tokens += delta
                else:
                    res.snipers.add(owner)
                    snipe_tokens += delta
        if early and failures > len(early) / 2:
            raise RuntimeError(f"{failures}/{len(early)} transactions illisibles ({last_error})")
        res.snipers -= res.bundlers
        res.bundle_pct = bundle_tokens / PUMP_SUPPLY * 100
        res.snipe_pct = snipe_tokens / PUMP_SUPPLY * 100

        # Portefeuilles « neufs » parmi les plus gros premiers acheteurs
        res.insiders = set(res.bundlers)
        candidates = sorted((w for w in res.early_balances if w not in res.bundlers),
                            key=lambda w: res.early_balances[w], reverse=True)[:0 if snipe else p.insider_check_wallets]
        for w in candidates:
            history = rpc.get_signatures(w, limit=p.fresh_wallet_max_txs + 1)
            if len(history) <= p.fresh_wallet_max_txs:
                res.insiders.add(w)
        res.insider_pct = sum(res.early_balances.get(w, 0.0) for w in res.insiders) / PUMP_SUPPLY * 100
    except Exception as exc:
        res.error = str(exc)[:160]
        if p.reject_if_unverifiable:
            res.ok = False
            res.reasons = [f"vérification on-chain impossible ({res.error[:60]})"]
        else:
            res.details = {"Vérification": "impossible"}
        return res

    res.details = {
        "Bundlers": f"{len(res.bundlers)} portef. · {res.bundle_pct:.1f} %",
        "Snipers": f"{len(res.snipers)} portef. · {res.snipe_pct:.1f} %",
        "Insiders": f"{len(res.insiders)} portef. · {res.insider_pct:.1f} %",
    }
    if res.bundle_pct > p.max_bundle_pct:
        res.reasons.append(f"bundlers : {res.bundle_pct:.1f} % de l'offre > {p.max_bundle_pct:g} %")
    if len(res.bundlers) > p.max_bundle_wallets:
        res.reasons.append(f"{len(res.bundlers)} portefeuilles bundlers > {p.max_bundle_wallets}")
    if not snipe and res.snipe_pct > p.max_early_snipe_pct:
        res.reasons.append(f"snipers : {res.snipe_pct:.0f} % de l'offre > {p.max_early_snipe_pct:g} %")
    if res.insider_pct > p.max_insider_pct:
        res.reasons.append(f"insiders : {res.insider_pct:.1f} % de l'offre > {p.max_insider_pct:g} %")
    res.ok = not res.reasons
    return res
