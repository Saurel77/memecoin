"""Flux temps réel PumpPortal : créations de tokens, migrations, trades des tokens suivis.

Une seule connexion websocket est utilisée (recommandé par PumpPortal) ;
elle se reconnecte automatiquement et rétablit les abonnements.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque

log = logging.getLogger(__name__)


class PumpPortalStream:
    def __init__(self, url: str, events: queue.Queue, api_key: str | None = None):
        # Depuis mai 2026, les trades (subscribeTokenTrade) demandent une clé API PumpPortal
        self.has_key = bool(api_key)
        self.url = f"{url}{'&' if '?' in url else '?'}api-key={api_key}" if api_key else url
        self.events = events
        self.trade_times: deque = deque(maxlen=20000)
        self.connected_since = 0.0
        self.server_messages: deque = deque(maxlen=20)
        self._tokens: set[str] = set()
        self._lock = threading.Lock()
        self._ws = None
        self._stop = threading.Event()
        self.connected = False
        self.last_message_at = 0.0
        self.want_new_tokens = True
        self.want_migrations = True
        self.last_error = ""
        self.disconnected_since = 0.0
        from .wsutil import Outbox
        self.outbox = Outbox("pumpportal", self)

    def force_reconnect(self, why: str):
        from .wsutil import force_close
        force_close(self, why, "Flux pump.fun")

    def _max_silence(self):
        # des tokens sont créés toutes les quelques secondes : 2 min sans rien = connexion figée
        # le ping toutes les 20 s détecte déjà une connexion morte ; on ne relance pour silence qu'après 10 min,
        # car PumpPortal coupe temporairement (jusqu'à 1 h) les clients qui ouvrent trop de connexions
        return 600 if self.want_new_tokens else None

    # ---------- abonnements ----------
    def _send(self, payload: dict):
        """Jamais bloquant : le message part d'un fil dédié (voir wsutil.Outbox)."""
        self.outbox.put(payload)

    def watch(self, mints: list[str]):
        with self._lock:
            new = [m for m in mints if m not in self._tokens]
            self._tokens.update(new)
        if new:
            self._send({"method": "subscribeTokenTrade", "keys": new})

    def unwatch(self, mints: list[str]):
        with self._lock:
            gone = [m for m in mints if m in self._tokens]
            self._tokens.difference_update(gone)
        if gone:
            self._send({"method": "unsubscribeTokenTrade", "keys": gone})

    def trades_last(self, seconds: float = 60) -> int:
        limit = time.time() - seconds
        # copie d'abord : le fil de réception ajoute des trades pendant qu'on compte
        # (« deque mutated during iteration », vu le 23/12/2026)
        times = list(self.trade_times)
        n = 0
        for t in reversed(times):
            if t < limit:
                break
            n += 1
        return n

    def watched(self) -> set[str]:
        with self._lock:
            return set(self._tokens)

    def _subscribe_all(self):
        if self.want_new_tokens:
            self._send({"method": "subscribeNewToken"})
        if self.want_migrations:
            self._send({"method": "subscribeMigration"})
        tokens = list(self.watched())
        for i in range(0, len(tokens), 50):
            self._send({"method": "subscribeTokenTrade", "keys": tokens[i:i + 50]})

    # ---------- boucle ----------
    def start(self):
        from .wsutil import start_watchdog
        threading.Thread(target=self._run, name="pumpportal", daemon=True).start()
        start_watchdog(self, "pumpportal", self._max_silence)

    def stop(self):
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run(self):
        import websocket  # paquet websocket-client
        delay = 2
        while not self._stop.is_set():
            def on_open(ws):
                nonlocal delay
                from .wsutil import set_send_timeout
                set_send_timeout(ws)
                self.connected = True
                self.connected_since = time.time()
                self.disconnected_since, self.last_error = 0.0, ""
                delay = 2
                log.info("📡 Connecté au flux pump.fun (PumpPortal)")
                self._subscribe_all()

            def on_message(ws, msg):
                self.last_message_at = time.time()
                try:
                    ev = json.loads(msg)
                except ValueError:
                    return
                if isinstance(ev, dict) and ev.get("mint"):
                    if ev.get("txType") in ("buy", "sell"):
                        self.trade_times.append(time.time())
                    self.events.put(ev)
                elif isinstance(ev, dict):
                    # message du serveur (confirmation d'abonnement, erreur, clé manquante…)
                    text = str(ev.get("message") or ev.get("error") or ev.get("errors") or ev)[:200]
                    if not self.server_messages or self.server_messages[-1] != text:
                        self.server_messages.append(text)
                        log.info("PumpPortal : %s", text)

            def on_close(ws, code=None, reason=None, *args):
                self.connected = False
                if code and code != 1000:
                    self._note_error(f"fermée par le serveur (code {code}{', ' + str(reason) if reason else ''})")

            def on_error(ws, err):
                self._note_error(str(err))

            self._ws = websocket.WebSocketApp(self.url, on_open=on_open, on_message=on_message,
                                              on_close=on_close, on_error=on_error,
                                              header=["User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) memebot"])
            self._ws.run_forever(ping_interval=20, ping_timeout=10)
            if self.connected or not self.disconnected_since:
                self.disconnected_since = time.time()
            self.connected = False
            if self._stop.is_set():
                break
            if any(k in self.last_error for k in ("429", "403", "Forbidden", "Too Many")):
                delay = max(delay, 120)           # refus du serveur : on insiste moins (sinon la coupure dure plus)
            log.warning("Flux pump.fun déconnecté%s, reconnexion dans %ds…",
                        f" ({self.last_error})" if self.last_error else "", delay)
            time.sleep(delay)
            delay = min(delay * 2, 120)

    def _note_error(self, text: str):
        text = " ".join(str(text).split())[:160]
        if text and text != self.last_error:
            self.last_error = text
            log.info("PumpPortal : connexion en erreur — %s", text)


def classify(ev: dict) -> str:
    """create | buy | sell | migrate | other"""
    tx = str(ev.get("txType") or "").lower()
    if tx in ("create", "buy", "sell", "migrate", "migration"):
        return "migrate" if tx.startswith("migr") else tx
    if not tx and ev.get("pool") and "solAmount" not in ev and "tokenAmount" not in ev:
        return "migrate"   # format d'événement de migration sans txType
    return "other"
