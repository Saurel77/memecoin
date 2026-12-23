"""Garde-fous : les limites que la partie apprise du bot (score, futures règles apprises) ne peut JAMAIS dépasser.

Principe :
- les valeurs des garde-fous sont celles que l'utilisateur a choisies dans le profil (mise, stop, perte max par
  jour, contrôles de sécurité…) ; le verrou du mode réel et le « profil claude = simulation » sont dans le code ;
- toute décision apprise passe par ces fonctions, qui peuvent seulement la ramener dans les limites, jamais
  les élargir ;
- ce module ne lit ni n'écrit aucun fichier de réglages : une partie apprise ne peut donc pas s'en servir
  pour modifier un profil.
"""
from __future__ import annotations

from .config import Config

# Réglages protégés et sens dans lequel une partie apprise a le droit de les changer.
#   "lower"  : seulement les baisser        "higher" : seulement les monter
#   "true"   : seulement les activer         "superset" : seulement ajouter des éléments
#   "paper"  : seule valeur permise « paper »
PROTECTED: dict[str, str] = {
    # mise et pertes
    "position.trade_size_sol": "lower",
    "position.migrated_size_pct": "lower",
    "position.max_open_positions": "lower",
    "exit.stop_loss_pct": "lower",
    "risk.max_daily_loss_pct": "lower",
    "risk.max_consecutive_losses": "lower",
    "risk.pause_after_losses_min": "higher",
    "risk.sol_reserve": "higher",
    "risk.paper_only": "true",
    "general.mode": "paper",
    # contrôles de sécurité
    "safety.require_mint_authority_revoked": "true",
    "safety.require_freeze_authority_revoked": "true",
    "safety.reject_dangerous_token2022": "true",
    "safety.creator_blacklist": "superset",
    "safety.check_linked_wallets": "true",
    "safety.max_linked_pct": "lower",
    "bonding.reject_if_dev_sells": "true",
    "exit.dev_sell_exit": "true",
    "migrated.max_rugcheck_score": "lower",
    "migrated.min_lp_locked_pct": "higher",
    "migrated.max_creator_pct": "lower",
    "migrated.max_insider_pct": "lower",
}


def _get(cfg: Config, path: str):
    sec, key = path.split(".")
    return getattr(getattr(cfg, sec), key)


def allowed(cfg: Config, path: str, value) -> bool:
    """Une partie apprise peut-elle mettre `path` à `value` ? Toujours oui pour un réglage non protégé."""
    rule = PROTECTED.get(path)
    if rule is None:
        return True
    cur = _get(cfg, path)
    try:
        if rule == "lower":
            return float(value) <= float(cur)
        if rule == "higher":
            return float(value) >= float(cur)
        if rule == "true":
            return bool(value) or not bool(cur)
        if rule == "superset":
            return set(cur or []) <= set(value or [])
        if rule == "paper":
            return value == "paper"
    except (TypeError, ValueError):
        return False
    return False


def filter_overrides(cfg: Config, overrides: dict) -> tuple[dict, list[str]]:
    """Garde les changements proposés par une partie apprise qui respectent les garde-fous.
    Renvoie (changements acceptés, changements refusés avec la raison)."""
    ok, refused = {}, []
    for path, value in (overrides or {}).items():
        if allowed(cfg, path, value):
            ok[path] = value
        else:
            refused.append(f"{path} = {value!r} refusé (garde-fou : {PROTECTED[path]}, actuel {_get(cfg, path)!r})")
    return ok, refused


def max_size_sol(cfg: Config, migrated: bool = False) -> float:
    size = cfg.position.trade_size_sol
    if migrated:
        size *= min(1.0, max(cfg.position.migrated_size_pct, 0.0) / 100)
    return max(0.0, size)


def clamp_size(cfg: Config, sol: float, migrated: bool = False) -> float:
    """Mise ramenée entre 0 et la mise max du profil (réduite sur les tokens migrés)."""
    try:
        sol = float(sol)
    except (TypeError, ValueError):
        return 0.0
    if sol != sol:                      # NaN
        return 0.0
    return round(min(max(sol, 0.0), max_size_sol(cfg, migrated)), 9)


def clamp_stop(cfg: Config, stop_pct: float) -> float:
    """Stop proposé ramené sous la perte max par trade du profil (il peut être plus serré, jamais plus large)."""
    try:
        stop_pct = float(stop_pct)
    except (TypeError, ValueError):
        return cfg.exit.stop_loss_pct
    if stop_pct != stop_pct or stop_pct <= 0:
        return cfg.exit.stop_loss_pct
    return min(stop_pct, cfg.exit.stop_loss_pct)
