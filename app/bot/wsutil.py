"""Outils communs aux connexions websocket (PumpPortal, blockchain).

Deux protections contre un bot « figé » :
- les messages sortants (abonnements) partent d'un fil dédié : le moteur ne reste jamais bloqué
  à attendre le réseau, même si la connexion est à moitié morte ;
- un chien de garde coupe et relance une connexion qui ne reçoit plus rien depuis trop longtemps,
  ou dont un envoi reste bloqué.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time

log = logging.getLogger(__name__)

SEND_TIMEOUT_SEC = 15


class Outbox:
    def __init__(self, name: str, owner):
        self.owner = owner                     # objet avec ._ws, .connected, .force_reconnect()
        self.q: queue.Queue = queue.Queue(maxsize=10000)
        self.sending_since = 0.0
        threading.Thread(target=self._run, name=f"{name}-envoi", daemon=True).start()

    def put(self, payload: dict) -> bool:
        if not self.owner.connected:
            return False                       # les abonnements sont refaits à la reconnexion
        try:
            self.q.put_nowait(json.dumps(payload))
            return True
        except queue.Full:
            return False

    def clear(self):
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass

    def _run(self):
        while True:
            raw = self.q.get()
            ws = self.owner._ws
            if ws is None or not self.owner.connected:
                continue
            self.sending_since = time.time()
            try:
                ws.send(raw)
            except Exception as exc:
                log.debug("Envoi websocket échoué (%s) : reconnexion", exc)
                self.owner.force_reconnect("envoi impossible")
            finally:
                self.sending_since = 0.0

    def stuck_for(self) -> float:
        return time.time() - self.sending_since if self.sending_since else 0.0


def set_send_timeout(ws_app):
    """Un envoi bloqué lève une erreur au bout de SEND_TIMEOUT_SEC au lieu d'attendre indéfiniment."""
    try:
        if ws_app is not None and ws_app.sock is not None:
            ws_app.sock.settimeout(SEND_TIMEOUT_SEC)
    except Exception:
        pass


def start_watchdog(owner, name: str, max_silence) -> None:
    """max_silence() -> secondes sans message tolérées (None = pas de limite pour l'instant)."""
    def loop():
        while not owner._stop.is_set():
            time.sleep(5)
            if not owner.connected:
                continue
            if owner.outbox.stuck_for() > SEND_TIMEOUT_SEC + 10:
                owner.force_reconnect("envoi bloqué")
                continue
            limit = max_silence()
            last = max(owner.last_message_at, owner.connected_since)
            if limit and last and time.time() - last > limit:
                owner.force_reconnect(f"aucun message depuis {time.time() - last:.0f} s")
    threading.Thread(target=loop, name=f"{name}-garde", daemon=True).start()


def force_close(owner, why: str, label: str):
    if not owner.connected:
        return
    log.warning("%s : connexion figée (%s), reconnexion…", label, why)
    owner.connected = False
    owner.outbox.clear()
    ws = owner._ws
    try:
        if ws is not None:
            if ws.sock is not None:
                try:
                    ws.sock.shutdown()
                except Exception:
                    pass
            ws.close()
    except Exception:
        pass
