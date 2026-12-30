"""Flux de trades GRATUIT lu directement sur la blockchain Solana (websocket RPC, ex. Helius).

Pour chaque token suivi, le bot s'abonne aux journaux (« logs ») des transactions qui le
mentionnent (logsSubscribe). Chaque achat/vente sur la bonding curve pump.fun écrit un
événement « TradeEvent » dans ces journaux ; on le décode et on le convertit au même
format que PumpPortal, pour que le reste du bot ne voie aucune différence.
"""
from __future__ import annotations

import base64
import hashlib
import itertools
import json
import logging
import queue
import struct
import threading
import time
from collections import deque

log = logging.getLogger(__name__)

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"     # PumpSwap (tokens migrés)
TRADE_EVENT_DISC = hashlib.sha256(b"event:TradeEvent").digest()[:8]
# Préfixe stable de TradeEvent : mint, sol_amount, token_amount, is_buy, user, timestamp,
# virtual_sol_reserves, virtual_token_reserves (des champs ont été ajoutés après, on les ignore)
_LAYOUT = struct.Struct("<32sQQB32sqQQ")
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    pad = len(raw) - len(raw.lstrip(b"\0"))
    return "1" * pad + out


def b58decode(text: str) -> bytes:
    n = 0
    for ch in text:
        n = n * 58 + _B58.index(ch)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\0" * pad + body


def decode_trade_events(logs: list[str]) -> list[dict]:
    """Extrait les TradeEvent pump.fun d'une liste de lignes de log."""
    out = []
    for line in logs or []:
        if not line.startswith("Program data: "):
            continue
        try:
            data = base64.b64decode(line[len("Program data: "):])
        except Exception:
            continue
        if data[:8] != TRADE_EVENT_DISC or len(data) < 8 + _LAYOUT.size:
            continue
        mint, sol, tok, is_buy, user, ts, vsol, vtok = _LAYOUT.unpack_from(data, 8)
        out.append({
            "mint": b58encode(mint), "sol": sol, "tokens": tok, "is_buy": bool(is_buy),
            "user": b58encode(user), "ts": ts, "vsol": vsol, "vtok": vtok,
        })
    return out


def decode_amm_swaps(logs: list[str]) -> list[str]:
    """Achats/ventes PumpSwap d'une transaction (« buy » / « sell »), lus dans les journaux.
    Les montants ne sont pas dans les journaux : on compte seulement l'activité."""
    out = []
    logs = logs or []
    prefix = f"Program {PUMP_AMM_PROGRAM} invoke"
    for i, line in enumerate(logs[:-1]):
        if not line.startswith(prefix):
            continue
        nxt = logs[i + 1]
        if not nxt.startswith("Program log: Instruction: "):
            continue
        name = nxt[len("Program log: Instruction: "):].strip().lower()
        if name.startswith("buy"):
            out.append("buy")
        elif name.startswith("sell"):
            out.append("sell")
    return out


def to_portal_event(t: dict, signature: str) -> dict | None:
    """Convertit un TradeEvent brut au format PumpPortal (unités affichées)."""
    vsol, vtok = t["vsol"] / 1e9, t["vtok"] / 1e6
    # contrôle de cohérence (protège contre un changement de format)
    if not (20 <= vsol <= 1000 and 1e6 <= vtok <= 1.2e9):
        if 20 <= t["vtok"] / 1e9 <= 1000 and 1e6 <= t["vsol"] / 1e6 <= 1.2e9:     # champs inversés ?
            vsol, vtok = t["vtok"] / 1e9, t["vsol"] / 1e6
        else:
            return None
    return {
        "txType": "buy" if t["is_buy"] else "sell", "mint": t["mint"], "traderPublicKey": t["user"],
        "tokenAmount": t["tokens"] / 1e6, "solAmount": t["sol"] / 1e9,
        "vSolInBondingCurve": vsol, "vTokensInBondingCurve": vtok,
        "marketCapSol": vsol / vtok * 1e9, "signature": signature, "pool": "pump", "source": "chain",
    }


def ws_url_from_rpc(rpc_url: str) -> str:
    if rpc_url.startswith("https://"):
        return "wss://" + rpc_url[len("https://"):]
    if rpc_url.startswith("http://"):
        return "ws://" + rpc_url[len("http://"):]
    return rpc_url


