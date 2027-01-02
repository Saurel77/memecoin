"""Règles de sortie (sans appel réseau : faciles à lire, tester et modifier)."""
from __future__ import annotations

from dataclasses import dataclass

from . import guardrails
from .config import Config
from .portfolio import Position
from .tracker import PUMP_SUPPLY, TokenState

VIRTUAL_SOL = 30.0   # réserve virtuelle initiale d'une bonding curve pump.fun


@dataclass
class ExitDecision:
    sell_fraction: float      # part de ce qu'il reste à vendre (0..1)
    reason: str
    kind: str                 # stop | tp | trailing | dev | holder | liquidity | takeoff | max_hold | manual


MIGRATED_EXIT = "migrés"      # Position.exit_name des coins migrés qui ont leur propre façon de vendre


def migrated_exit_cfg(cfg: Config) -> Config:
    """Réglages de sortie des coins migrés (simulation) : tout vendre à l'objectif, sans « ne décolle pas » ni
    « coin figé ». Le stop ne peut que se resserrer ; les sorties de sécurité (créateur, gros holder, liquidité)
    restent celles du profil."""
    data = cfg.to_dict()
    m = cfg.migrated
    data["exit"].update(take_profit_multiple=m.exit_take_profit_multiple, take_profit_mode="tout",
                        stop_loss_pct=guardrails.clamp_stop(cfg, m.exit_stop_loss_pct), no_takeoff_exit=False,
                        stall_exit=False, max_hold_minutes=m.exit_max_hold_minutes)
    c = Config(data)
    c.warnings = []
    return c


def real_curve_sol(t: TokenState) -> float:
    return max(0.0, t.vsol - VIRTUAL_SOL)


def stall_check(cfg: Config, pos: Position, t: TokenState | None, now: float | None = None,
                trades_ok: bool = True) -> dict | None:
    """Élan d'une position sur la courbe : {"etat": fort | faible | figé, ...}. None si non applicable."""
    import time as _time
    x = cfg.exit
    if t is None or t.migrated or t.source != "bonding":
        return None
    now = now or _time.time()
    m = t.momentum(now, x.stall_window_sec)
    alive_buyers = m["new_buyers"] >= max(x.stall_min_new_buyers, 0) and x.stall_min_new_buyers > 0
    rising = m["trend_pct"] >= 2
    inflow = m["net_sol"] > 0
    if alive_buyers and (inflow or rising):
        etat = "fort"
    elif alive_buyers or inflow or rising:
        etat = "faible"
    else:
        etat = "figé"
    # on ne juge l'élan que si on a vraiment observé toute la fenêtre (pas juste après un redémarrage
    # ni pendant une coupure du flux des trades, où « aucun acheteur » ne voudrait rien dire)
    reliable = trades_ok and now - t.first_seen >= x.stall_window_sec
    return {**m, "etat": etat, "held_sec": round(now - pos.opened_at), "fiable": reliable}


def ladder_levels(cfg: Config) -> list[float]:
    out = []
    for v in cfg.exit.ladder_levels or []:
        try:
            f = float(str(v).replace(",", ".").lower().lstrip("x"))
        except ValueError:
            continue
        if f > 1:
            out.append(f)
    return sorted(set(out))


def after_tp_plan(cfg: Config, pos: Position) -> dict | None:
    """Pour l'affichage : prochain palier et niveau de vente du trailing stop (en x le prix d'achat)."""
    if not pos.tp_done:
        return None
    x = cfg.exit
    peak = max(pos.peak_price_x, pos.price_x)
    trail = x.trailing_stop_pct
    if x.trailing_tight_after_x and peak >= x.trailing_tight_after_x:
        trail = min(trail, x.trailing_tight_pct)
    levels = ladder_levels(cfg)
    return {"price_x": round(pos.price_x, 3), "peak_x": round(peak, 3), "trail_pct": trail,
            "floor_x": round(peak * (1 - trail / 100), 3),
            "next_ladder": levels[pos.ladder_done] if pos.ladder_done < len(levels) else None}


