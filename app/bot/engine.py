"""Cœur du bot : reçoit le flux pump.fun, observe/analyse les tokens, achète, gère la position.

Tout l'état est modifié par un seul fil d'exécution (celui du moteur).
L'interface lit un « instantané » reconstruit régulièrement et envoie des commandes
via une file : pas de conflit entre les deux.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from . import chart, credits, guardrails
from .analyzer import Analyzer
from .config import Config, is_claude_profile
from .executors import RAW, amm_reserves
from .dexscreener import BONDING_DEX, WSOL, DexScreener
from .journal import Journal
from .portfolio import Portfolio, Position
from .metadata import SocialResult, check_socials
from .prescreen import EarlyData, PrescreenResult, run_prescreen
from .pumpportal import classify
from .strategy import (MIGRATED_EXIT, ExitDecision, after_tp_plan, exit_decision, migrated_exit_cfg, real_curve_sol,
                       stall_check)
from .tracker import PUMP_SUPPLY, TokenState

log = logging.getLogger("bot")

EVAL_INTERVAL = {"bonding": 3.0, "migrated": 10.0}
SNAPSHOT_AGES = (20, 45, 90, 180)  # « photo standard » : variables mesurées à ces âges (s), pour tous les coins suivis
RAW_AGE = 45                    # trades bruts gardés jusqu'à cet âge ; portefeuilles neufs vérifiés avant
MAX_SHADOW = 30                 # coins déjà décidés gardés en observation jusqu'à leur dernière photo
FINE_EVERY_SEC = 5.0            # trajectoire fine : un point toutes les X s…
FINE_DURATION_SEC = 600.0       # …pendant X s après la décision
MAX_FINE = 400
MAX_FINE_AMM = 100
EVAL_BUDGET_IN_POSITION = 0.3   # temps max (s) passé à analyser par tour quand une position est ouverte
DEX_LIQ_INTERVAL = 15.0
SEEN_TTL = 24 * 3600
# Simulation, token migré : une vente d'urgence est exécutée au prix du pool PAPER_SALE_DELAY_SEC après la décision,
# le temps d'une vraie transaction (mesuré le 12/12/2026 : solde Helius ≈ 0,02 s, ordre Jupiter 0,03 à 0,3 s + attente
# du limiteur 1 req/s jusqu'à 1 s, arrivée dans un bloc 2 à 4 slots de 0,21 s). Pendant un rug, le pool chute encore.
URGENT_EXIT_KINDS = frozenset({"stop", "trailing", "dev", "holder", "liquidity"})
PAPER_SALE_DELAY_SEC = 1.5
# Depuis 2026.12.23-1 : toutes les ventes automatiques (objectif, paliers, « ne décolle pas »…) et aussi celles des
# coins de la courbe, pas seulement les urgences des migrés. Une vraie vente sur la courbe passe aussi par une
# transaction (ordre PumpPortal + 2 à 4 blocs) ; mesuré le 08/12 sur 258 coins (tools/glissement.py) : après une
# baisse, une vente 2 s plus tard perd 0,56 % de plus en moyenne et jusqu'à 5,7 % une fois sur dix. Sur les achats de
# l'IA, les stops réels finissaient à −44,6 % (stop à −35 %). La vente manuelle reste immédiate.
NO_DELAY_KINDS = frozenset({"manual"})


class Engine:
    def __init__(self, cfg: Config, stream, analyzer: Analyzer, executor, portfolio: Portfolio,
                 journal: Journal, dex: DexScreener, events: queue.Queue):
        self.cfg = cfg
        self.stream = stream
        self.analyzer = analyzer
        self.executor = executor
        self.portfolio = portfolio
        self.journal = journal
        self.dex = dex
        self.events = events
        self.commands: queue.Queue = queue.Queue()
        self.running = bool(cfg.general.autostart)
        self.tokens: dict[str, TokenState] = {}       # observés + détenus
        self.next_eval: dict[str, float] = {}
        self.decisions: deque = deque(maxlen=600)
        self.screened: deque = deque(maxlen=1500)     # tokens écartés d'office (pré-filtres)
        self.outcomes = None                            # suivi après coup (bot/outcomes.py), branché par main.py
        self.learner = None                             # score appris + portefeuilles gagnants (bot/learn.py)
        self.decider = None                             # décideur IA par token (bot/decider.py), branché par main.py
        self.creator_watch = None                       # passé du créateur, signal fantôme (bot/creators.py)
        self.late_watch = None                          # achat à 20 s / 90 s / 3 min (bot/late.py)
        self.trends = None                              # tendances du moment, mode fantôme (bot/trends.py)
        self.signals = None                             # réévaluation des signaux candidats (bot/signals.py)
        self.tweets = None                              # tweet rattaché au coin, mode fantôme (bot/tweets.py)
        self.kols = None                                # wallets de traders connus, mode fantôme (bot/kols.py)
        self.devs = None                                # coins déjà lancés / migrés par le créateur (bot/devs.py)
        self._exit_cfgs: dict = {}                      # réglages de sortie par façon de sortir de l'IA (cache)
        self._score_cache: dict[str, tuple] = {}        # mint -> (horodatage, score, portefeuilles gagnants)
        self.mayhem_mints: dict[str, float] = {}       # coins lancés en Mayhem mode (pour écarter aussi leur migration)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="prescreen")
        self.linked_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lies")   # doux avec le RPC partagé
        self._linked: dict = {}                       # mint -> future (portefeuilles liés)
        self.side_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="courbes")
        self._curves_fut = None
        self._dec_mc_fut = None                      # market cap en direct des coins rejetés encore suivis
        self._dec_mc_at = 0.0
        self._dec_mc: dict = {}                      # mint -> market cap $ actuelle
        self._curves_at = 0.0
        self._amm_fut = None
        self._amm_at = 0.0
        self._amm_suspect: dict = {}
        self._amm_bad: set[str] = set()
        self._post_watch: dict[str, tuple] = {}     # coins rejetés à revérifier : mint -> (quand, courbe, vsol)
        # mesures pour l'apprentissage (2026.12.06-1)
        self._shadow: dict[str, TokenState] = {}    # coins déjà décidés, gardés jusqu'à la dernière « photo standard »
        self._fine: dict[str, dict] = {}            # trajectoire fine (prix toutes les ~5 s pendant 10 min)
        self._fine_amm: dict[str, dict] = {}        # la même chose pour les coins migrés (prix lu dans leur pool)
        self._fine_fut = None
        self._fine_at = 0.0
        from .market import MarketContext
        self.market = MarketContext(None)           # main.py lui donne son fichier data/market.jsonl
        self._dead_fut = None
        self._dead: deque = deque(maxlen=2000)      # coins rejetés morts, plus suivis       # pools dont la lecture directe ne colle pas avec DexScreener
        self._prescreens: dict = {}                   # mint -> future
        self.meta_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="metadata")
        # portefeuilles neufs parmi les 20 premiers acheteurs (mesure pour le décideur, pas un filtre ; 2026.12.08-2)
        from .fresh import FreshChecker
        self.fresh = FreshChecker(analyzer.rpc, lambda: self.cfg.prefilter.fresh_wallet_max_txs)             if hasattr(getattr(analyzer, "rpc", None), "get_signatures") else None
        self._socials: dict = {}                      # mint -> future (lecture des liens X)
        self._names: dict = {}                        # mint -> future (nom d'un token migré)
        self.sol_usd = 0.0
        self._last_sol_price = 0.0
        self.counters = {"vus": 0, "écartés d'office": 0, "observés": 0, "rejetés": 0, "achetés": 0}
        self._last_manage = 0.0
        self._quote_at: dict[str, float] = {}
        self._pending_sales: dict[str, tuple[ExitDecision, float]] = {}   # mint -> (décision, heure d'exécution)
        self._last_cash_sync = 0.0
        self._last_summary = time.time()
        from collections import Counter
        self._period_reasons: Counter = Counter()
        self._dex_liq: dict[str, tuple[float, float]] = {}
        self._snapshot: dict = {}
        self._snapshot_at = 0.0
        self._step_started = 0.0
        self._step_ms = 0.0
        self._rss = (0.0, None)
        self._stop = threading.Event()
        self.log_lines: deque = deque(maxlen=300)
        self.require_pump_suffix = True                # les adresses pump.fun finissent par « pump »
        self.profile_name = "Profil 1"
        self.dark = False
        self.profiles_info: dict = {"active": 1, "profiles": []}

    # ================================================================== boucle
    def start(self):
        threading.Thread(target=self.run_forever, name="engine", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _engine_watchdog(self, thread_id: int):
        """Si une étape du moteur dure plus d'une minute, on écrit dans le journal où il est bloqué."""
        import sys
        import traceback
        warned = 0.0
        while not self._stop.wait(10):
            stuck = time.time() - self._step_started if self._step_started else 0
            if stuck > 60 and time.time() - warned > 300:
                warned = time.time()
                frame = sys._current_frames().get(thread_id)
                where = "".join(traceback.format_stack(frame)[-6:]) if frame else "?"
                log.warning("⚠️ Le moteur est bloqué depuis %.0f s. Endroit :\n%s", stuck, where)

    def run_forever(self):
        import threading
        log.info("Moteur prêt en mode %s — %s", "SIMULATION" if self.executor.name == "paper" else "RÉEL",
                 "démarré" if self.running else "en attente de « Démarrer »")
        threading.Thread(target=self._engine_watchdog, args=(threading.get_ident(),), name="garde-moteur",
                         daemon=True).start()
        while not self._stop.is_set():
            self._step_started = time.time()
            try:
                self.step()
            except Exception:
                log.exception("Erreur inattendue dans le moteur (le bot continue)")
                time.sleep(2)
            took = time.time() - self._step_started
            self._step_ms = self._step_ms * 0.9 + took * 1000 * 0.1        # moyenne glissante
            self._step_started = 0.0
            time.sleep(0.2)

    def step(self, now: float | None = None):
        now = now or time.time()
        self.portfolio.roll_day(now)
        self._process_commands()
        self._process_events(now)
        if now - self._last_manage >= 1.0:          # sorties vérifiées chaque seconde (stop moins en retard)
            self._last_manage = now
            self.manage_positions(now)
        if self._pending_sales:
            self._pending_sales_step(time.time())
        self._evaluate_watched(time.time())
        self._periodic_summary(now)
        self._refresh_sol_price(now)
        self._refresh_curves(now, every=1.0 if self.portfolio.positions else 3.0)
        self._refresh_decision_mcaps(now)
        self._refresh_amm_positions(now)
        self._check_dead_rejected(now)
        self._snapshots_step(time.time())
        self._fine_step(time.time())
        self._market_step(now)
        if hasattr(self.executor, "sol_balance") and now - self._last_cash_sync >= 60:
            self._last_cash_sync = now
            try:
                self.portfolio.state.cash_sol = self.executor.sol_balance()
            except Exception as exc:
                log.warning("Solde SOL non synchronisé : %s", exc)
        if time.time() - self._snapshot_at >= 0.5:
            self._snapshot = self._build_snapshot()
            self._snapshot_at = time.time()

    # ================================================================== commandes (interface)
    def send(self, cmd: str, **kw):
        self.commands.put((cmd, kw))

    def _process_commands(self):
        while True:
            try:
                cmd, kw = self.commands.get_nowait()
            except queue.Empty:
                return
            self._snapshot_at = 0          # l'interface reflète tout de suite le changement
            if cmd == "start":
                self.running = True
                log.info("▶️  Bot DÉMARRÉ : recherche de tokens")
            elif cmd == "stop":
                self.running = False
                self._drop_all_watched("bot arrêté")
                log.info("⏹  Bot ARRÊTÉ : plus de nouveaux achats (les positions ouvertes restent surveillées)")
            elif cmd == "sell":
                pos = self.portfolio.positions.get(kw.get("mint"))
                if pos:
                    self._pending_sales.pop(pos.mint, None)
                    self.sell(pos, ExitDecision(1.0, "vente manuelle depuis l'interface", "manual"))
            elif cmd == "config":
                was_dark = self.dark
                self.cfg.replace_with(kw["cfg"])
                self.profile_name = kw.get("profile_name", self.profile_name)
                self.dark = kw.get("dark", self.dark)
                log.info("⚙️  Réglages appliqués — profil « %s »%s", self.profile_name,
                         " — MODE DARK ACTIF" if self.dark else "")
                if self.dark and not was_dark:
                    log.warning("⚠️  Mode Dark activé : le bot prend beaucoup plus de risques")
            elif cmd == "profile_name":
                self.profile_name = kw.get("name", self.profile_name)
            elif cmd == "set_capital":
                self._set_capital(float(kw.get("sol") or 0))
            elif cmd == "reset":
                if self.portfolio.positions or self.executor.name != "paper":
                    log.warning("Remise à zéro impossible : position ouverte ou mode réel")
                    continue
                self.portfolio.state.__init__(cash_sol=self.cfg.paper.starting_balance_sol)
                self.portfolio.roll_day()
                self.portfolio.save()
                self.journal.clear()
                self.decisions.clear()
                self.screened.clear()
                for k in self.counters:
                    self.counters[k] = 0
                log.info("🔄 Simulation remise à zéro (%.2f SOL)", self.cfg.paper.starting_balance_sol)

    def capital_error(self, sol: float) -> str | None:
        """Pourquoi on ne peut pas mettre le capital de simulation à `sol` (None = possible)."""
        if self.executor.name != "paper":
            return "en mode réel, le capital est le solde du portefeuille : il ne se change pas ici"
        if not (0 < sol <= 100_000):
            return "montant invalide"
        invested = self.portfolio.equity_sol() - self.portfolio.state.cash_sol
        if sol < invested:
            return f"au moins {invested:.4f} SOL : c'est ce que vaut la position ouverte"
        return None

    def _set_capital(self, sol: float):
        """Change le capital de simulation sans toucher à l'historique : seul le solde disponible bouge.
        Le point de départ de la journée bouge d'autant, pour que le P&L du jour (et la perte max du jour)
        restent justes."""
        err = self.capital_error(sol)
        if err:
            log.warning("Capital non modifié : %s", err)
            return
        st = self.portfolio.state
        old = self.portfolio.equity_sol()
        delta = sol - old
        st.cash_sol += delta
        st.day_start_equity += delta
        self.portfolio.save()
        log.info("💰 Capital de simulation : %.4f → %.4f SOL", old, sol)

    # ================================================================== flux
    def paper_locked(self) -> bool:
        """Profil réservé à la simulation alors que le bot tourne en réel : aucun achat."""
        return self.executor.name != "paper" and (self.cfg.risk.paper_only or is_claude_profile(self.profile_name))

    def accepting_new(self) -> bool:
        """Le bot continue d'analyser même quand les achats sont suspendus (perte du jour, pause, capital) :
        les coins sont alors notés « non acheté » et servent quand même à l'analyse après coup."""
        if not self.running or self.paper_locked():
            return False
        if self.portfolio.positions and not self.cfg.position.scan_while_in_position \
                and not self.cfg.analysis.observe_during_position:
            return False
        return True

    def observe_only(self) -> bool:
        """Position ouverte sans « continuer à chercher » : on observe pour le suivi après coup, sans acheter."""
        return bool(self.portfolio.positions) and not self.cfg.position.scan_while_in_position

    def _watching(self) -> list[TokenState]:
        return [t for m, t in self.tokens.items() if m not in self.portfolio.positions]

    def _process_events(self, now: float, limit: int = 5000):
        for _ in range(limit):
            try:
                ev = self.events.get_nowait()
            except queue.Empty:
                return
            kind = classify(ev)
            mint = ev.get("mint")
            t = self.tokens.get(mint)
            if kind in ("buy", "sell"):
                if t is None:
                    t = self._shadow.get(mint)      # coin déjà décidé, encore observé pour sa « photo standard »
                if t is not None:
                    t.apply_trade(ev, now)
                continue
            if kind == "migrate" and mint in self._shadow:
                self._end_shadow(mint)
            if kind == "create":
                if (ev.get("pool") or "pump") != "pump" or (self.require_pump_suffix and not str(mint).endswith("pump")):
                    continue                                 # autres launchpads (bonk…) : ignorés
                if t is not None or not (ev.get("uri") or ev.get("name")):
                    continue                                 # doublon incomplet du même token
                self.counters["vus"] += 1
                self.market.note("create", now)
                if self._is_mayhem(ev):
                    self.mayhem_mints[mint] = now
                    if len(self.mayhem_mints) > 50000:
                        for m in list(self.mayhem_mints)[:10000]:
                            self.mayhem_mints.pop(m, None)
                if t is None and self.cfg.sources.bonding_curve and self._can_add(mint):
                    tok = TokenState.from_create(ev)
                    if tok.mayhem and self.cfg.prefilter.exclude_mayhem:
                        self._screen_out(tok, ["Mayhem mode activé"])
                        continue
                    rej = self.analyzer.precheck_new_token(tok)
                    if rej:
                        self._screen_out(tok, rej)
                        continue
                    self._add(tok)
            elif kind == "migrate":
                if self.require_pump_suffix and not str(mint).endswith("pump"):   # autres launchpads
                    continue
                self.market.note("migrate", now)
                if t is not None:
                    t.mark_migrated(ev)
                    if mint in self.portfolio.positions:
                        log.info("🎓 %s a migré vers son pool de liquidité", t.symbol)
                    elif t.source == "bonding":
                        # on continue l'analyse avec les critères des tokens migrés
                        t.source, t.first_seen = "migrated", now
                        if not self.cfg.sources.migrated:
                            self._drop(mint, "a migré (source « migrés » désactivée)")
                        elif self.observe_only():
                            self._drop(mint, "a migré pendant une position (observation seule)")
                else:
                    self.counters["vus"] += 1
                    if self.cfg.prefilter.exclude_mayhem and (mint in self.mayhem_mints or self._is_mayhem(ev)):
                        continue
                    if self.cfg.sources.migrated and not self.observe_only() and self._can_add(mint):
                        self._add(TokenState.from_migration(ev))

    @staticmethod
    def _is_mayhem(ev: dict) -> bool:
        return bool(ev.get("is_mayhem_mode") or ev.get("isMayhemMode") or ev.get("mayhem_mode"))

    def _can_add(self, mint: str) -> bool:
        if not self.accepting_new():
            return False
        seen = self.portfolio.state.seen_mints.get(mint)
        if seen and time.time() - seen < SEEN_TTL:
            return False
        return len(self._watching()) < self.cfg.sources.max_watching

    def _add(self, t: TokenState):
        mode = self.cfg.prefilter.x_link_filter
        if t.source != "bonding":
            t.prescreen = "ok"        # les pré-filtres on-chain concernent la bonding curve
            self._lookup_name(t)
            if mode == "aucun":
                t.social = "ok"
            else:                     # le filtre tweet s'applique aussi aux tokens migrés
                t.social, t.status, t.reasons = "pending", "pré-analyse", ["lecture des liens X du token…"]
                self._socials[t.mint] = self.meta_pool.submit(self._migrated_social, t.mint, mode)
        elif self.cfg.prefilter.x_link_filter == "aucun":
            t.social = "ok"
        else:
            t.social, t.status, t.reasons = "pending", "pré-analyse", ["lecture des liens X du token…"]
            self._socials[t.mint] = self.meta_pool.submit(
                check_socials, self.cfg.prefilter.x_link_filter, t.uri, self.cfg.prefilter.reject_if_metadata_unavailable)
        self.tokens[t.mint] = t
        self.next_eval[t.mint] = t.first_seen + (0.3 if self._is_snipe(t) else min(self._observe(t), 5))
        self.stream.watch([t.mint])
        self.counters["observés"] += 1

    # ------------------------------------------------------------------ prix à jour (bonding curve)
    def _refresh_curves(self, now: float, every: float = 3.0):
        """Toutes les 3 s, relit sur la blockchain les réserves des courbes suivies (tokens observés et positions).
        Le flux temps réel peut rater des trades : sans ça, la market cap affichée pouvait rester figée."""
        fut = self._curves_fut
        if fut is not None:
            if not fut.done():
                return
            self._curves_fut = None
            try:
                curves = fut.result()
            except Exception as exc:
                log.debug("Lecture des courbes impossible : %s", exc)
                curves = {}
            for t in list(self.tokens.values()) + list(self._shadow.values()):
                r = curves.get(t.bonding_curve_key) if t.bonding_curve_key else None
                if not r or t.migrated or t.source != "bonding":
                    continue
                vsol, vtok, complete = r
                if complete or not (20 <= vsol <= 500 and 1e7 <= vtok <= 1.2e9):
                    continue
                t.vsol, t.vtokens = vsol, vtok
                t.mcap_sol = vsol / vtok * PUMP_SUPPLY
                pos = self.portfolio.positions.get(t.mint)
                if pos is not None:                     # la valeur de la position suit au même rythme
                    v = self.executor.estimate_value(pos, t, use_quote=False)
                    if v is not None:
                        pos.note_value(v)
        if now - self._curves_at < every or not hasattr(self.analyzer.rpc, "get_curves"):
            return
        keys = [t.bonding_curve_key for t in self.tokens.values()
                if t.bonding_curve_key and t.source == "bonding" and not t.migrated
                and (t.prescreen == "ok" or t.mint in self.portfolio.positions or self._is_snipe(t))]
        keys += [t.bonding_curve_key for t in self._shadow.values() if t.bonding_curve_key and not t.migrated]
        self._curves_at = now
        if keys:
            self._curves_fut = self.side_pool.submit(
                credits.tagged("prix des courbes (coins observés, positions)", self.analyzer.rpc.get_curves), keys)

    DEC_LIVE_SHOWN = 30          # décisions affichées dont la market cap est relue
    DEC_LIVE_EVERY = 3.0         # toutes les X s

    def _refresh_decision_mcaps(self, now: float):
        """Colonne Décisions : la market cap des coins rejetés / écartés / achetés continue de bouger tant que le coin
        est suivi après coup (sinon on ne voyait que la valeur au moment de la décision)."""
        fut = self._dec_mc_fut
        if fut is not None:
            if not fut.done():
                return
            self._dec_mc_fut = None
            try:
                self._dec_mc.update(fut.result())
            except Exception as exc:
                log.debug("Market cap des décisions illisible : %s", exc)
        if now - self._dec_mc_at < self.DEC_LIVE_EVERY:
            return
        self._dec_mc_at = now
        horizon = (self.cfg.analysis.horizon_min if self.outcomes is not None else 10) * 60
        curves, migrated = {}, []
        for d in list(self.decisions)[:self.DEC_LIVE_SHOWN]:
            m = d["mint"]
            if m in self._dead or now - d.get("_ts", now) > horizon or m in self.tokens:
                continue
            if d.get("_curve") and not d.get("_migrated"):
                curves[d["_curve"]] = m
            else:
                migrated.append(m)
        if not curves and not migrated:
            return
        self._dec_mc = {m: v for m, v in self._dec_mc.items()
                        if any(d["mint"] == m for d in list(self.decisions)[:self.DEC_LIVE_SHOWN])}
        rpc, dex, sol_usd = self.analyzer.rpc, self.dex, self.sol_usd

        def job():
            out = {}
            if curves and hasattr(rpc, "get_curves"):
                for key, (vsol, vtok, complete) in rpc.get_curves(list(curves)).items():
                    if complete:
                        migrated.append(curves[key])          # vient de migrer : prix sur DexScreener
                    elif vtok > 0 and sol_usd > 0:
                        out[curves[key]] = round(vsol / vtok * PUMP_SUPPLY * sol_usd)
            if migrated and dex is not None:
                for m, mk in dex.get_markets(migrated[:30], exclude_dex=BONDING_DEX).items():
                    if mk.market_cap:
                        out[m] = round(mk.market_cap)
            return out
        self._dec_mc_fut = self.side_pool.submit(credits.tagged("market cap des décisions affichées", job))

    def _refresh_amm_positions(self, now: float):
        """Positions sur un token migré : market cap relue chaque seconde dans le pool PumpSwap."""
        fut = self._amm_fut
        if fut is not None:
            if not fut.done():
                return
            self._amm_fut = None
            try:
                prices = fut.result()
            except Exception as exc:
                log.debug("Prix PumpSwap illisible : %s", exc)
                prices = {}
            for mint, (pool, res) in prices.items():
                t = self.tokens.get(mint)
                if t is None or not res or not res[1] or self.sol_usd <= 0:
                    continue
                price = res[0] / res[1]
                mcap = price * PUMP_SUPPLY * self.sol_usd
                prev = t.amm_reserves[0] / t.amm_reserves[1] if t.amm_reserves and t.amm_reserves[1] else None
                coherent = (t.mcap_usd and 0.5 <= mcap / t.mcap_usd <= 2) or (prev and 0.33 <= price / prev <= 3)
                if not coherent:
                    # un rug fait chuter le prix d'un coup : la chute est acceptée si la lecture suivante la confirme.
                    # Une hausse énorme d'un coup, elle, vient d'un mauvais pool : il est écarté.
                    sus = self._amm_suspect.get(pool)
                    confirmed = bool(sus) and 0.8 <= price / sus <= 1.25
                    if confirmed and prev and price < prev:
                        coherent = True
                    else:
                        self._amm_suspect[pool] = price
                        if confirmed or prev is None:
                            self._amm_bad.add(pool)
                        continue
                self._amm_suspect.pop(pool, None)
                t.amm_reserves, t.amm_at = res, time.time()
                t.mcap_usd = mcap
        if now - self._amm_at < 1.0 or not hasattr(self.analyzer.rpc, "get_amm_reserves"):
            return
        todo = {}
        for mint in self.portfolio.positions:
            t = self.tokens.get(mint)
            if t is not None and t.migrated and t.pair_address and t.pair_address not in self._amm_bad:
                todo[mint] = t.pair_address
        self._amm_at = now
        if todo:
            rpc = self.analyzer.rpc
            self._amm_fut = self.side_pool.submit(credits.tagged(
                "prix des positions migrées", lambda: {m: (p, rpc.get_amm_reserves(p)) for m, p in todo.items()}))

    def _linked_step(self, t: TokenState) -> bool:
        """Lance / récupère la recherche de portefeuilles liés. Renvoie True si le token a été rejeté."""
        if not self.cfg.safety.check_linked_wallets or self._is_snipe(t) or t.social == "pending":
            return False
        if t.linked is None:
            from .linked import find_linked
            exclude = {k for k in (t.bonding_curve_key, t.pair_address) if k}       # courbe / pool
            t.linked = "pending"
            self._linked[t.mint] = self.linked_pool.submit(find_linked, self.analyzer.rpc, t.mint, exclude)
        fut = self._linked.get(t.mint)
        if t.linked == "pending" and fut is not None and fut.done():
            self._linked.pop(t.mint, None)
            try:
                t.linked = fut.result()
            except Exception as exc:
                from .linked import LinkedResult
                t.linked = LinkedResult(False, error=str(exc)[:120])
            res = t.linked
            t.details = {**(t.details or {}), "Portefeuilles liés": res.summary()}
            limit = self.cfg.safety.max_linked_pct
            if res.ok and res.max_group_pct > limit:
                g = res.groups[0]
                self.counters["rejetés"] += 1
                self._record_decision(t, "rejeté", [
                    f"portefeuilles liés : {len(g['wallets'])} portefeuilles financés par la même source détiennent "
                    f"{g['pct']:.1f} % (max {limit:g} %)"], t.details)
                self._drop(t.mint)
                return True
        return False

    def _check_dead_rejected(self, now: float):
        """Coins rejetés/écartés : si la courbe n'a pas bougé X s après le rejet, on arrête leur suivi après coup."""
        fut = self._dead_fut
        if fut is not None:
            if not fut.done():
                return
            self._dead_fut, batch = None, fut.batch
            try:
                curves = fut.result()
            except Exception as exc:
                log.debug("Vérification des coins morts impossible : %s", exc)
                curves = {}
            for mint, (_, key, vsol0) in batch.items():
                r = curves.get(key)
                if r and not r[2] and vsol0 > 0 and abs(r[0] / vsol0 - 1) < 0.005:
                    if self.outcomes is not None and self.outcomes.discard(mint):
                        self._dead.append(mint)
                        self._fine.pop(mint, None)
                        self._end_shadow(mint)
        if not self._post_watch or not hasattr(self.analyzer.rpc, "get_curves"):
            return
        due = {m: v for m, v in self._post_watch.items() if v[0] <= now}
        if not due:
            return
        for m in due:
            self._post_watch.pop(m, None)
        fut = self.side_pool.submit(credits.tagged("coins rejetés morts (suivi)", self.analyzer.rpc.get_curves),
                                    [v[1] for v in due.values()])
        fut.batch = due
        self._dead_fut = fut

    def _max_watch(self, t: TokenState) -> float:
        return self.cfg.bonding.max_watch_sec if t.source == "bonding" and not t.migrated else self.cfg.migrated.max_watch_sec

    def _observe(self, t: TokenState) -> float:
        return self.cfg.bonding.observe_sec if t.source == "bonding" else self.cfg.migrated.observe_sec

    def _drop(self, mint: str, reason: str | None = None):
        if mint in self.portfolio.positions:
            return
        t = self.tokens.pop(mint, None)
        self.next_eval.pop(mint, None)
        self._prescreens.pop(mint, None)
        self._socials.pop(mint, None)
        self._linked.pop(mint, None)
        self.analyzer.forget(mint)
        if t is not None and self._keep_for_snapshots(t):
            self._shadow[mint] = t                 # encore abonné à ses trades jusqu'à sa dernière photo
            return
        self.stream.unwatch([mint])

    # ------------------------------------------------------------------ mesures pour l'apprentissage
    def _keep_for_snapshots(self, t: TokenState) -> bool:
        return (t.tracked and t.source == "bonding" and not t.migrated and self.running
                and t.age_sec < max(SNAPSHOT_AGES) and len(self._shadow) < MAX_SHADOW)

    def _end_shadow(self, mint: str):
        t = self._shadow.pop(mint, None)
        if t is not None and mint not in self.tokens and mint not in self.portfolio.positions:
            self.stream.unwatch([mint])

    def _snapshots_step(self, now: float):
        """« Photo standard » : les mêmes variables, mesurées au même âge pour tous les coins de la bonding curve,
        quelle que soit l'étape où les règles les ont arrêtés (sinon l'âge et le nombre d'acheteurs disent surtout
        à quelle étape le coin a été coupé)."""
        for t in list(self.tokens.values()) + list(self._shadow.values()):
            if t.source != "bonding" or t.migrated:
                continue
            age = t.age_sec
            if self.fresh is not None and t.prescreen == "ok" and age < RAW_AGE:
                self.fresh.request(self._first_buyers(t))
            if self.tweets is not None:
                try:
                    self.tweets.tick(t.mint, age)      # 2e lecture du tweet vers 40 s (vitesse de l'engagement)
                except Exception as exc:
                    log.debug("tweet de %s : %s", t.symbol, exc)
            for a in SNAPSHOT_AGES:
                if a in t.snaps or age < a:
                    continue
                f = self._safe_features(t)
                f["age_photo"] = round(age, 1)
                t.snaps[a] = f
                if t.tracked and self.outcomes is not None:
                    self.outcomes.attach(t.mint, snapshots={a: f},
                                         brut=self._raw_trades(t, a) if a == RAW_AGE else None,
                                         chart=chart.from_token(t, a), tweet=self._tweet_block(t))
        for mint, t in list(self._shadow.items()):
            if all(a in t.snaps for a in SNAPSHOT_AGES) or t.age_sec > max(SNAPSHOT_AGES) + 30:
                self._end_shadow(mint)

    def _tweet_block(self, t: TokenState) -> dict | None:
        if self.tweets is None:
            return None
        try:
            return self.tweets.block(t.mint)
        except Exception as exc:
            log.debug("tweet de %s : %s", t.symbol, exc)
            return None

    @staticmethod
    def _raw_trades(t: TokenState, upto: float) -> dict:
        """Trades bruts compacts des `upto` premières secondes (même forme que l'historique, bot/history.py) :
        trades = [[âge s, n° de portefeuille, +1 achat / −1 vente, SOL, tokens]] tels que reçus par le flux ;
        debut = [[n° de portefeuille, tokens, 1 si bundler]] : achats des premiers blocs lus par la pré-analyse
        (invisibles pour le flux)."""
        wallets: list[str] = []
        index: dict[str, int] = {}

        def wi(w: str) -> int:
            if w not in index:
                index[w] = len(wallets)
                wallets.append(w)
            return index[w]
        trades = [[round(tr.ts - t.first_seen, 2), wi(tr.wallet), 1 if tr.side == "buy" else -1, round(tr.sol, 4),
                   int(round(tr.tokens))]
                  for tr in list(t.trades) if tr.wallet and tr.ts - t.first_seen <= upto]
        debut = [[wi(w), int(round(t.early_tokens.get(w, 0.0))), 1 if w in t.bundlers else 0] for w in t.early_order]
        return {"t0": round(t.first_seen, 2), "age_fin": float(upto), "createur": t.creator,
                "courbe": t.bonding_curve_key, "portefeuilles": wallets, "trades": trades, "debut": debut,
                "source": "direct"}

    def _first_buyers(self, t: TokenState) -> list[str]:
        """20 premiers acheteurs sans créateur ni bundlers : achats des premiers blocs (pré-analyse), puis le flux."""
        from .fresh import first_buyers
        order = list(t.early_order) + [tr.wallet for tr in t.trades if tr.side == "buy" and tr.wallet]
        return first_buyers(order, t.creator, t.bundlers, exclude=(t.bonding_curve_key,))

    def _start_fine_amm(self, t: TokenState):
        """Coin migré : sa trajectoire fine est lue dans les réserves de son pool. Le 29/12/2026, la market cap de
        référence (DexScreener, en retard) s'écartait de plus de 25 % du prix réellement payé sur 46 achats sur 196."""
        if (not t.pair_address or t.pair_address in self._amm_bad or t.mint in self._fine_amm
                or len(self._fine_amm) >= MAX_FINE_AMM or not hasattr(self.analyzer.rpc, "get_many_amm_reserves")
                or not self.outcomes.attach(t.mint, migrated=True)):
            return
        self._fine_amm[t.mint] = {"t0": time.time(), "pool": t.pair_address, "p0": None, "pts": []}
        self._fine_at = 0.0                      # première lecture tout de suite : c'est le prix de référence

    def _finish_fine_amm(self, mint: str):
        d = self._fine_amm.pop(mint, None)
        if d is not None and self.outcomes is not None and len(d["pts"]) > 1:
            self.outcomes.attach(mint, fine_path=d["pts"], migrated=True)

    def _fine_amm_point(self, mint: str, d: dict, reserves: tuple | None, at: float):
        if not reserves or reserves[1] <= 0:
            return
        sol, price = reserves[0], reserves[0] / reserves[1]
        if d["p0"] is None:
            if price <= 0:
                return
            d["p0"] = price
            if self.sol_usd > 0:
                self.outcomes.attach(mint, migrated=True, ref_mcap_usd=price * PUMP_SUPPLY * self.sol_usd)
        x = price / d["p0"]
        if x <= 50:                              # au-delà : mauvais pool ou données incohérentes
            d["pts"].append([round(max(at - d["t0"], 0.0), 1), round(x, 4), round(sol, 2)])

    def _start_fine(self, t: TokenState):
        if t.migrated or t.source != "bonding":
            self._start_fine_amm(t)
            return
        if (t.source != "bonding" or t.migrated or not t.bonding_curve_key or t.vsol <= 0 or t.vtokens <= 0
                or t.mint in self._fine or len(self._fine) >= MAX_FINE):
            return
        self._fine[t.mint] = {"t0": time.time(), "key": t.bonding_curve_key, "p0": t.vsol / t.vtokens,
                              "pts": [[0, 1.0, round(real_curve_sol(t), 2)]]}

    def _finish_fine(self, mint: str, why: str = ""):
        d = self._fine.pop(mint, None)
        if d is not None and self.outcomes is not None and len(d["pts"]) > 1:
            pts = d["pts"] + ([[d["pts"][-1][0], d["pts"][-1][1], None, why]] if why else [])
            self.outcomes.attach(mint, fine_path=pts, migrated=False)

    def _fine_step(self, now: float):
        """Trajectoire fine : prix toutes les ~5 s pendant 10 min après chaque décision suivie, lu sur la bonding curve
        ou, pour un migré, dans son pool. Les bougies 1 min ne suffisent pas pour rejouer un stop (le bot vend dans la
        seconde). Lectures RPC groupées (getMultipleAccounts)."""
        fut = self._fine_fut
        if fut is not None:
            if not fut.done():
                return
            self._fine_fut = None
            try:
                curves, pools = fut.result()
            except Exception as exc:
                log.debug("Trajectoire fine illisible : %s", exc)
                curves, pools = {}, {}
            for mint, d in list(self._fine.items()):
                r = curves.get(d["key"])
                if not r:
                    continue
                vsol, vtok, complete = r
                if complete:
                    self._finish_fine(mint, "migré")
                    continue
                if vtok > 0 and 20 <= vsol <= 500:
                    d["pts"].append([round(fut.at - d["t0"], 1), round(vsol / vtok / d["p0"], 4),
                                     round(vsol - 30.0, 2)])
            for mint, d in list(self._fine_amm.items()):
                self._fine_amm_point(mint, d, pools.get(d["pool"]), fut.at)
        for mint, d in list(self._fine.items()):
            if now - d["t0"] >= FINE_DURATION_SEC:
                self._finish_fine(mint)
        for mint, d in list(self._fine_amm.items()):
            if now - d["t0"] >= FINE_DURATION_SEC:
                self._finish_fine_amm(mint)
        if not (self._fine or self._fine_amm) or now - self._fine_at < FINE_EVERY_SEC \
                or not hasattr(self.analyzer.rpc, "get_curves"):
            return
        self._fine_at = now
        rpc, keys = self.analyzer.rpc, [d["key"] for d in self._fine.values()]
        pools = [d["pool"] for d in self._fine_amm.values()]

        def read():
            return (rpc.get_curves(keys) if keys else {}), (rpc.get_many_amm_reserves(pools) if pools else {})
        fut = self.side_pool.submit(credits.tagged("trajectoire fine (suivi après coup)", read))
        fut.at = now
        self._fine_fut = fut

    def _market_step(self, now: float):
        m = self.market
        if m is None or now - m._last_write < m.every:
            return
        rows = []
        if self.outcomes is not None:
            with self.outcomes.lock:
                rows = list(self.outcomes.recent.values())
        st = self.stream
        tr = getattr(st, "trades", st)
        trades = tr.trades_last(60) if hasattr(tr, "trades_last") else None
        m.maybe_write(now, rows, trades, {"observes": len(self._watching()), "position": bool(self.portfolio.positions),
                                          "profil": self.profile_name})

    def _drop_all_watched(self, reason: str):
        for t in self._watching():
            self._drop(t.mint, reason)

    # ================================================================== analyse
    def _evaluate_watched(self, now: float):
        if not self.running:
            return
        self._collect_socials()
        self._collect_names()
        self._collect_prescreens()
        started = time.time()
        for t in list(self._watching()):
            if self.portfolio.positions and time.time() - started > EVAL_BUDGET_IN_POSITION:
                return                              # position ouverte : les sorties passent avant l'observation
            try:
                if self._evaluate_token(t, now):
                    return
            except Exception as exc:              # un token qui fait planter l'analyse ne doit pas bloquer les autres
                log.exception("Analyse de %s impossible : %s", t.symbol, exc)
                if t.mint in self.tokens:
                    self.counters["rejetés"] += 1
                    self._record_decision(t, "rejeté", [f"erreur pendant l'analyse : {str(exc)[:80]}"], {})
                    self._drop(t.mint)

    def _evaluate_token(self, t: TokenState, now: float) -> bool:
        """Évalue un token suivi. Renvoie True s'il faut arrêter la boucle (position ouverte)."""
        if t.migrated:
            self._lookup_name(t)
        limit = self._max_watch(t)
        overdue = not self._is_snipe(t) and t.age_sec > limit + 2       # filet de sécurité : temps d'examen max
        if overdue and (t.social == "pending" or (t.prescreen != "ok" and t.source == "bonding" and not t.migrated)):
            self._screen_out(t, [f"délai dépassé : examiné {t.age_sec:.0f} s (max {limit:.0f} s)"] + (t.reasons or [])[:2])
            self._drop(t.mint)
            return False
        if not overdue and self.next_eval.get(t.mint, 0) > now:
            return False
        if self.observe_only() and not self.cfg.analysis.observe_during_position:
            self._drop_all_watched("une position est ouverte")
            return True
        if self._is_snipe(t):
            if self._snipe_step(t, now) and not self.cfg.position.scan_while_in_position:
                self._after_buy_cleanup()
                return True
            return False
        if not self._prescreen_step(t, now):
            return False
        if self._linked_step(t):
            return False
        stale = self.cfg.bonding.max_stale_sec
        if stale > 0 and t.source == "bonding" and not t.migrated and t.stale_for(now, stale):
            self.counters["rejetés"] += 1
            self._record_decision(t, "rejeté", [f"coin mort : ni nouvel acheteur ni variation de market cap "
                                                f"depuis {stale:g} s"], t.details or {})
            self._drop(t.mint)
            return False
        ev = self.analyzer.evaluate(t)
        if self._ai_active(t):
            return self._ai_step(t, now, ev, overdue)
        if ev.decision == "buy" and self.cfg.safety.check_linked_wallets and t.linked in (None, "pending"):
            if overdue:
                ev.decision, ev.reasons = "reject", ["vérification des portefeuilles liés trop lente"]
            else:                                  # on attend le résultat (quelques secondes) avant d'acheter
                ev.decision, ev.reasons = "wait", ["critères remplis · vérification des portefeuilles liés…"]
                self.next_eval[t.mint] = now + 1
        if overdue and ev.decision == "wait":
            ev.decision = "reject"
            ev.reasons = [f"délai dépassé : examiné {t.age_sec:.0f} s (max {limit:.0f} s)"] + ev.reasons[:3]
        t.status, t.reasons, t.last_eval = ev.decision, ev.reasons, now
        if t.linked is not None:
            ev.details["Portefeuilles liés"] = ("vérification…" if t.linked == "pending" else t.linked.summary())
        t.details = ev.details
        if ev.decision == "wait":
            # réévalué régulièrement, même pendant l'observation (pour repérer un token qui ne bouge plus)
            remaining = self._observe(t) - t.age_sec
            nxt = now + (min(remaining, EVAL_INTERVAL[t.source]) if remaining > 0 else EVAL_INTERVAL[t.source])
            self.next_eval[t.mint] = min(nxt, t.first_seen + self._max_watch(t) + 0.5)   # jamais après la limite
        elif ev.decision == "reject":
            self.counters["rejetés"] += 1
            self._record_decision(t, "rejeté", ev.reasons, ev.details)
            self._drop(t.mint)
        elif ev.decision == "buy":
            blockers = self._buy_blockers(t)
            if blockers:
                self._record_decision(t, "non acheté", blockers, ev.details)
                self._drop(t.mint)
                return False
            self._record_decision(t, "ACHAT", ev.reasons, ev.details)
            if self.buy(t) and not self.cfg.position.scan_while_in_position:
                self._after_buy_cleanup()
                return True
        return False

    # ------------------------------------------------------------------ décideur IA (bot/decider.py)
    def _ai_active(self, t: TokenState) -> bool:
        """L'IA décide à la place des seuils d'observation : simulation seulement, coins de la bonding curve."""
        d = self.decider
        return (d is not None and d.ready and bool(self.cfg.ai.enabled) and self.executor.name == "paper"
                and t.source == "bonding" and not t.migrated and not self._is_snipe(t))

    def _ai_step(self, t: TokenState, now: float, ev, overdue: bool) -> bool:
        """Décision de l'IA à 20 s. Les contrôles de sécurité restent fixes devant elle ; les règles du profil sont
        évaluées en fantôme (notées dans les caractéristiques, jamais appliquées). Renvoie True si la boucle doit
        s'arrêter (position ouverte)."""
        from .decider import DECISION_AGE
        hard = []
        dev_sold = t.dev_sold_pct()
        if self.cfg.bonding.reject_if_dev_sells and dev_sold > 1:
            hard.append(f"le créateur a vendu {dev_sold:.0f} % de ses tokens")
        insider_now = t.insider_pct()
        if insider_now > self.cfg.prefilter.max_insider_pct:
            hard.append(f"les insiders détiennent {insider_now:.1f} % de l'offre")
        if t.linked is not None and t.linked != "pending":
            ev.details["Portefeuilles liés"] = t.linked.summary()
        t.details = ev.details
        if hard:
            return self._ai_reject(t, hard, ev.details)
        if t.age_sec < DECISION_AGE:
            t.status, t.reasons, t.last_eval = "wait", [f"IA : décision à {DECISION_AGE} s ({t.age_sec:.0f}/{DECISION_AGE} s)"], now
            self.next_eval[t.mint] = t.first_seen + DECISION_AGE
            return False
        if self.cfg.safety.check_linked_wallets and t.linked in (None, "pending"):
            if overdue:
                return self._ai_reject(t, ["vérification des portefeuilles liés trop lente"], ev.details)
            t.status, t.reasons, t.last_eval = "wait", ["IA : vérification des portefeuilles liés…"], now
            self.next_eval[t.mint] = now + 1
            return False
        f = self._safe_features(t)
        f["regles"] = {"buy": "achat", "reject": "rejet", "wait": "attente"}.get(ev.decision, ev.decision)
        if ev.decision != "buy":
            f["regles_raisons"] = list(ev.reasons[:3])
        d = self.decider.decide(f, self.market.current())
        f["ia"] = {k: d.get(k) for k in ("buy", "mode", "sortie", "esperance", "toutes", "marge", "seuil_exploration",
                                         "sommet", "situation")}
        ev.details["IA"] = (f"sortie « {d['sortie']} », espérance {d['esperance']:+.1f} %"
                            + (f" ({d['mode']})" if d["mode"] else ""))
        k = d.get("situation")
        if k:
            from .situations import TARGETS
            tp = (TARGETS.get(k["cible"]) or {}).get("take_profit_multiple", self.cfg.exit.take_profit_multiple)
            who = f.get("kol_noms") or []
            live = f.get("kol_live_noms") or []
            ev.details["Situation"] = (k["nom"] + (f" ({', '.join(n + (' 🔴' if n in live else '') for n in who)})" if who else "")
                                       + f" · objectif x{tp:g}".replace(".", ",")
                                       + (f" · {k['bonus']:+.1f} pts".replace(".", ",") if k["bonus"] else ""))
        if "dev_lances" in f:
            n, m = f["dev_lances"], f["dev_migres"]
            dv = (k or {}).get("dev") or {}
            ev.details["Créateur"] = ("premier coin" if not n else f"{n} coin(s) déjà lancé(s), {m} migré(s) ({f['dev_migres_pct']:g} %)"
                                      ).replace(".", ",") + (f" · {dv['bonus']:+.1f} pts".replace(".", ",") if dv.get("bonus") else "")
        ev.details["Règles (fantôme)"] = f["regles"]
        s = d.get("sommet")
        if s:                                      # avis seulement : ne change ni l'achat ni la vente
            mc = f.get("mcap_usd")
            ev.details["Sommet prévu (avis)"] = (
                f"x{s['x']:g}".replace(".", ",") + (f" (≈ {s['x'] * mc:,.0f} $)".replace(",", " ") if mc else "")
                + f" · chance de x1,5 : {s['p_x1.5']:.0f} % · de x2 : {s['p_x2']:.0f} %")
        t.details = ev.details
        if not d["buy"]:
            seuil = d.get("marge") if d.get("marge") is not None else d.get("seuil_exploration")
            why = (f"IA : espérance {d['esperance']:+.1f} % (sortie « {d['sortie']} »)"
                   + (f" < seuil {seuil:+.1f} %" if seuil is not None else ""))
            return self._ai_reject(t, [why], ev.details, f)
        t.status, t.last_eval = "buy", now
        reason = f"IA ({d['mode']}) : sortie « {d['sortie']} », espérance {d['esperance']:+.1f} %"
        blockers = self._buy_blockers(t)
        if blockers:
            self._record_decision(t, "non acheté", blockers + [reason], ev.details, features=f)
            self._drop(t.mint)
            return False
        t.ai_exit, t.ai_mode = d["sortie"], d["mode"]
        try:                                       # sortie exacte de ce trade, pour comparer réel et rejeu plus tard
            from . import replay
            f["ia"]["politique"] = replay.policy_from_cfg(self.exit_cfg_for(type("P", (), {"exit_name": d["sortie"]})()))
        except Exception as exc:
            log.debug("Politique de sortie non enregistrée : %s", exc)
        self._record_decision(t, "ACHAT", [reason], ev.details, features=f)
        if self.buy(t) and not self.cfg.position.scan_while_in_position:
            self._after_buy_cleanup()
            return True
        return False

    def _ai_reject(self, t: TokenState, reasons: list[str], details: dict, features: dict | None = None) -> bool:
        t.status, t.reasons = "reject", reasons
        self.counters["rejetés"] += 1
        self._record_decision(t, "rejeté", reasons, details, features=features)
        self._drop(t.mint)
        return False

    def exit_cfg_for(self, pos) -> Config:
        """Réglages de sortie d'une position : ceux du profil, ou la façon de sortir choisie par l'IA (toujours
        filtrée par les garde-fous : le stop ne peut que se resserrer)."""
        name = getattr(pos, "exit_name", "") or ""
        if not name:
            return self.cfg
        key = (id(self.cfg), name)
        c = self._exit_cfgs.get(key)
        if c is None:
            from .decider import exit_cfg
            try:
                c = migrated_exit_cfg(self.cfg) if name == MIGRATED_EXIT else exit_cfg(self.cfg, name)
            except Exception as exc:
                log.warning("Sortie « %s » illisible (%s) : sorties du profil", name, exc)
                c = self.cfg
            self._exit_cfgs = {k: v for k, v in self._exit_cfgs.items() if k[0] == id(self.cfg)}
            self._exit_cfgs[key] = c
        return c

    def decider_report(self) -> dict:
        """État du décideur IA pour l'onglet Analyse."""
        d = self.decider
        if d is None:
            return {"etat": "indisponible"}
        why = None
        if not self.cfg.ai.enabled:
            why = "désactivé dans ce profil"
        elif self.executor.name != "paper":
            why = "mode réel : l'IA ne décide pas"
        elif self.cfg.snipe.enabled:
            why = "mode Snipe actif : il décide à sa place"
        elif not d.ready:
            why = "pas encore entraînée"
        rep = {k: v for k, v in (d.status or {}).items() if k != "poids"}
        rep["devs"] = self.devs.status() if self.devs is not None else None
        rep.update({"active": why is None, "pourquoi_inactif": why,
                    "achats_ia": self.journal.trades_by_buy_reason("IA ")})
        return rep

    @staticmethod
    def _identity(t: TokenState) -> list[str]:
        """Clés qui reconnaissent une relance du même coin sous un autre mint : même nom (symbole) et même lien X
        (cas TESLA SI le 07/12 : 4 lancements en 4 min, même nom, même lien). Le créateur seul ne suffit pas : un
        créateur peut lancer un autre coin, et le bloquer serait une nouvelle règle sans preuve."""
        keys = []
        link = (t.social_link or "").strip().lower()
        if link:
            for pre in ("https://", "http://", "www.", "mobile."):
                link = link[len(pre):] if link.startswith(pre) else link
            link = link.replace("twitter.com/", "x.com/").split("?")[0].rstrip("/")
            sym = (t.symbol or "").strip().lower()
            if sym and sym != "?":
                keys.append(f"nomx:{sym}|{link}")
        return keys

    def _already_bought(self, t: TokenState) -> str | None:
        return self.portfolio.bought_before(t.mint, self._identity(t))

    def _buy_blockers(self, t: TokenState | None = None) -> list[str]:
        if t is not None:
            again = self._already_bought(t)
            if again:
                return [again]
        blockers = self.portfolio.buy_blockers()
        if t is not None and (t.migrated or t.source != "bonding"):
            if self.cfg.migrated.observe_only:
                blockers = ["coin migré : observation seulement (réglage)"] + blockers
            else:
                brake = self._migrated_brake()
                if brake:
                    blockers = [f"migrés en pause : les {brake[0]} derniers auraient perdu "
                                f"{-brake[1]:.1f} % en moyenne"] + blockers
        if not blockers and self.observe_only():
            blockers = ["position ouverte : observation seulement"]
        return blockers

    def _migrated_exit_name(self, t: TokenState) -> str:
        """Façon de vendre d'un coin migré en simulation ("" = sorties du profil)."""
        migrated = t.migrated or t.source != "bonding"
        return MIGRATED_EXIT if migrated and self.cfg.migrated.own_exit and self.executor.name == "paper" else ""

    def _migrated_brake(self) -> tuple[int, float] | None:
        # en simulation, l'utilisateur veut que le bot continue d'essayer les migrés (02/01/2027) : pause en réel seulement
        if self.executor.name == "paper" or not self.cfg.migrated.auto_brake or self.outcomes is None:
            return None
        return self.outcomes.migrated_brake()

    def _after_buy_cleanup(self):
        """Position ouverte (sans « continuer à chercher ») : soit on arrête d'observer, soit on garde les coins de
        la bonding curve en observation seule (les migrés, lents à vérifier, sont abandonnés)."""
        if not self.cfg.analysis.observe_during_position:
            self._drop_all_watched("position ouverte")
            return
        for t in self._watching():
            if t.migrated or t.source != "bonding":
                self._drop(t.mint, "position ouverte")

    # ------------------------------------------------------------------ mode Snipe
    def _is_snipe(self, t: TokenState) -> bool:
        return bool(self.cfg.snipe.enabled) and t.source == "bonding" and not t.migrated

    def _snipe_step(self, t: TokenState, now: float) -> bool:
        """Décision en quelques secondes. Renvoie True si un achat a été fait."""
        s = self.cfg.snipe
        age = t.age_sec
        retry = lambda: self.next_eval.__setitem__(t.mint, now + 0.3)   # noqa: E731
        # 1) tweet (lu en parallèle dès la création)
        if t.social == "pending":
            self._collect_socials()
            if t.mint not in self.tokens:
                return False
            if t.social == "pending":
                if age > s.tweet_timeout_sec:
                    self._screen_out(t, [f"tweet non lu à temps pour un snipe ({s.tweet_timeout_sec:g} s)"])
                    self._drop(t.mint)
                else:
                    retry()
                return False
        # 2) bundlers du bloc de création (lecture rapide de la blockchain)
        if s.check_bundles and t.prescreen != "ok":
            if t.prescreen == "":
                if age < 1.0:                     # la création doit d'abord être visible sur le RPC
                    self.next_eval[t.mint] = t.first_seen + 1.0
                    return False
                t.prescreen, t.status, t.reasons = "pending", "pré-analyse", ["snipe : vérification des bundlers…"]
                data = EarlyData(t.mint, t.creator, t.create_sig, t.bonding_curve_key)
                self._prescreens[t.mint] = self.pool.submit(run_prescreen, self.cfg, self.analyzer.rpc, data, True)
            self._collect_prescreens()
            if t.mint not in self.tokens:
                return False
            if t.prescreen != "ok":
                if age > s.max_decision_sec:
                    self._screen_out(t, ["vérification des bundlers trop lente pour un snipe"])
                    self._drop(t.mint)
                else:
                    retry()
                return False
        # 3) décision
        if age < s.decision_sec:
            self.next_eval[t.mint] = t.first_seen + s.decision_sec
            return False
        self._refresh_curve(t)
        buyers = {tr.wallet for tr in t.trades if tr.side == "buy" and tr.wallet} | set(t.early_buyers)
        buyers.discard(t.creator)
        first_buys = len(buyers)
        mcap_usd = t.mcap_sol * self.sol_usd if self.sol_usd > 0 else None
        details = {**t.prescreen_details, "Délai": f"{age:.1f} s après la création", "Acheteurs": first_buys,
                   "Market cap": f"{mcap_usd:,.0f} $" if mcap_usd else f"{t.mcap_sol:.0f} SOL",
                   "Créateur": f"{t.dev_initial_tokens / 1e7:.1f} % au lancement"}
        if first_buys < s.min_first_buys:
            if age < s.max_decision_sec:
                retry()
                return False
            return self._snipe_reject(t, [f"{first_buys} acheteur(s) en {age:.0f} s"], details)
        if mcap_usd is not None and mcap_usd > s.max_entry_mcap_usd:
            return self._snipe_reject(t, [f"déjà trop monté : {mcap_usd:,.0f} $ > {s.max_entry_mcap_usd:,.0f} $"], details)
        if t.dev_sold_pct() > 1:
            return self._snipe_reject(t, [f"le créateur a déjà vendu {t.dev_sold_pct():.0f} %"], details)
        onchain = self.analyzer._onchain_checks(t)
        if onchain:
            return self._snipe_reject(t, onchain, details)
        blockers = self._buy_blockers(t)
        if blockers:
            self._record_decision(t, "non acheté", blockers, details)
            self._drop(t.mint)
            return False
        self._record_decision(t, "ACHAT", [f"SNIPE à {age:.1f} s"], details)
        return self.buy(t)

    def _refresh_curve(self, t: TokenState):
        """Le flux temps réel peut rater les tout premiers achats : on lit les réserves sur la blockchain."""
        if not t.bonding_curve_key:
            return
        try:
            r = self.analyzer.rpc.get_curve_reserves(t.bonding_curve_key)
        except Exception as exc:
            log.debug("réserves illisibles pour %s : %s", t.symbol, exc)
            return
        if r and 20 <= r[0] <= 500 and 1e7 <= r[1] <= 1.2e9:      # valeurs plausibles uniquement
            t.vsol, t.vtokens = r[0], r[1]
            t.mcap_sol = r[0] / r[1] * PUMP_SUPPLY

    def _snipe_reject(self, t: TokenState, reasons: list[str], details: dict) -> bool:
        self.counters["rejetés"] += 1
        self._record_decision(t, "rejeté", ["snipe : " + reasons[0]] + reasons[1:], details)
        self._drop(t.mint)
        return False

    # ------------------------------------------------------------------ pré-filtres on-chain
    def _prescreen_step(self, t: TokenState, now: float) -> bool:
        """True si le token peut passer à l'analyse complète."""
        p = self.cfg.prefilter
        if t.social == "pending":
            self._collect_socials()
            if t.social == "pending":
                if t.age_sec > p.prescreen_delay_sec + 20:
                    self._screen_out(t, ["infos du token trop longues à charger"])
                    self._drop(t.mint)
                return False
        if t.prescreen == "ok" or t.source != "bonding" or t.migrated:
            return True
        if t.prescreen == "pending":
            return False
        if t.age_sec < p.prescreen_delay_sec:
            self.next_eval[t.mint] = t.first_seen + p.prescreen_delay_sec
            return False
        buys = t.stats()["buys"]
        if buys < p.min_buys_before_prescreen:
            self._screen_out(t, [f"pas d'activité : {buys} achat(s) en {p.prescreen_delay_sec:g} s"])
            self._drop(t.mint)
            return False
        if len(self._prescreens) >= self.cfg.execution.max_parallel_prescreens:
            if t.age_sec > p.prescreen_delay_sec + 45:
                self._screen_out(t, ["file de pré-analyse saturée (trop de tokens en même temps)"])
                self._drop(t.mint)
            else:
                t.status, t.reasons = "pré-analyse", ["en file d'attente…"]
                self.next_eval[t.mint] = now + 2
            return False
        if self.devs is not None:               # lu dès maintenant : prêt pour la décision à 20 s
            self.devs.features(t.creator, t.mint, t.created_at)
        t.prescreen, t.status, t.reasons = "pending", "pré-analyse", ["recherche de bundlers et d'insiders…"]
        data = EarlyData(t.mint, t.creator, t.create_sig, t.bonding_curve_key)
        fut = self.pool.submit(run_prescreen, self.cfg, self.analyzer.rpc, data)
        self._prescreens[t.mint] = fut
        if fut.done():                      # (exécution immédiate dans les tests)
            self._collect_prescreens()
            return t.prescreen == "ok" and t.age_sec >= self._observe(t)
        return False

    def _migrated_social(self, mint: str, mode: str) -> SocialResult:
        """Un événement de migration ne contient pas les infos du token : on les lit via Helius (getAsset)."""
        try:
            info = self.analyzer.rpc.get_asset(mint)
        except Exception as exc:
            return SocialResult(not self.cfg.prefilter.reject_if_metadata_unavailable,
                                [f"infos du token illisibles ({str(exc)[:50]})"])
        res = check_socials(mode, info["uri"], self.cfg.prefilter.reject_if_metadata_unavailable)
        res.symbol, res.name = info["symbol"], info["name"]
        return res

    def _lookup_name(self, t: TokenState):
        """Nom (et pool) d'un token migré via DexScreener ; réessayé toutes les 15 s tant qu'il manque."""
        if t.mint in self._names or (t.symbol not in ("?", "") and t.migration_confirmed):
            return
        if time.time() - getattr(t, "name_lookup_at", 0) < 15:
            return
        t.name_lookup_at = time.time()
        self._names[t.mint] = self.meta_pool.submit(credits.tagged("noms des tokens migrés (getAsset)", self._fetch_name), t.mint)

    def _fetch_name(self, mint: str):
        names: dict = {}
        m = self.dex.get_markets([mint], exclude_dex=BONDING_DEX, names=names).get(mint)
        sym, name = names.get(mint, ("?", ""))
        return sym, name, (m.market_cap if m else 0.0), m is not None

    def _collect_names(self):
        for mint, fut in list(self._names.items()):
            if not fut.done():
                continue
            self._names.pop(mint, None)
            t = self.tokens.get(mint)
            if t is None:
                continue
            try:
                sym, name, mcap, confirmed = fut.result()
            except Exception:
                continue
            if t.symbol in ("?", "") and sym:
                t.symbol, t.name = sym, name
            if confirmed:
                t.mcap_usd, t.migration_confirmed = mcap, True

    def _refresh_sol_price(self, now: float):
        if now - self._last_sol_price < 120:
            return
        self._last_sol_price = now
        try:
            m = self.dex.get_markets([WSOL]).get(WSOL)
            if m and m.price_usd > 0:
                self.sol_usd = m.price_usd
                self.analyzer.sol_usd = m.price_usd
                self.market.note_sol(m.price_usd, now)
        except Exception as exc:
            log.debug("Prix du SOL indisponible : %s", exc)

    def _collect_socials(self):
        for mint, fut in list(self._socials.items()):
            if not fut.done():
                continue
            self._socials.pop(mint, None)
            t = self.tokens.get(mint)
            if t is None:
                continue
            try:
                res: SocialResult = fut.result()
            except Exception as exc:
                res = SocialResult(not self.cfg.prefilter.reject_if_metadata_unavailable, [f"infos illisibles : {exc}"])
            if res.symbol and t.symbol in ("?", ""):
                t.symbol, t.name = res.symbol, res.name
            if not res.ok:
                self._screen_out(t, res.reasons, res.details)
                self._drop(mint)
                continue
            t.social, t.social_link = "ok", res.link
            t.image = res.image or t.image
            if self.trends is not None and t.source == "bonding" and not t.migrated:
                try:
                    self.trends.note(t.mint, t.name, t.symbol, res.link, t.created_at)
                except Exception as exc:
                    log.debug("tendance de %s : %s", t.symbol, exc)
            if self.tweets is not None and res.link and t.source == "bonding" and not t.migrated:
                try:                                    # lecture du tweet en tâche de fond (mode fantôme)
                    self.tweets.note(t.mint, res.link, t.name, t.symbol, t.created_at)
                except Exception as exc:
                    log.debug("tweet de %s : %s", t.symbol, exc)
            t.status, t.reasons = "pré-analyse", ["tweet ✓ · vérification des bundlers…" if res.kind == "tweet"
                                                  else "lien X ✓ · vérification des bundlers…"]
            if res.link:
                t.prescreen_details = {"Lien X": res.link, **t.prescreen_details}

    def _collect_prescreens(self):
        for mint, fut in list(self._prescreens.items()):
            if not fut.done():
                continue
            self._prescreens.pop(mint, None)
            t = self.tokens.get(mint)
            if t is None:
                continue
            try:
                res: PrescreenResult = fut.result()
            except Exception as exc:
                res = PrescreenResult(mint, ok=not self.cfg.prefilter.reject_if_unverifiable,
                                      reasons=[f"pré-analyse en erreur : {exc}"])
            if not res.error:
                t.bundle_pct, t.insider_pct_early, t.snipe_pct = res.bundle_pct, res.insider_pct, res.snipe_pct
            if not res.ok:
                if res.error and self._is_snipe(t) and t.age_sec < self.cfg.snipe.max_decision_sec - 0.5:
                    t.prescreen = ""                       # snipe : on réessaie (création pas encore visible)
                    self.next_eval[mint] = time.time() + 0.5
                    continue
                self._screen_out(t, res.reasons, res.details)
                self._drop(mint)
                continue
            t.prescreen = "ok"
            t.prescreen_details = {**({"Lien X": t.social_link} if t.social_link else {}), **res.details}
            t.insiders, t.bundlers = res.insiders, res.bundlers
            t.early_buyers = set(res.early_balances)
            t.early_order = list(res.early_balances)          # dans l'ordre des blocs
            t.early_tokens = dict(res.early_balances)
            t.merge_early_balances(res.early_balances)
            t.status, t.reasons = "observation", ["pré-filtres OK"]
            self.next_eval[mint] = (0.0 if self._is_snipe(t)
                                    else max(time.time(), t.first_seen + self._observe(t)))

    def _screen_out(self, t: TokenState, reasons: list[str], details: dict | None = None):
        self.counters["écartés d'office"] += 1
        entry = {
            "time": time.strftime("%H:%M:%S"), "mint": t.mint, "symbol": t.symbol, "source": self._source_label(t),
            "decision": "écarté", "reasons": reasons[:4], "details": details or {}, "age": round(t.age_sec),
            "name": t.name, "image": t.image, "x_link": t.social_link, "mcap_usd": self._mcap_usd(t),
        }
        f = self._safe_features(t)
        entry["score"], entry["smart"] = f.get("shadow_score"), f.get("smart")
        if f.get("kol_noms"):
            entry["kol"], entry["kol_live"] = f["kol_noms"], f.get("kol_live_noms")
        entry["dev"] = self._dev(f)
        self.screened.appendleft(entry)
        self._log_decision(entry)
        self._track(t, "écarté", reasons, f)

    def _log_decision(self, entry: dict):
        """Garde une trace de chaque décision (data/decisions.jsonl) pour analyser les filtres."""
        import json
        import re
        self._period_reasons[re.sub(r"[0-9][0-9.,\s]*", "#", entry["reasons"][0] if entry["reasons"] else "?")[:80]
                             + f" [{entry['decision']}]"] += 1
        path = getattr(self, "decisions_path", None)
        if path is None:
            return
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"date": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _periodic_summary(self, now: float):
        if now - self._last_summary < 600:
            return
        self._last_summary = now
        st = self.stream
        trades = st.trades_last(60) if hasattr(st, "trades_last") else "?"
        top = ", ".join(f"{n}× {k}" for k, n in self._period_reasons.most_common(6)) or "aucune décision"
        from .sysinfo import rss_mb
        ram = rss_mb()
        log.info("📊 Bilan 10 min : %s | trades/min %s | en observation %d | RAM %s | moteur %.0f ms/tour | raisons : %s",
                 " · ".join(f"{k} {v}" for k, v in self.counters.items()), trades, len(self._watching()),
                 f"{ram:.0f} Mo" if ram else "?", self._step_ms, top)
        self._period_reasons.clear()

    def _with_outcomes(self, entries: list[dict]) -> list[dict]:
        """Ajoute aux décisions affichées ce que le coin est devenu ensuite (pic après la décision)
        et sa market cap actuelle tant qu'il est suivi."""
        live = []
        for e in entries:
            e = {k: v for k, v in e.items() if not k.startswith("_")}
            t = self.tokens.get(e["mint"])
            now_mc = self._mcap_usd(t) if t is not None else self._dec_mc.get(e["mint"])
            if now_mc and e["mint"] not in self._dead:
                e["mcap_now"] = now_mc
            live.append(e)
        entries = live
        if self.outcomes is None or not self.outcomes.enabled:
            return entries
        out = []
        for e in entries:
            r = self.outcomes.outcome(e["mint"])
            if r and r.get("peak_x") is not None:
                e = {**e, "suivi": {"pic": r["peak_x"], "verdict": r["verdict"], "apres_min": r.get("peak_after_min"),
                                    "creux": r.get("low_before_peak_x")}}
            elif r:
                e = {**e, "suivi": {"verdict": r.get("verdict")}}
            elif e["mint"] in self._dead:
                e = {**e, "suivi": {"verdict": "mort"}}
            else:
                e = {**e, "suivi": {"verdict": "en cours"}}
            out.append(e)
        return out

    def _features(self, t: TokenState) -> dict:
        """Valeurs mesurées au moment de la décision : servent à l'analyse « et si le réglage était… »."""
        st = t.stats() if t.source == "bonding" else t.stats(since=t.first_seen)
        buyers = {tr.wallet for tr in t.trades if tr.side == "buy" and tr.wallet} | set(t.early_buyers)
        buyers.discard(t.creator)
        f = {"dev_pct": round(t.dev_initial_tokens / 1e7, 2), "buyers": len(buyers), "buys": st["buys"],
             "volume": round(st["volume"], 2), "ratio": round(min(st["ratio"], 99), 2), "mcap_usd": self._mcap_usd(t),
             "age": round(t.age_sec, 1), "snipe": self._is_snipe(t), "migrated": bool(t.migrated)}
        if t.source == "bonding" and not t.migrated:          # mesures de l'observation (servent au décideur IA)
            try:
                f.update({"sells": st.get("sells"), "top10_pct": round(t.top10_pct(), 2),
                          "max_wallet_pct": round(t.max_wallet_pct(), 2), "change30": round(t.mcap_change_pct(30), 1),
                          "dev_sold_pct": round(t.dev_sold_pct(), 1)})
            except Exception as exc:
                log.debug("mesures d'observation illisibles pour %s : %s", t.symbol, exc)
        for k in ("bundle_pct", "insider_pct_early", "snipe_pct"):
            v = getattr(t, k)
            if v is not None:
                f[k.replace("_early", "")] = round(v, 2)
        lk = t.linked
        if lk is not None and lk != "pending" and getattr(lk, "ok", False):
            f["linked_pct"], f["fresh_pct"] = lk.max_group_pct, lk.fresh_pct
        early = []
        for tr in t.trades:                         # premiers acheteurs, dans l'ordre
            if tr.side == "buy" and tr.wallet and tr.wallet != t.creator and tr.wallet not in early:
                early.append(tr.wallet)
                if len(early) >= 20:
                    break
        for w in t.early_buyers:
            if len(early) >= 20:
                break
            if w and w != t.creator and w not in early:
                early.append(w)
        f["early_wallets"] = early
        if self.creator_watch is not None and t.source == "bonding" and not t.migrated:
            creator = getattr(self.analyzer.rpc, "curve_creators", {}).get(t.bonding_curve_key)
            if creator:                                 # créateur officiel, lu dans la courbe (relue toutes les 3 s)
                f["createur_courbe"] = creator
                self.creator_watch.note_launch(t.mint, creator, t.created_at)
                f.update(self.creator_watch.features(creator, t.mint, t.created_at, time.time()))
        if self.devs is not None and t.source == "bonding" and not t.migrated:
            f.update(self.devs.features(f.get("createur_courbe") or t.creator, t.mint, t.created_at))
        if self.tweets is not None and t.source == "bonding" and not t.migrated:
            try:                                        # mode fantôme : noté, jamais utilisé pour décider
                f.update(self.tweets.features(t.mint, t.name, t.symbol))
            except Exception as exc:
                log.debug("variables du tweet illisibles pour %s : %s", t.symbol, exc)
        if self.trends is not None and t.source == "bonding" and not t.migrated:
            try:                                        # mode fantôme : noté, jamais utilisé sans accord
                f.update(self.trends.features(t.mint))
            except Exception as exc:
                log.debug("tendance illisible pour %s : %s", t.symbol, exc)
        if self.kols is not None and t.source == "bonding" and not t.migrated:
            try:                                        # mode fantôme : noté, jamais utilisé sans accord
                f.update(self.kols.features(t.mint, [(tr.wallet, tr.side, tr.sol) for tr in list(t.trades)],
                                            t.early_order))
            except Exception as exc:
                log.debug("wallets connus illisibles pour %s : %s", t.symbol, exc)
        if self.fresh is not None and t.prescreen == "ok" and t.source == "bonding" and not t.migrated:
            from .fresh import measure
            first = self._first_buyers(t)
            f.update(measure(first, t.balances, self.fresh.statuses(first)))
        if self.learner is not None:
            f["smart"] = self.learner.smart_count(buyers)
            sc = self.learner.predict(f)
            if sc is not None:
                f["shadow_score"] = round(sc, 4)
        return f

    @staticmethod
    def _dev(f: dict) -> dict | None:
        """Passé du créateur, pour l'affichage."""
        return {k: f.get("dev_" + k) for k in ("lances", "migres", "migres_pct")} if "dev_lances" in f else None

    def _live_score(self, t: TokenState) -> tuple:
        """Score fantôme d'un token suivi (recalculé au plus toutes les 2 s)."""
        if self.learner is None:
            return (None, None, None, None, None)
        c = self._score_cache.get(t.mint)
        if c and time.time() - c[0] < 2:
            return c[1:]
        f = self._features(t)
        res = (f.get("shadow_score"), f.get("smart"), f.get("kol_noms"), f.get("kol_live_noms"), self._dev(f))
        self._score_cache[t.mint] = (time.time(), *res)
        if len(self._score_cache) > 500:
            for m in list(self._score_cache)[:250]:
                if m not in self.tokens:
                    self._score_cache.pop(m, None)
        return res

    def _track(self, t: TokenState, decision: str, reasons: list[str], features: dict | None = None):
        if self.outcomes is None:
            return
        wait = self.cfg.analysis.drop_dead_after_sec
        if (wait > 0 and decision != "ACHAT" and t.source == "bonding" and not t.migrated and t.bonding_curve_key
                and t.vsol > 0 and len(self._post_watch) < 2000):
            self._post_watch[t.mint] = (time.time() + wait, t.bonding_curve_key, t.vsol)
        try:
            from .outcomes import Pending
            from .replay import costs_from_cfg, policy_from_cfg
            cfg = self.cfg
            if decision == "ACHAT" and t.ai_exit:
                from .decider import exit_cfg
                cfg = exit_cfg(self.cfg, t.ai_exit)
            elif self._migrated_exit_name(t):
                cfg = self.exit_cfg_for(type("P", (), {"exit_name": MIGRATED_EXIT})())
            x = cfg.exit
            migrated, snipe = bool(t.migrated or t.source != "bonding"), self._is_snipe(t)
            self.outcomes.add(Pending(
                mint=t.mint, symbol=t.symbol, decision=decision, reasons=list(reasons[:4]), t0=time.time(),
                ref_mcap_usd=float(self._mcap_usd(t) or 0), profile=self.profile_name, source=self._source_label(t),
                curve_key=t.bonding_curve_key, stop_pct=x.stop_loss_pct, tp_multiple=x.take_profit_multiple,
                features=features if features is not None else self._features(t),
                policy=policy_from_cfg(cfg, snipe), costs=costs_from_cfg(cfg, migrated, snipe),
                snapshots={str(a): f for a, f in t.snaps.items()}, context=self.market.current(),
                tweet=self._tweet_block(t) or {}))
            if self.outcomes.has(t.mint):
                t.tracked = True
                self._start_fine(t)
        except Exception as exc:            # le suivi ne doit jamais gêner le trading
            log.debug("suivi impossible pour %s : %s", t.symbol, exc)

    def _record_decision(self, t: TokenState, decision: str, reasons: list[str], details: dict,
                         features: dict | None = None):
        f = features if features is not None else self._safe_features(t)
        if f.get("fantome_createur"):                   # signal fantôme : noté, jamais appliqué
            n = f.get("createur_morts")
            details = {**details, "Fantôme créateur": (f"aurait évité cet achat (créateur : {n} coins morts vite)"
                                                        if decision == "ACHAT" else f"signalé ({n} coins morts vite)")}
            f["fantome_createur_action"] = "aurait évité l'achat" if decision == "ACHAT" else "même décision"
        self._track(t, decision, reasons, f)
        self._log_decision({"time": time.strftime("%H:%M:%S"), "mint": t.mint, "symbol": t.symbol,
                            "source": self._source_label(t), "decision": decision,
                            "reasons": reasons[:4], "details": details, "age": round(t.age_sec)})
        self.decisions.appendleft({
            "time": time.strftime("%H:%M:%S"), "mint": t.mint, "symbol": t.symbol,
            "source": self._source_label(t), "mcap_usd": self._mcap_usd(t),
            "decision": decision, "reasons": reasons[:4], "details": details,
            "age": round(t.age_sec), "name": t.name, "image": t.image, "x_link": t.social_link,
            "score": f.get("shadow_score"), "smart": f.get("smart"),
            "kol": f.get("kol_noms"), "kol_live": f.get("kol_live_noms"), "dev": self._dev(f),
            "_ts": time.time(), "_curve": t.bonding_curve_key, "_migrated": bool(t.migrated or t.source != "bonding"),
        })

    def _safe_features(self, t: TokenState) -> dict:
        try:
            return self._features(t)
        except Exception as exc:
            log.debug("caractéristiques illisibles pour %s : %s", t.symbol, exc)
            return {}

    # ================================================================== achat / vente
    def buy(self, t: TokenState) -> bool:
        if self.paper_locked():
            log.warning("Achat bloqué : le profil « %s » est réservé à la simulation", self.profile_name)
            return False
        again = self._already_bought(t)                # dernier verrou, quel que soit le chemin (règles, IA, snipe)
        if again:
            log.warning("Achat de %s refusé : %s", t.symbol, again)
            self._drop(t.mint)
            return False
        size = self.cfg.position.trade_size_sol
        if t.migrated or t.source != "bonding":
            size = round(size * self.cfg.position.migrated_size_pct / 100, 6)
        size = guardrails.clamp_size(self.cfg, size, migrated=bool(t.migrated or t.source != "bonding"))
        if size <= 0:
            return False
        log.info("🟢 ACHAT %s (%s) pour %.3f SOL — mcap %s $", t.symbol,
                 "courbe" if t.source == "bonding" and not t.migrated else "migré", size,
                 f"{self._mcap_usd(t):,.0f}" if self._mcap_usd(t) else "?")
        if t.migrated and t.pair_address and hasattr(self.analyzer.rpc, "get_amm_reserves"):
            try:                                     # réserves du pool : impact prix et prix d'achat réels
                res = self.analyzer.rpc.get_amm_reserves(t.pair_address)
                if res and res[1]:
                    t.amm_reserves, t.amm_at = res, time.time()
            except Exception as exc:
                log.debug("Réserves du pool illisibles pour %s : %s", t.symbol, exc)
        fill = self.executor.buy(t, size)
        if fill is None:
            log.warning("   achat de %s non exécuté", t.symbol)
            self._drop(t.mint)
            return False
        big = self.cfg.exit.big_holder_min_supply_pct / 100 * PUMP_SUPPLY
        on_curve = not t.migrated
        pos = Position(
            mint=t.mint, symbol=t.symbol, source="bonding" if on_curve else "migrated",
            opened_at=time.time(), cost_sol=fill.cost_sol, tokens_raw=fill.tokens_raw,
            initial_tokens_raw=fill.tokens_raw, remaining_cost_sol=fill.cost_sol,
            entry_mcap_sol=t.mcap_sol, entry_mcap_usd=float(self._mcap_usd(t) or 0),
            entry_fill_mcap_usd=float(self._fill_mcap_usd(size, fill.tokens_raw) or 0),
            entry_dev_tokens=t.dev_balance(), creator=t.creator,
            entry_big_holders={w: b for w, b in t.balances.items()
                               if b >= big and w not in (t.creator, t.bonding_curve_key)},
            entry_liquidity=real_curve_sol(t) if on_curve else 0.0,
            liquidity_unit="curve" if on_curve else "",
            exit_name=t.ai_exit or self._migrated_exit_name(t), ai_mode=t.ai_mode or "",
        )
        self.portfolio.record_buy(pos)
        self.portfolio.note_bought(self._identity(t))
        self.counters["achetés"] += 1
        self.journal.write(action="ACHAT", symbol=t.symbol, mint=t.mint, source=pos.source,
                           raison=("SNIPE" if self._is_snipe(t) else f"IA {t.ai_mode} · sortie {t.ai_exit}" if t.ai_exit
                                   else "critères remplis") + f" · {self.profile_name}"
                           + (" · DARK" if self.dark else ""),
                           sol=-fill.cost_sol, tokens_raw=fill.tokens_raw,
                           mcap_achat_usd=round(pos.entry_fill_mcap_usd or pos.entry_mcap_usd) or "",
                           cash_apres_sol=self.portfolio.state.cash_sol)
        return True

    def manage_positions(self, now: float | None = None):
        now = now or time.time()
        for pos in list(self.portfolio.positions.values()):
            if pos.mint in self._pending_sales:                    # vente d'urgence en cours (simulation)
                continue
            t = self.tokens.get(pos.mint)
            if t is None:   # après un redémarrage : on se réabonne au token
                t = TokenState(mint=pos.mint, source=pos.source, symbol=pos.symbol, creator=pos.creator,
                               migrated=pos.source == "migrated")
                self.tokens[pos.mint] = t
                self.stream.watch([pos.mint])
            # sur la courbe : calcul local, chaque seconde ; token migré : cotation réseau, au rythme réglé
            on_curve_pos = not t.migrated and t.vsol > 0
            if not on_curve_pos and amm_reserves(t) is None:        # pas de pool lu : cotation au rythme réglé
                if now - self._quote_at.get(pos.mint, 0) < self.cfg.execution.quote_interval_sec:
                    continue
                self._quote_at[pos.mint] = now
            value = self.executor.estimate_value(pos, t)
            if value is not None:
                pos.note_value(value)
            decision = exit_decision(self.exit_cfg_for(pos), pos, t, self._liquidity_now(pos, t), now, self._trades_ok(now))
            if decision:
                if self._delay_sale(pos, t, decision, now):
                    continue
                self.sell(pos, decision)
        if self.portfolio.positions:
            self.portfolio.save()

    def _trades_ok(self, now: float) -> bool:
        """Le flux des trades marche-t-il depuis assez longtemps pour juger l'élan d'un coin ?"""
        tr = getattr(self.stream, "trades", self.stream)
        if not getattr(tr, "connected", True):
            return False
        since = getattr(tr, "connected_since", 0) or 0
        return now - since >= self.cfg.exit.stall_window_sec

    def _liquidity_now(self, pos: Position, t: TokenState) -> float | None:
        if not t.migrated and t.vsol > 0:
            if pos.liquidity_unit != "curve":
                pos.liquidity_unit, pos.entry_liquidity = "curve", real_curve_sol(t)
            return real_curve_sol(t)
        cached = self._dex_liq.get(pos.mint)
        if cached and time.time() - cached[0] < DEX_LIQ_INTERVAL:
            liq = cached[1]
        else:
            m = self.dex.get_markets([pos.mint], exclude_dex=BONDING_DEX).get(pos.mint)
            if m is None:
                return None
            liq = m.liquidity_usd
            self._dex_liq[pos.mint] = (time.time(), liq)
            t.pair_address = m.pair_address or t.pair_address
            t.mcap_usd, t.migration_confirmed = m.market_cap, True
            if t.symbol == "?":
                t.symbol = pos.symbol = m.symbol
        if pos.liquidity_unit != "usd":      # 1re mesure après migration : nouvelle référence
            pos.liquidity_unit, pos.entry_liquidity = "usd", liq
        return liq

    def _delay_sale(self, pos: Position, t: TokenState | None, d: ExitDecision, now: float) -> bool:
        """Simulation : vente automatique différée de PAPER_SALE_DELAY_SEC (temps d'une vraie transaction), puis
        exécutée au prix relu à ce moment-là (`_pending_sales_step`) : pool PumpSwap pour un migré, bonding curve
        sinon."""
        if self.executor.name != "paper" or d.kind in NO_DELAY_KINDS or t is None:
            return False
        if t.migrated:
            if not t.pair_address or t.pair_address in self._amm_bad \
                    or not hasattr(self.analyzer.rpc, "get_amm_reserves"):
                return False
        elif not t.bonding_curve_key or not hasattr(self.analyzer.rpc, "get_curve_reserves"):
            return False
        self._pending_sales[pos.mint] = (d, now + PAPER_SALE_DELAY_SEC)
        log.info("⏳ Vente de %s décidée (%s) : exécutée dans %.1f s, délai d'une vraie transaction",
                 pos.symbol, d.reason, PAPER_SALE_DELAY_SEC)
        return True

    def _pending_sales_step(self, now: float):
        for mint, (d, due) in list(self._pending_sales.items()):
            if now < due:
                continue
            self._pending_sales.pop(mint, None)
            pos = self.portfolio.positions.get(mint)
            if pos is not None:                                   # pas vendue entre-temps (vente manuelle)
                self.sell(pos, d)

    def _reread_pool_for_sale(self, t: TokenState | None):
        """Simulation, token migré : relit le pool au moment de la vente au lieu de vendre au prix de la lecture qui a
        déclenché la sortie (≈ 1 s plus tôt). Une vraie transaction arrive après la décision : pendant un rug, le pool a
        souvent encore chuté entre-temps (12/12/2026 : 13 ventes sur 63 optimistes de plus de 5 %, surtout des stops,
        PANIK vendu x0,50 alors que le pool réel donnait ≈ 1/7 de ce prix). Une baisse est acceptée telle quelle ; une
        hausse de plus de x3 vient d'un mauvais pool : ignorée, comme dans `_refresh_amm_positions`."""
        if t is not None and not t.migrated and t.bonding_curve_key:
            self._refresh_curve(t)                 # courbe relue au moment où la vente arriverait (1 crédit)
            return
        if t is None or not t.migrated or not t.pair_address or t.pair_address in self._amm_bad \
                or not hasattr(self.analyzer.rpc, "get_amm_reserves"):
            return
        try:
            res = self.analyzer.rpc.get_amm_reserves(t.pair_address)
        except Exception as exc:
            log.debug("Pool illisible à la vente de %s : %s", t.symbol, exc)
            return
        if not res or res[0] <= 0 or res[1] <= 0:
            return
        prev = t.amm_reserves[0] / t.amm_reserves[1] if t.amm_reserves and t.amm_reserves[1] else None
        if prev and res[0] / res[1] > prev * 3:
            return
        t.amm_reserves, t.amm_at = res, time.time()

    def sell(self, pos: Position, d: ExitDecision):
        t = self.tokens.get(pos.mint)
        full = d.sell_fraction >= 0.999
        tokens = pos.tokens_raw if full else int(pos.tokens_raw * d.sell_fraction)
        if tokens <= 0:
            return
        log.info("🔻 VENTE %s (%d %%) — %s", pos.symbol, round(d.sell_fraction * 100), d.reason)
        if self.executor.name == "paper":
            self._reread_pool_for_sale(t)
        fill = self.executor.sell(pos, t, tokens)
        if fill is None:
            log.warning("   vente échouée, nouvel essai dans quelques secondes")
            return
        recorded = pos.tokens_raw if full else fill.tokens_sold
        cost_part = pos.remaining_cost_sol * (recorded / pos.tokens_raw)
        mult_before = pos.multiple
        pnl, closed = self.portfolio.record_sell(pos.mint, recorded, fill.sol_received)
        if not closed and d.kind == "tp":
            pos.tp_done = True
            self.portfolio.save()
        if not closed and d.kind == "ladder":
            pos.ladder_done += 1
            self.portfolio.save()
        pnl_pct = pnl / cost_part * 100 if cost_part else 0.0
        log.info("   reçu %.4f SOL (P&L %+.4f SOL, %+.0f %%)%s", fill.sol_received, pnl, pnl_pct,
                 " — position fermée" if closed else "")
        # market cap au prix d'exécution (SOL échangés / tokens), pas celle de DexScreener (en retard sur le pool)
        entry_usd = pos.entry_fill_mcap_usd or pos.entry_mcap_usd or (pos.entry_mcap_sol * self.sol_usd if self.sol_usd else 0)
        now_usd = self._fill_mcap_usd(fill.sol_received + self.cfg.fee_per_tx_sol, fill.tokens_sold) \
            or (self._mcap_usd(t) if t is not None else None)
        self.journal.write(action="VENTE", symbol=pos.symbol, mint=pos.mint, source=pos.source, raison=d.reason,
                           sol=fill.sol_received, tokens_raw=recorded, multiple=round(mult_before, 3),
                           mcap_achat_usd=round(entry_usd) if entry_usd else "",
                           mcap_vente_usd=round(now_usd) if now_usd else "",
                           pnl_sol=pnl, pnl_pct=pnl_pct, cash_apres_sol=self.portfolio.state.cash_sol,
                           trade_ferme=closed, estime=fill.estimated)
        if closed:
            self.tokens.pop(pos.mint, None)
            self._dex_liq.pop(pos.mint, None)
            self.stream.unwatch([pos.mint])

    # ================================================================== interface
    def snapshot(self) -> dict:
        snap = self._snapshot or self._build_snapshot()
        lag = time.time() - self._snapshot_at if self._snapshot_at else 0
        return {**snap, "engine_lag": round(lag)}

    def search_decisions(self, query: str, include_screened: bool = True, limit: int = 200) -> list[dict]:
        """Recherche (nom, adresse, raison, détails) dans les décisions gardées en mémoire."""
        q = (query or "").strip().lower()
        pool = list(self.decisions) + (list(self.screened) if include_screened else [])
        pool.sort(key=lambda d: d.get("time", ""), reverse=True)
        if not q:
            return pool[:limit]
        out = []
        for d in pool:
            hay = " ".join([d.get("symbol", ""), d.get("mint", ""), d.get("decision", ""), d.get("source", ""),
                            " ".join(d.get("reasons", [])), " ".join(f"{k} {v}" for k, v in (d.get("details") or {}).items())])
            if q in hay.lower():
                out.append(d)
                if len(out) >= limit:
                    break
        return out

    def _status_text(self) -> str:
        if not self.running:
            return "Arrêté" + (" — position en cours surveillée" if self.portfolio.positions else "")
        blockers = self.portfolio.buy_blockers()
        if self.paper_locked():
            return "Profil réservé à la simulation : aucun achat en mode réel"
        if self.portfolio.positions and not self.cfg.position.scan_while_in_position:
            return "En position — le bot gère son trade et ne cherche rien d'autre"
        if blockers:
            return "Achats suspendus (" + blockers[0] + ") — le bot continue d'analyser"
        return "Recherche et analyse de nouveaux tokens"

    @staticmethod
    def _source_label(t: TokenState) -> str:
        if not t.migrated:
            return "courbe"
        return "migré" if t.migration_confirmed else "migration ?"

    def _fill_mcap_usd(self, swap_sol: float, tokens_raw: int) -> float | None:
        """Market cap en $ au prix d'exécution d'un achat ou d'une vente : SOL échangés (hors frais fixes et loyer) /
        tokens × offre totale × prix du SOL."""
        if swap_sol <= 0 or tokens_raw <= 0 or self.sol_usd <= 0:
            return None
        return round(swap_sol / (tokens_raw / RAW) * PUMP_SUPPLY * self.sol_usd)

    def _mcap_usd(self, t: TokenState) -> float | None:
        """Market cap en $ : DexScreener pour les tokens migrés, courbe × prix du SOL sinon."""
        if t.migrated:
            return round(t.mcap_usd) if t.mcap_usd else None
        if t.mcap_sol > 0 and self.sol_usd > 0:
            return round(t.mcap_sol * self.sol_usd)
        return None

    def _stream_health(self) -> dict:
        st = self.stream
        trades = st.trades_last(60) if hasattr(st, "trades_last") else None
        warning = ""
        connected_for = time.time() - getattr(st, "connected_since", 0) if getattr(st, "connected", False) else 0
        watching = len(self._watching()) + len(self.portfolio.positions)
        kind = getattr(st, "kind", "pumpportal")
        notif, fails = getattr(st, "notifications", 0), getattr(st, "decode_failures", 0)
        if kind == "blockchain" and fails >= 20 and fails > notif * 0.8:
            warning = ("Les transactions pump.fun arrivent mais le bot n'arrive pas à les lire : pump.fun a "
                       "probablement changé son format. Envoie le fichier data\\bot.log pour une mise à jour.")
        elif trades == 0 and watching >= 5 and connected_for > 120:
            if kind == "blockchain":
                warning = ("Aucun achat/vente reçu depuis la blockchain depuis 2 minutes alors que des tokens sont "
                           "suivis. " + ("Tu utilises le RPC public, qui refuse souvent ces abonnements : mets ta clé "
                                         "Helius gratuite dans RPC_URL (fichier mes-cles.txt) puis relance le bot."
                                         if not getattr(st, "has_key", True) else
                                         "Vérifie ton RPC_URL (Helius) dans le fichier mes-cles.txt."))
            elif not getattr(st, "has_key", True):
                warning = ("Aucun trade reçu : PumpPortal fait payer ce flux depuis mai 2026. Passe la source à "
                           "« Blockchain (gratuit) » dans Réglages → Sources de tokens, puis relance le bot.")
            else:
                warning = ("Aucun trade reçu depuis 2 minutes. Vérifie ta clé PumpPortal et que son portefeuille "
                           "contient au moins 0,02 SOL.")
        disc = getattr(st, "discovery", st)
        down = getattr(disc, "disconnected_since", 0) or 0
        if not warning and not getattr(disc, "connected", True) and down and time.time() - down > 60:
            mins = (time.time() - down) / 60
            why = getattr(disc, "last_error", "")
            warning = (f"Le flux pump.fun (PumpPortal) est déconnecté depuis {mins:.0f} min"
                       + (f" ({why})" if why else "") + ". Le bot réessaie tout seul. Si ça dure : vérifie qu'UNE SEULE "
                       "fenêtre du bot est ouverte (PumpPortal coupe jusqu'à 1 h les connexions en trop) et ta connexion internet.")
        msgs = list(getattr(st, "server_messages", []))[-3:]
        return {"trades_per_min": trades, "warning": warning, "server_messages": msgs}

    def _build_snapshot(self) -> dict:
        p = self.portfolio
        st = p.state
        x = self.cfg.exit
        positions = []
        for pos in p.positions.values():
            t = self.tokens.get(pos.mint)
            pc = self.exit_cfg_for(pos)
            x = pc.exit
            positions.append({
                "mint": pos.mint, "symbol": pos.symbol, "name": t.name if t else "", "image": t.image if t else "",
                "x_link": t.social_link if t else "", "source": self._source_label(t) if t else "?",
                "multiple": round(pos.multiple, 4), "peak_multiple": round(pos.peak_multiple, 3),
                "pnl_sol": round(pos.pnl_sol, 5), "cost": round(pos.cost_sol, 5),
                "value": round(pos.last_value_sol, 5), "proceeds": round(pos.proceeds_sol, 5),
                "held_min": round(pos.held_minutes, 1), "tp_done": pos.tp_done,
                "mcap_sol": round(t.mcap_sol, 1) if t else None, "mcap_usd": self._mcap_usd(t) if t else None,
                "entry_mcap_usd": round(pos.entry_mcap_usd or pos.entry_mcap_sol * self.sol_usd) or None,
                "momentum": stall_check(pc, pos, t, None, self._trades_ok(time.time())) if t else None,
                "stop": round(1 - x.stop_loss_pct / 100, 3), "target": x.take_profit_multiple,
                "after_tp": after_tp_plan(pc, pos),
                "ia_sortie": pos.exit_name or None, "ia_mode": pos.ai_mode or None,
            })
        watching = []
        checking_x = sum(1 for t in self._watching() if t.social == "pending")
        for t in sorted((t for t in self._watching() if t.social != "pending"),
                        key=lambda t: t.first_seen, reverse=True)[:60]:
            st_ = t.stats() if t.source == "bonding" else t.stats(since=t.first_seen)
            watching.append({
                "mint": t.mint, "symbol": t.symbol, "source": self._source_label(t),
                "age": round(t.age_sec), "observe": self._observe(t), "max_watch": self._max_watch(t), "status": t.status,
                "reasons": t.reasons[:2], "buyers": st_["unique_buyers"], "volume": round(st_["volume"], 2),
                "mcap_sol": round(t.mcap_sol, 1), "mcap_usd": self._mcap_usd(t), "x_link": t.social_link,
                "name": t.name, "image": t.image, "buys": st_["buys"], "ratio": round(min(st_["ratio"], 99), 2),
                "dev_pct": round(t.dev_initial_tokens / 1e7, 1) if t.source == "bonding" else None,
                "bundle_pct": None if t.bundle_pct is None else round(t.bundle_pct, 1),
                "insider_pct": None if t.insider_pct_early is None else round(t.insider_pct_early, 1),
                "phase": "observation" if t.status in ("observation", "observe", "wait", "attend") or
                         (t.prescreen == "ok" and not self._is_snipe(t)) else "pré-analyse",
                "snipe": self._is_snipe(t),
                "linked": (None if t.linked is None else "…" if t.linked == "pending"
                           else (t.linked.max_group_pct if t.linked.ok else "?")),
                **dict(zip(("score", "smart", "kol", "kol_live", "dev"), self._live_score(t))),
            })
        equity = p.equity_sol()
        blk = [b for b in self.portfolio.buy_blockers() if "position" not in b]
        if time.time() - self._rss[0] > 10:
            from .sysinfo import rss_mb
            self._rss = (time.time(), rss_mb())
        return {
            "version": getattr(self, "version", "?"),
            "creator_shadow": self.creator_watch.status() if self.creator_watch is not None else None,
            "late_buy": self.late_watch.status() if self.late_watch is not None else None,
            "tweets": self.tweets.status() if self.tweets is not None else None,
            "trends": self.trends.report() if self.trends is not None else None,
            "signals": self.signals.status() if self.signals is not None else None,
            "buy_block": blk[0] if blk and self.running else "",
            "perf": {"ram_mb": round(self._rss[1]) if self._rss[1] else None, "step_ms": round(self._step_ms, 1),
                     "tokens": len(self.tokens)},
            "max_daily_loss_pct": self.cfg.risk.max_daily_loss_pct,
            "sol_usd": round(self.sol_usd, 2),
            "profile": {"name": self.profile_name, "dark": self.dark, "snipe": bool(self.cfg.snipe.enabled),
                        **self.profiles_info},
            "terminal_url": self.cfg.general.terminal_url,
            "stream": self._stream_health(),
            "mode": self.executor.name, "running": self.running, "status": self._status_text(),
            "connected": bool(getattr(self.stream, "connected", False)),
            "capital": {
                "equity": round(equity, 5), "cash": round(st.cash_sol, 5),
                "day_pct": round(p.day_pnl_pct(), 2), "day_sol": round(equity - st.day_start_equity, 5),
                "realized": round(st.total_realized_pnl_sol, 5), "closed": st.total_closed,
                "wins": st.total_wins,
                "winrate": round(st.total_wins / st.total_closed * 100, 1) if st.total_closed else None,
            },
            "positions": positions, "watching": watching, "decisions": self._with_outcomes(list(self.decisions)[:60]),
            "screened": list(self.screened)[:60], "checking_x": checking_x,
            "trades": list(self.journal.recent)[-60:][::-1], "counters": dict(self.counters),
            "log": list(self.log_lines)[-120:],
        }


class UiLogHandler(logging.Handler):
    """Copie les messages du bot dans l'interface."""
    def __init__(self, engine: Engine):
        super().__init__(logging.INFO)
        self.engine = engine
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.engine.log_lines.append(self.format(record))
        except Exception:
            pass