class ChainTradeStream:
    """Même interface que PumpPortalStream pour la partie « trades »."""
    ws_label = "flux des trades (WebSocket)"        # usage affiché dans les crédits Helius

    def __init__(self, ws_url: str, events: queue.Queue, is_public: bool = False):
        self.url = ws_url
        self.events = events
        self.is_public = is_public
        self.has_key = not is_public
        self.connected = False
        self.connected_since = 0.0
        self.trade_times: deque = deque(maxlen=20000)
        self.notifications = 0
        self.decode_failures = 0
        self.server_messages: deque = deque(maxlen=20)
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._wanted: set[str] = set()
        self._sub_of: dict[str, int] = {}        # mint -> id d'abonnement serveur
        self._mint_of_sub: dict[int, str] = {}
        self._pending: dict[int, str] = {}       # id de requête -> mint
        self._seen_sigs: deque = deque(maxlen=5000)
        self._seen_set: set[str] = set()
        self._ws = None
        self._stop = threading.Event()
        self.last_message_at = 0.0
        self.received = 0                         # octets reçus
        from .wsutil import Outbox
        self.outbox = Outbox("chain", self)

    # ---------- abonnements ----------
    def _send(self, payload: dict) -> bool:
        """Jamais bloquant : le message part d'un fil dédié (voir wsutil.Outbox)."""
        return self.outbox.put(payload)

    def force_reconnect(self, why: str):
        from .wsutil import force_close
        force_close(self, why, "Blockchain")

    def _max_silence(self):
        # sans token suivi, le silence est normal ; avec plusieurs tokens suivis, 3 min sans rien = connexion figée
        return 180 if len(self._wanted) >= 3 else None

    def _subscribe(self, mint: str):
        rid = next(self._ids)
        with self._lock:
            self._pending[rid] = mint
        self._send({"jsonrpc": "2.0", "id": rid, "method": "logsSubscribe",
                    "params": [{"mentions": [mint]}, {"commitment": "confirmed"}]})

    def watch(self, mints: list[str]):
        new = []
        with self._lock:
            for m in mints:
                if m not in self._wanted:
                    self._wanted.add(m)
                    new.append(m)
        for m in new:
            self._subscribe(m)

    def unwatch(self, mints: list[str]):
        for m in mints:
            with self._lock:
                self._wanted.discard(m)
                sub = self._sub_of.pop(m, None)
                if sub is not None:
                    self._mint_of_sub.pop(sub, None)
            if sub is not None:
                self._send({"jsonrpc": "2.0", "id": next(self._ids), "method": "logsUnsubscribe", "params": [sub]})

    def watched(self) -> set[str]:
        with self._lock:
            return set(self._wanted)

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

    # ---------- réception ----------
    def handle_message(self, msg: dict):
        if "id" in msg and "result" in msg and isinstance(msg.get("result"), int):
            with self._lock:
                mint = self._pending.pop(msg["id"], None)
                if mint is None:
                    return
                if mint in self._wanted:
                    self._sub_of[mint] = msg["result"]
                    self._mint_of_sub[msg["result"]] = mint
                    return
            # désabonné entre-temps
            self._send({"jsonrpc": "2.0", "id": next(self._ids), "method": "logsUnsubscribe",
                        "params": [msg["result"]]})
            return
        if "error" in msg:
            text = str(msg["error"].get("message") if isinstance(msg["error"], dict) else msg["error"])[:200]
            with self._lock:
                self._pending.pop(msg.get("id"), None)
            if not self.server_messages or self.server_messages[-1] != text:
                self.server_messages.append(text)
                log.warning("RPC websocket : %s", text)
            return
        if msg.get("method") != "logsNotification":
            return
        value = ((msg.get("params") or {}).get("result") or {}).get("value") or {}
        if value.get("err"):
            return
        sig = value.get("signature") or ""
        if sig in self._seen_set:     # la même transaction peut concerner 2 tokens suivis
            return
        self.notifications += 1
        logs = value.get("logs") or []
        trades = decode_trade_events(logs)
        if not trades:
            # Token migré : swap PumpSwap (activité comptée, sans montant)
            with self._lock:
                mint = self._mint_of_sub.get((msg.get("params") or {}).get("subscription"))
            for side in (decode_amm_swaps(logs) if mint else []):
                self.trade_times.append(time.time())
                self.events.put({"txType": side, "mint": mint, "traderPublicKey": "", "tokenAmount": 0.0,
                                 "solAmount": 0.0, "pool": "pump-amm", "signature": sig, "source": "chain-amm"})
            if mint and decode_amm_swaps(logs):
                self._remember(sig)
                return
        if not trades and any(PUMP_PROGRAM in (line or "") for line in value.get("logs") or []) \
                and any("Instruction: Buy" in l or "Instruction: Sell" in l for l in value.get("logs") or []):
            self.decode_failures += 1
        for t in trades:
            ev = to_portal_event(t, sig)
            if ev is None:
                self.decode_failures += 1
                continue
            self.trade_times.append(time.time())
            self.events.put(ev)
        self._remember(sig)

    def _remember(self, sig: str):
        if len(self._seen_sigs) == self._seen_sigs.maxlen:
            self._seen_set.discard(self._seen_sigs[0])
        self._seen_sigs.append(sig)
        self._seen_set.add(sig)

    # ---------- boucle ----------
    def start(self):
        from .wsutil import start_watchdog
        threading.Thread(target=self._run, name="chain-trades", daemon=True).start()
        start_watchdog(self, "chain", self._max_silence)

    def stop(self):
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass

    def _run(self):
        import websocket
        from . import credits
        metered = credits.is_helius(self.url)          # Helius facture le WebSocket au volume reçu
        delay = 2
        while not self._stop.is_set():
            def on_open(ws):
                nonlocal delay
                from .wsutil import set_send_timeout
                set_send_timeout(ws)
                self.connected, self.connected_since, delay = True, time.time(), 2
                with self._lock:
                    self._sub_of.clear()
                    self._mint_of_sub.clear()
                    self._pending.clear()
                    mints = list(self._wanted)
                log.info("⛓  Connecté à la blockchain pour les trades (%s)", "RPC public" if self.is_public else "RPC privé")
                for m in mints:
                    self._subscribe(m)

            def on_message(ws, raw):
                self.last_message_at = time.time()
                self.received += len(raw)
                if metered:
                    credits.METER.note_ws(len(raw), self.ws_label)
                try:
                    self.handle_message(json.loads(raw))
                except Exception as exc:
                    log.debug("Message websocket illisible : %s", exc)

            def on_close(ws, *a):
                self.connected = False

            def on_error(ws, err):
                log.debug("Websocket blockchain : %s", err)

            self._ws = websocket.WebSocketApp(self.url, on_open=on_open, on_message=on_message,
                                              on_close=on_close, on_error=on_error)
            self._ws.run_forever(ping_interval=30, ping_timeout=10)
            self.connected = False
            if self._stop.is_set():
                break
            log.warning("Connexion blockchain perdue, reconnexion dans %ds…", delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)