def exit_decision(cfg: Config, pos: Position, t: TokenState | None,
                  liquidity_now: float | None, now: float | None = None, trades_ok: bool = True) -> ExitDecision | None:
    x = cfg.exit
    mult = pos.multiple

    # 1. Stop-loss sur la mise
    if not pos.tp_done and mult <= 1 - x.stop_loss_pct / 100:
        return ExitDecision(1.0, f"stop-loss : x{mult:.2f} (−{(1 - mult) * 100:.0f} %)", "stop")

    # 2. Signaux d'erreur : on sort avant de perdre plus
    if t is not None:
        # (seulement si on connaît le solde actuel du créateur, ex. pas juste après un redémarrage)
        if x.dev_sell_exit and t.creator and pos.entry_dev_tokens > 0 and t.creator in t.balances:
            sold = t.dev_sold_pct(reference=pos.entry_dev_tokens)
            sold_supply = max(0.0, pos.entry_dev_tokens - t.dev_balance()) / PUMP_SUPPLY * 100
            if sold >= max(x.dev_sell_exit_min_pct, 0.5) and sold_supply >= x.dev_sell_exit_min_supply_pct:
                return ExitDecision(1.0, f"le créateur a vendu {sold:.0f} % de ses tokens "
                                         f"({sold_supply:.1f} % de l'offre)", "dev")
        if x.big_holder_exit:
            for wallet, held in pos.entry_big_holders.items():
                now_bal = t.balances.get(wallet, held)
                if held > 0 and (held - now_bal) / held * 100 >= x.big_holder_sell_pct:
                    return ExitDecision(1.0, f"un gros holder ({wallet[:4]}…) a vendu "
                                             f"{(held - now_bal) / held * 100:.0f} % de son sac", "holder")
    if x.liquidity_drop_exit and liquidity_now is not None and pos.entry_liquidity > 0:
        drop = (1 - liquidity_now / pos.entry_liquidity) * 100
        if drop >= x.liquidity_drop_pct:
            return ExitDecision(1.0, f"liquidité en chute de {drop:.0f} %", "liquidity")

    # 3. Objectif atteint
    if not pos.tp_done and mult >= x.take_profit_multiple:
        if x.take_profit_mode == "tout":
            return ExitDecision(1.0, f"objectif x{x.take_profit_multiple:g} atteint (x{mult:.2f})", "tp")
        if x.take_profit_mode == "pourcentage":
            frac = x.take_profit_sell_pct / 100
        else:  # récupérer la mise (+3 % de marge pour les frais)
            frac = min(1.0, pos.cost_sol * 1.03 / pos.last_value_sol) if pos.last_value_sol > 0 else 1.0
        return ExitDecision(frac, f"objectif x{x.take_profit_multiple:g} atteint (x{mult:.2f}) : "
                                  f"vente de {frac * 100:.0f} %", "tp")

    # 4. Après l'objectif : paliers pendant la montée, trailing stop sur le prix pendant la descente
    if pos.tp_done:
        px, peak = pos.price_x, max(pos.peak_price_x, pos.price_x)
        levels = ladder_levels(cfg)
        if pos.ladder_done < len(levels) and px >= levels[pos.ladder_done] and pos.tokens_raw > 0:
            lvl = levels[pos.ladder_done]
            return ExitDecision(min(1.0, x.ladder_sell_pct / 100),
                                f"palier x{lvl:g} atteint (prix x{px:.2f}) : vente de {x.ladder_sell_pct:g} % du reste",
                                "ladder")
        trail = x.trailing_stop_pct
        if x.trailing_tight_after_x and peak >= x.trailing_tight_after_x:
            trail = min(trail, x.trailing_tight_pct)
        if peak > 0 and px > 0:
            drawdown = (1 - px / peak) * 100
        else:                                   # valeur inconnue en prix : ancienne méthode
            drawdown = (1 - pos.last_value_sol / pos.peak_value_sol) * 100 if pos.peak_value_sol > 0 else 0.0
        if drawdown >= trail:
            return ExitDecision(1.0, f"trailing stop : −{drawdown:.0f} % depuis le plus haut (prix x{px:.2f}, "
                                     f"plus haut x{peak:.2f}, x{mult:.2f} au total)", "trailing")

    # 5. Coin figé : plus de nouveaux acheteurs, flux vendeur, prix qui ne monte plus -> on limite la perte
    if x.stall_exit and not pos.tp_done:
        mo = stall_check(cfg, pos, t, now, trades_ok)
        if mo and mo["etat"] == "figé" and mo["fiable"] and mo["held_sec"] >= max(x.stall_grace_sec, 0) \
                and mo["held_sec"] >= x.stall_window_sec * 0.5:
            return ExitDecision(1.0, f"coin figé : {mo['new_buyers']} nouvel acheteur en {x.stall_window_sec:g} s, "
                                     f"flux {mo['net_sol']:+.2f} SOL, prix {mo['trend_pct']:+.0f} % — sortie à x{mult:.2f} "
                                     f"pour limiter la perte", "stall")

    # 6. Ne décolle pas
    if x.no_takeoff_exit and not pos.tp_done and pos.held_minutes >= x.no_takeoff_minutes \
            and pos.peak_multiple < x.no_takeoff_min_multiple:
        held = f"{pos.held_minutes * 60:.0f} s" if pos.held_minutes < 2 else f"{pos.held_minutes:.0f} min"
        return ExitDecision(1.0, f"ne décolle pas : x{mult:.2f} après {held}", "takeoff")

    # 7. Durée max
    if x.max_hold_minutes and pos.held_minutes >= x.max_hold_minutes:
        return ExitDecision(1.0, f"durée max ({x.max_hold_minutes:.0f} min) atteinte", "max_hold")
    return None
