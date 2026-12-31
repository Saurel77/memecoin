"""Passé du créateur (« dev ») d'un coin : combien de coins il a lancés, et quelle part a migré (2026.12.31-4).

Lecture sur pump.fun (`frontend-api-v3.pump.fun/coins-v2/user-created-coins/<créateur>` : gratuit, sans clé, non officiel),
50 coins par page, 200 au plus. `count` = total ; `complete` = courbe remplie, donc migré (vérifié le 31/12 sur des coins
que le bot avait vus migrer). L'ordre est à peu près celui de la market cap actuelle : pour un créateur de plus de
200 coins, le nombre de migrés est un minimum.

- En direct : une lecture par créateur dès que le coin est observé, prête bien avant la décision à 20 s.
- Rattrapage : les créateurs des coins déjà jugés, un par un quand rien d'autre n'attend → data/devs.jsonl. On ne compte
  que les coins créés AVANT le coin jugé (et, pour les migrés, depuis plus d'une heure : pas de fuite du futur).
  pump.fun retire des coins morts : un vieux coin dont le créateur n'a plus aucun coin compte comme « premier coin »,
  sinon il ne resterait que les survivants dans cette classe.
- Inconnu (service en panne, coin pas encore listé) = variables absentes, jamais zéro.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger(__name__)

URL = "https://frontend-api-v3.pump.fun/coins-v2/user-created-coins/"
PAGE, MAX_PAGES = 50, 4
GAP_SEC = 0.7                   # entre deux lectures
REFRESH_SEC = 10 * 60           # créateur déjà lu : relu au plus toutes les 10 min
RETRY_SEC = 6                   # coin pas encore listé
MIGRATION_SEC = 3600
SAME_COIN_SEC = 60
MAX_PAUSE_SEC = 3600
CACHE = 3000
BACKFILL_IDLE_SEC = 30


def _get(creator: str, offset: int) -> tuple[int, dict | None]:
    import requests
    r = requests.get(URL + creator, params={"offset": offset, "limit": PAGE, "includeNsfw": "true"}, timeout=10,
                     headers={"Accept": "application/json", "User-Agent": "memebot (github.com/Saurel77/memecoin)"})
    return r.status_code, r.json() if r.status_code == 200 else None


def compute(rec: dict, created: float, mint: str | None = None, backfill: bool = False) -> dict:
    """rec : {"n": total, "coins": [[création, migré, mint?]]}. {} si on ne sait pas."""
    coins, total = rec.get("coins") or [], int(rec.get("n") or 0)
    if not coins and not backfill:
        return {}
    past = [c for c in coins if c[0] < created - SAME_COIN_SEC and (len(c) < 3 or c[2] != mint)]
    n = len(past)
    if total > len(coins) and coins:                    # liste coupée à 200 : même proportion pour le reste
        n = max(n, round(total * len(past) / len(coins)))
    mig = sum(1 for c in past if c[1] and c[0] < created - MIGRATION_SEC)
    out = {"dev_lances": n, "dev_migres": mig}
    if n:
        out["dev_migres_pct"] = round(100 * mig / n, 1)
    return out


def load_index(data_dir) -> dict[str, dict]:
    out = {}
    try:
        with open(Path(data_dir) / "devs.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                    if isinstance(r["coins"], list):
                        out[r["dev"]] = r
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return out


def created_at(r: dict) -> float | None:
    """Heure de création d'un coin suivi."""
    from .creators import _ts
    try:
        h = (r.get("historique") or {}).get("creation")
        return _ts(h) if h else _ts(r["date"]) - float((r.get("features") or {}).get("age") or 0)
    except (KeyError, ValueError, TypeError):
        return None


def of_row(r: dict, index: dict, creators: dict, age: int = 20) -> dict:
    """Passé du créateur d'un coin déjà suivi : mesure du direct, sinon rattrapage. {} si inconnu."""
    snap = (r.get("snapshots") or {}).get(str(age)) or {}
    if "dev_lances" in snap:
        return {}                                       # déjà dans la photo
    rec = index.get((r.get("features") or {}).get("createur_courbe") or creators.get(r.get("mint")) or "")
    t = created_at(r)
    return compute(rec, t, r.get("mint"), backfill=True) if rec and t and rec.get("lu", 0) >= t else {}