class CombinedStream:
    """Nouveaux tokens + migrations depuis PumpPortal (gratuit), trades depuis la source choisie."""

    def __init__(self, discovery, trades):
        self.discovery = discovery
        self.trades = trades

    def watch(self, mints):
        self.trades.watch(mints)

    def unwatch(self, mints):
        self.trades.unwatch(mints)

    def watched(self):
        return self.trades.watched()

    @property
    def connected(self) -> bool:
        return bool(self.discovery.connected and self.trades.connected)

    @property
    def connected_since(self) -> float:
        return max(self.discovery.connected_since, self.trades.connected_since)

    @property
    def has_key(self) -> bool:
        return self.trades.has_key

    @property
    def server_messages(self):
        return list(self.discovery.server_messages) + list(self.trades.server_messages)

    def trades_last(self, seconds: float = 60) -> int:
        return self.trades.trades_last(seconds)

    @property
    def decode_failures(self) -> int:
        return getattr(self.trades, "decode_failures", 0)

    @property
    def notifications(self) -> int:
        return getattr(self.trades, "notifications", 0)

    @property
    def kind(self) -> str:
        return "blockchain" if isinstance(self.trades, ChainTradeStream) else "pumpportal"

    def start(self):
        self.discovery.start()
        if self.trades is not self.discovery:
            self.trades.start()

    def stop(self):
        self.discovery.stop()
        if self.trades is not self.discovery:
            self.trades.stop()
