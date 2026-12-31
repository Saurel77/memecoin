#!/usr/bin/env python3
"""Bot meme coins Solana (pump.fun) — point d'entrée.

    python main.py            lance le bot et ouvre l'interface dans le navigateur
    python main.py --verbose  journal plus détaillé dans data/bot.log et la console
"""
from __future__ import annotations

import argparse
import logging
import os
import queue
import sys
import time
import webbrowser
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
if (ROOT / "lib").is_dir():               # dépendances livrées avec l'appli Windows
    sys.path.insert(0, str(ROOT / "lib"))
APPLI = bool(os.environ.get("MEMEBOT_APPLI"))   # lancé par demarrage.py (fenêtre d'appli, sans console)

from bot.analyzer import Analyzer  # noqa: E402
from bot.chainstream import ChainTradeStream, CombinedStream, ws_url_from_rpc  # noqa: E402
from bot.config import ConfigError, load_config  # noqa: E402
from bot.dexscreener import DexScreener  # noqa: E402
from bot.engine import Engine, UiLogHandler  # noqa: E402
from bot.executors import LiveExecutor, PaperExecutor  # noqa: E402
from bot.journal import Journal  # noqa: E402
from bot.jupiter import Jupiter  # noqa: E402
from bot.portfolio import Portfolio  # noqa: E402
from bot.profiles import ProfileStore  # noqa: E402
from bot.pumpportal import PumpPortalStream  # noqa: E402
from bot.rugcheck import RugCheck  # noqa: E402
from bot.solana_rpc import SolanaRpc  # noqa: E402
from bot.web import start_web  # noqa: E402

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if (ROOT / "VERSION").exists() else "?"


KEYS_FILE = "mes-cles.txt"
KEYS_TEMPLATE = """# ============================================================
#  TES CLÉS — ne partage JAMAIS ce fichier (ni sur GitHub, ni à personne)
#  Colle chaque valeur juste après le signe =, sans espace ni guillemets.
#  Après une modification : ferme le bot et relance « Lancer le bot.bat ».
# ============================================================

# RPC Helius GRATUIT (indispensable). Sur helius.dev → RPC → copie la première ligne « RPC URL »
# (elle commence par https://mainnet.helius-rpc.com/?api-key=)
RPC_URL=

# Clé API Jupiter gratuite (conseillée, pour les tokens migrés) : https://portal.jup.ag
JUPITER_API_KEY=

# ---------- UNIQUEMENT POUR LE MODE RÉEL (plus tard) ----------
# Clé privée (base58) d'un portefeuille DÉDIÉ au bot, avec seulement ce que tu acceptes de perdre.
WALLET_PRIVATE_KEY=
# Sécurité : le mode réel ne démarre que si cette ligne vaut exactement JE_COMPRENDS_LES_RISQUES
LIVE_TRADING_CONFIRM=

# ---------- OPTIONNEL (payant, inutile par défaut) ----------
PUMPPORTAL_API_KEY=
"""


def pause():
    if not APPLI:
        input("Appuie sur Entrée pour fermer…")


def load_dotenv(path: Path):
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            v = v.strip().strip('"').strip("'")
            if v and not os.environ.get(k.strip()):
                os.environ[k.strip()] = v


