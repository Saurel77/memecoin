"""Client HTTP avec limitation de débit et nouvelles tentatives."""
from __future__ import annotations

import logging
import threading
import time

import requests

log = logging.getLogger(__name__)


class ApiError(Exception):
    pass


class RateLimitedClient:
    def __init__(self, base_url: str, min_interval_sec: float, headers: dict | None = None,
                 timeout: float = 15, retries: int = 3):
        self.base_url = base_url.rstrip("/")
        self.min_interval = min_interval_sec
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "memebot/1.0"})
        if headers:
            self.session.headers.update(headers)
        self._last = 0.0
        self._lock = threading.Lock()

    def _wait(self):
        with self._lock:
            delta = time.monotonic() - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()

    def request(self, method: str, path: str, **kwargs):
        url = path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"
        last_err = None
        for attempt in range(1, self.retries + 1):
            self._wait()
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                last_err = exc
                log.debug("Erreur réseau %s (tentative %d) : %s", url, attempt, exc)
                time.sleep(1.5 * attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = ApiError(f"HTTP {resp.status_code} sur {url}")
                wait = 2 * attempt if resp.status_code >= 500 else 5 * attempt
                log.debug("%s, nouvelle tentative dans %ss", last_err, wait)
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise ApiError(f"HTTP {resp.status_code} sur {url} : {resp.text[:200]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise ApiError(f"Réponse non JSON depuis {url}") from exc
        raise ApiError(f"Échec après {self.retries} tentatives : {last_err}")

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.request("POST", path, **kwargs)
