"""Qui est en live sur Twitch parmi les traders connus (2026.12.31-3).

Lecture chez DecAPI (`decapi.me/twitch/uptime/<chaîne>` : gratuit, sans clé, non officiel) : une durée = en live,
« … is offline » = hors ligne, toute autre réponse = on ne sait pas. Une chaîne toutes les quelques secondes, un tour toutes
les EVERY_SEC ; pause croissante si le service ne répond plus. Twitch seulement : Kick demande une clé, X et YouTube n'ont
rien de gratuit et sans clé. Les débuts et fins de live sont gardés dans data/lives.jsonl pour l'apprentissage.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

URL = "https://decapi.me/twitch/uptime/"
EVERY_SEC = 120
GAP_SEC = 2.0
STALE_SEC = 7 * 60              # au-delà, l'état n'est plus sûr : « on ne sait pas »
MAX_PAUSE_SEC = 3600
UPTIME = re.compile(r"^\d+ (second|minute|hour|day|week)s?\b", re.I)
CHANNEL = re.compile(r"^[a-z0-9_]{3,25}$")


def parse(text: str) -> bool | None:
    t = (text or "").strip()
    if UPTIME.match(t):
        return True
    return False if t.lower().endswith("is offline") else None


def _get(channel: str) -> tuple[int, str]:
    import requests
    r = requests.get(URL + channel, timeout=10, headers={"User-Agent": "memebot (github.com/Saurel77/memecoin)"})
    return r.status_code, r.text[:200]


class LiveWatch:
    def __init__(self, data_dir: Path | None, channels, enabled=lambda: True, fetch=_get):
        self.path = Path(data_dir) / "lives.jsonl" if data_dir else None
        self.channels = channels                        # () -> {nom du trader: chaîne Twitch}
        self.enabled, self.fetch = enabled, fetch
        self.state: dict[str, tuple[bool, float]] = {}  # nom -> (en live, vérifié à)
        self.failures, self.pause_until = 0, 0.0
        self._stop = threading.Event()

    def is_live(self, name: str, now: float | None = None) -> bool | None:
        s = self.state.get(name)
        return s[0] if s and (now or time.time()) - s[1] <= STALE_SEC else None

    def live_names(self) -> list[str]:
        return sorted(n for n in list(self.state) if self.is_live(n))

    def check(self, name: str, channel: str, now: float | None = None):
        now = now or time.time()
        try:
            code, text = self.fetch(channel)
            live = parse(text) if code == 200 else None
        except Exception as exc:
            code, live = 0, None
            log.debug("Live de %s illisible : %s", name, exc)
        if live is None:
            self.failures += 1
            if code == 429 or self.failures >= 3:
                self.pause_until = now + min(MAX_PAUSE_SEC, 300 * 2 ** min(self.failures - 1, 6))
            return
        self.failures = 0
        before = self.is_live(name, now)
        self.state[name] = (live, now)
        if live != before and (live or before is not None):
            log.info("%s %s", "🔴" if live else "⚫", f"{name} est en live sur Twitch" if live else f"{name} a fini son live")
            if self.path is not None:
                try:
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "nom": name,
                                             "live": live}, ensure_ascii=False) + "\n")
                except OSError as exc:
                    log.debug("lives.jsonl : %s", exc)

    def status(self) -> dict:
        return {"en_live": self.live_names(), "chaines": len(self.channels()),
                "lues": sum(self.is_live(n) is not None for n in list(self.state)),
                "en_pause": max(0, round(self.pause_until - time.time()))}

    def start(self):
        threading.Thread(target=self._run, name="lives", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(5)
        while not self._stop.is_set():
            if self.enabled():
                for name, channel in self.channels().items():
                    if self._stop.is_set() or time.time() < self.pause_until:
                        break
                    self.check(name, channel)
                    self._stop.wait(GAP_SEC)
            self._stop.wait(EVERY_SEC)