def setup_logging(verbose: bool, logfile: Path):
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    fileh = logging.FileHandler(logfile, encoding="utf-8")
    fileh.setLevel(logging.DEBUG if verbose else logging.INFO)
    fileh.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(fileh)
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("websocket").setLevel(logging.CRITICAL)   # on affiche nos propres messages
    try:  # console Windows : accents et émojis
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="Bot meme coins Solana")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    keys_file = ROOT / KEYS_FILE
    if not keys_file.exists():
        keys_file.write_text(KEYS_TEMPLATE, encoding="utf-8")
    load_dotenv(keys_file)
    load_dotenv(ROOT / ".env")          # ancien nom, encore lu si présent
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)
    setup_logging(args.verbose, data_dir / "bot.log")
    log = logging.getLogger("main")

    try:
        store = ProfileStore(ROOT)
        raw = store.load()
    except ConfigError as exc:
        log.error("Erreur dans les réglages :\n%s", exc)
        pause()
        sys.exit(1)
    cfg = raw.effective()           # réglages du profil actif, mode Dark compris
    log.info("Memebot version %s — profil « %s »%s", VERSION, store.name(store.active),
             " — MODE DARK ACTIF" if raw.dark_enabled else "")
    for w in store.warnings + raw.warnings:
        log.info("Réglages : %s", w)

    rpc_url = os.environ.get("RPC_URL") or PUBLIC_RPC
    if rpc_url == PUBLIC_RPC:
        log.warning("RPC public utilisé : lent, limité, et il refuse souvent les abonnements aux trades. "
                    "Mets ton RPC_URL Helius (gratuit) dans le fichier mes-cles.txt.")
    jup_key = os.environ.get("JUPITER_API_KEY") or None
    if not jup_key:
        log.warning("Pas de JUPITER_API_KEY : cotations des tokens migrés limitées (clé gratuite sur portal.jup.ag)")

    rpc = SolanaRpc(rpc_url, cfg.execution.rpc_max_rps)
    jupiter = Jupiter(cfg.execution.jupiter_base_url, jup_key)
    mode = cfg.general.mode
    if mode == "live":
        try:
            executor = LiveExecutor(cfg, jupiter, rpc)
        except RuntimeError as exc:
            log.error("%s", exc)
            pause()
            sys.exit(1)
        starting = executor.sol_balance()
    else:
        executor = PaperExecutor(cfg, jupiter)
        starting = cfg.paper.starting_balance_sol

    events: queue.Queue = queue.Queue(maxsize=200_000)
    # Nouveaux tokens + migrations : PumpPortal (gratuit). Achats/ventes : source choisie.
    pp_key = os.environ.get("PUMPPORTAL_API_KEY") or None
    if cfg.sources.trade_feed == "pumpportal":
        discovery = PumpPortalStream(cfg.execution.pumpportal_ws, events, pp_key)
        trades = discovery
        if not pp_key:
            log.warning("Source PumpPortal choisie sans PUMPPORTAL_API_KEY : aucun trade ne sera reçu "
                        "(payant depuis mai 2026). Choisis « Blockchain (gratuit) » dans les réglages.")
    else:
        discovery = PumpPortalStream(cfg.execution.pumpportal_ws, events, None)
        trades = ChainTradeStream(ws_url_from_rpc(rpc_url), events, is_public=rpc_url == PUBLIC_RPC)
    stream = CombinedStream(discovery, trades)
    dex = DexScreener()
    portfolio = Portfolio(cfg, data_dir / f"state_{mode}.json", starting)
    journal = Journal(data_dir / f"trades_{mode}.csv", mode, ZoneInfo(cfg.risk.timezone))
    analyzer = Analyzer(cfg, rpc, RugCheck(), dex, jupiter)
    engine = Engine(cfg, stream, analyzer, executor, portfolio, journal, dex, events)
    engine.version = VERSION
    engine.profile_name, engine.dark = store.name(store.active), raw.dark_enabled
    engine.profiles_info = store.summary()
    engine.decisions_path = data_dir / "decisions.jsonl"
    from bot import credits
    credits.METER.attach(data_dir)                 # crédits Helius comptés (data/credits.jsonl)
    from bot.outcomes import OutcomeTracker
    engine.outcomes = OutcomeTracker(data_dir, cfg.analysis.horizon_min, cfg.analysis.enabled)
    engine.outcomes.start()
    from bot.market import MarketContext
    engine.market = MarketContext(data_dir / "market.jsonl")
    from bot.learn import Learner
    engine.learner = Learner(data_dir)
    engine.learner.start()
    from bot.decider import Decider
    engine.decider = Decider(data_dir, cfg_getter=lambda: engine.cfg)
    engine.decider.start()
    from bot.creators import CreatorWatch
    engine.creator_watch = CreatorWatch(data_dir, engine.analyzer.rpc, cfg_getter=lambda: engine.cfg)
    engine.creator_watch.start()
    from bot.devs import DevWatch           # coins déjà lancés / migrés par le créateur (2026.12.31-4)
    engine.devs = DevWatch(data_dir, enabled=lambda: bool(getattr(engine.cfg.analysis, "devs", True)))
    engine.devs.on_done = lambda: setattr(engine.decider, "retrain_asked", True)
    engine.devs.start()
    from bot.late import LateWatch          # point 5 : achat à 20 s / 90 s / 3 min, comparé seul (2026.12.08-3)
    engine.late_watch = LateWatch(data_dir, cfg_getter=lambda: engine.cfg)
    engine.late_watch.start()
    from bot.tweets import TweetWatch       # tweet rattaché au coin, collecte en mode fantôme (2026.12.23-2)
    engine.tweets = TweetWatch(data_dir, enabled=lambda: bool(getattr(engine.cfg.analysis, "tweets", True)))
    engine.tweets.start()
    from bot.trends import TrendWatch       # tendances du moment + réévaluation des signaux (2026.12.28-1)
    from bot.signals import SignalWatch
    engine.trends = TrendWatch(data_dir)
    engine.trends.start()
    engine.signals = SignalWatch(data_dir, cfg_getter=lambda: engine.cfg)
    engine.signals.start()
    from bot.kols import KolWatch, WalletStream     # wallets de traders connus, mode fantôme (2026.12.31-1)
    from bot.replay import costs_from_cfg
    kol_stream = WalletStream(ws_url_from_rpc(rpc_url), queue.Queue(maxsize=20_000)) if rpc_url != PUBLIC_RPC else None
    engine.kols = KolWatch(data_dir, rpc, kol_stream, costs=lambda: costs_from_cfg(engine.cfg),
                           enabled=lambda: bool(getattr(engine.cfg.analysis, "wallets", True)))
    from bot.lives import LiveWatch                 # qui est en live sur Twitch (2026.12.31-3)
    engine.kols.lives = LiveWatch(data_dir, engine.kols.channels, enabled=engine.kols.enabled)
    engine.kols.lives.start()
    engine.kols.start()
    from bot.rattrapage import CatchUp              # trades de decu faits pendant que le bot était éteint (2026.12.31-2)
    engine.kols.catchup = CatchUp(engine.kols, rpc)
    engine.kols.catchup.start()
    logging.getLogger().addHandler(UiLogHandler(engine))

    if mode == "live":
        portfolio.state.cash_sol = starting
    portfolio.roll_day()

    port = cfg.general.web_port
    for essai in range(20 if APPLI else 1):     # l'écran de démarrage de l'appli libère le port juste avant
        try:
            start_web(engine, store, port)
            break
        except OSError:
            time.sleep(0.5 if APPLI else 0)
    else:
        log.error("Le port %d est déjà utilisé : le bot tourne peut-être déjà dans une autre fenêtre.", port)
        pause()
        sys.exit(1)
    stream.start()
    engine.start()
    if cfg.general.open_browser and not APPLI:
        webbrowser.open(f"http://localhost:{port}")

    log.info("Ferme cette fenêtre (ou Ctrl+C) pour arrêter complètement le bot.")
    try:
        while not getattr(engine, "quit_requested", False):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    log.info("Arrêt… les positions ouvertes sont sauvegardées et reprises au prochain lancement.")
    engine.stop()
    stream.stop()
    portfolio.save()
    credits.METER.save()


if __name__ == "__main__":
    main()