class DevWatch:
    def __init__(self, data_dir: Path | None = None, enabled=lambda: True, fetch=_get):
        self.data = Path(data_dir) if data_dir else None
        self.enabled, self.fetch = enabled, fetch
        self.lock = threading.Lock()
        self.cache: OrderedDict[str, dict] = OrderedDict()
        self.queue: OrderedDict[str, str] = OrderedDict()   # créateur -> coin, le plus récent servi en premier
        self.todo: list[str] = []
        self.done = 0
        self.failures, self.pause_until = 0, 0.0
        self.last_live = 0.0
        self._stop = threading.Event()
        self.on_done = None                             # rattrapage fini : réentraîner l'IA

    # -------- utilisé par le moteur
    def features(self, creator: str | None, mint: str, created: float, now: float | None = None) -> dict:
        if not creator or not self.enabled():
            return {}
        now = now or time.time()
        with self.lock:
            rec = self.cache.get(creator)
            wait = REFRESH_SEC if rec and rec["coins"] else RETRY_SEC
            if (rec is None or now - rec["lu"] > wait) and creator not in self.queue:
                self.queue[creator] = mint
                self.last_live = now
        return compute(rec, created, mint) if rec else {}

    # -------- lecture
    def read(self, creator: str, now: float | None = None) -> dict | None:
        coins, total, seen = [], 0, 0
        for page in range(MAX_PAGES):
            if page:
                self._stop.wait(GAP_SEC)
            code = 0
            try:
                code, d = self.fetch(creator, page * PAGE)
                part = d["coins"] if code == 200 else None
                total = int(d["count"]) if part is not None else total
                coins += [[round(c["created_timestamp"] / 1000), int(bool(c.get("complete"))), c["mint"]]
                          for c in part if c.get("program", "pump") == "pump"]
            except Exception as exc:
                log.debug("Passé du créateur %s illisible : %s", creator[:6], exc)
                self.failures += 1
                if code in (403, 429) or self.failures >= 3:
                    self.pause_until = (now or time.time()) + min(MAX_PAUSE_SEC, 120 * 2 ** min(self.failures - 1, 5))
                return None
            seen += len(part)
            if len(part) < PAGE:
                break
        self.failures = 0
        if seen < PAGE * MAX_PAGES or total <= seen:        # tout est lu : seuls les coins pump.fun comptent
            total = len(coins)
        elif seen:                                          # liste coupée : même part de pump.fun pour le reste
            total = round(total * len(coins) / seen)
        return {"dev": creator, "lu": round(now or time.time(), 1), "n": total, "coins": coins}

    def step(self, now: float | None = None) -> bool:
        """Une lecture : un coin en direct d'abord, sinon un créateur du rattrapage."""
        now = now or time.time()
        if now < self.pause_until:
            return False
        with self.lock:
            creator = self.queue.popitem(last=True)[0] if self.queue else None
            while len(self.queue) > 50:                 # trop en retard : ces coins sont déjà décidés
                self.queue.popitem(last=False)
        if creator:
            rec = self.read(creator, now)
            if rec:
                with self.lock:
                    self.cache[creator] = rec
                    self.cache.move_to_end(creator)
                    while len(self.cache) > CACHE:
                        self.cache.popitem(last=False)
            return True
        if not self.todo or now - self.last_live < 2:
            return False
        rec = self.read(self.todo[-1], now)
        if rec:
            self.todo.pop()
            self.done += 1
            rec["coins"] = [c[:2] for c in rec["coins"]]
            with open(self.data / "devs.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            if not self.todo and self.on_done is not None:
                self.on_done()
        return True

    def plan_backfill(self):
        """Créateurs des coins jugeables par l'IA, sans passé connu."""
        from . import decider
        from .creators import _jsonl, load_creators
        known, creators = load_index(self.data), load_creators(self.data)
        todo = OrderedDict()
        for name in ("historique.jsonl", "outcomes.jsonl"):
            for r in decider.training_rows(list(_jsonl(self.data / name))):
                if "dev_lances" in ((r.get("snapshots") or {}).get("20") or {}):
                    continue
                c = (r.get("features") or {}).get("createur_courbe") or creators.get(r.get("mint"))
                if c and c not in known:
                    todo[c] = 1
        self.todo, self.done = list(todo), len(known)

    def status(self) -> dict:
        return {"actif": bool(self.enabled()), "lus": self.done, "reste": len(self.todo),
                "en_pause": max(0, round(self.pause_until - time.time()))}

    # -------- tâche de fond
    def start(self):
        threading.Thread(target=self._run, name="devs", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        planned, t0 = self.data is None, time.time()
        while not self._stop.is_set():
            try:
                if not self.enabled():
                    self._stop.wait(5)
                    continue
                if not planned and time.time() - t0 > BACKFILL_IDLE_SEC:
                    planned = True
                    self.plan_backfill()
                self._stop.wait(GAP_SEC if self.step() else 0.2)
            except Exception as exc:
                log.warning("Passé des créateurs : %s", exc)
                self._stop.wait(10)
