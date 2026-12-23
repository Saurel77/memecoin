"""Portefeuilles « neufs » parmi les 20 premiers acheteurs (mesure, pas un filtre).

Neuf = même seuil que la pré-analyse : au plus `prefilter.fresh_wallet_max_txs` transactions dans tout l'historique
du portefeuille (en direct : au moment de la vérification, son achat sur ce coin compris ; dans l'historique : avant
son achat, + 1 pour l'achat).

Premiers acheteurs = les 20 premiers portefeuilles qui achètent, dans l'ordre, sans le créateur ni les bundlers
(achat dans le bloc de création, déjà mesurés par « bundlers % »).

Mesures (photo à 20 s et 45 s) :
- neufs_n : nombre de portefeuilles neufs parmi les premiers acheteurs vérifiés ;
- neufs_part_acheteurs : leur part (%) des premiers acheteurs vérifiés ;
- neufs_part_offre : part de l'offre (%) qu'ils détiennent au moment de la photo ;
- neufs_verifies / neufs_acheteurs : premiers acheteurs vérifiés / connus (une vérification peut manquer en direct).
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .tracker import PUMP_SUPPLY

log = logging.getLogger(__name__)

FIRST_N = 20
FRESH_TTL_SEC = 600          # un portefeuille neuf peut cesser de l'être : revérifié après 10 min
CACHE_MAX = 50_000
KEYS = ("neufs_n", "neufs_part_acheteurs", "neufs_part_offre", "neufs_verifies", "neufs_acheteurs")


def first_buyers(ordered: list[str], creator: str, bundlers, n: int = FIRST_N, exclude=()) -> list[str]:
    """Les n premiers acheteurs distincts, sans le créateur, les bundlers ni `exclude` (la courbe)."""
    skip = set(bundlers or ()) | set(exclude or ()) | {creator}
    out: list[str] = []
    for w in ordered:
        if w and w not in skip and w not in out:
            out.append(w)
            if len(out) >= n:
                break
    return out


def measure(first: list[str], balances: dict, fresh: dict) -> dict:
    """fresh : portefeuille -> True / False (None ou absent : pas encore vérifié)."""
    checked = [w for w in first if fresh.get(w) is not None]
    new = [w for w in checked if fresh[w]]
    return {"neufs_n": len(new),
            "neufs_part_acheteurs": round(len(new) / len(checked) * 100, 1) if checked else None,
            "neufs_part_offre": round(sum(max(0.0, balances.get(w, 0.0)) for w in new) / PUMP_SUPPLY * 100, 2),
            "neufs_verifies": len(checked), "neufs_acheteurs": len(first)}


class FreshChecker:
    """Vérifie en tâche de fond si les premiers acheteurs sont neufs (1 getSignaturesForAddress = 1 crédit Helius
    par portefeuille). Cache : « pas neuf » est définitif (le nombre de transactions ne fait que croître), « neuf »
    est revérifié après FRESH_TTL_SEC. Les bots qui achètent tous les coins ne sont donc lus qu'une fois."""

    def __init__(self, rpc, max_txs_fn, label: str = "portefeuilles neufs (20 premiers acheteurs)"):
        from . import credits
        self.rpc = rpc
        self.max_txs_fn = max_txs_fn
        self._job = credits.tagged(label, self._check)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="neufs")
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[bool, float]] = {}
        self._pending: set[str] = set()
        self.calls = self.errors = 0

    def status(self, w: str, now: float | None = None) -> bool | None:
        with self._lock:
            c = self._cache.get(w)
        if c is None:
            return None
        fresh, at = c
        if fresh and (now or time.time()) - at > FRESH_TTL_SEC:
            return None
        return fresh

    def statuses(self, wallets, now: float | None = None) -> dict:
        now = now or time.time()
        return {w: self.status(w, now) for w in wallets}

    def request(self, wallets, now: float | None = None):
        now = now or time.time()
        for w in wallets:
            if self.status(w, now) is not None:
                continue
            with self._lock:
                if w in self._pending:
                    continue
                self._pending.add(w)
            try:
                self.pool.submit(self._job, w)
            except RuntimeError:          # pool arrêté (fin du bot)
                with self._lock:
                    self._pending.discard(w)
                return

    def _check(self, w: str):
        try:
            max_txs = int(self.max_txs_fn())
            hist = self.rpc.get_signatures(w, limit=max_txs + 1)
            fresh = len(hist) <= max_txs
            with self._lock:
                self.calls += 1
                if len(self._cache) >= CACHE_MAX:
                    for k in list(self._cache)[:CACHE_MAX // 5]:
                        self._cache.pop(k, None)
                self._cache[w] = (fresh, time.time())
        except Exception as exc:
            with self._lock:
                self.errors += 1
            log.debug("portefeuille neuf ? %s illisible : %s", w[:8], exc)
        finally:
            with self._lock:
                self._pending.discard(w)

    def shutdown(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
