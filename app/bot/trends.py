"""Tendances du moment (2026.12.28-1), en MODE FANTÔME : aucune décision ne change.

Un « terme » est un mot du nom ou le ticker d'un coin. Pour chaque coin : combien de coins avec le même terme sont
sortis depuis 1 h / 6 h / 24 h, si le terme accélère, combien de comptes X différents le portent (un seul compte =
lancements en série), et ce qu'ont donné les coins précédents (issues connues AVANT la décision seulement).
Le rapport de l'interface ajoute les mots qui reviennent dans les tweets d'au moins 3 auteurs différents (24 h).
"""
from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

log = logging.getLogger(__name__)

HOUR = 3600.0
REFRESH_SEC = 15 * 60
HORIZON_SEC = 30 * 60
REPORT_CACHE_SEC = 60
STOP = set("""the and for you your with this that from are was were will just have has had not but all out now new
one its our who what when how why more than then them they his her their can get got use using into over about
coin coins token tokens pump fun pumpfun sol solana meme memecoin official http https com www live launch
les des une dans pour avec sur est pas qui que
every built most open time like two already instant first can't don't while some any other only make made back
day days week year today still even much many very also been being would could should there here where which
into onto off too own way see know need want let say said going people thing things world never ever again
before after because between through under without within each both same such these those does did done
own per via yet ago way look looks real true free full next last best good great big top right left
your yours mine him she her hers its ours theirs was were am is are be""".split())


def words(text: str | None) -> set[str]:
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"https?://\S+", " ", s)
    return {w for w in re.findall(r"[a-z0-9]+", s) if len(w) >= 3 and w not in STOP and not w.isdigit()}


def terms(name: str, symbol: str) -> set[str]:
    out = words(name)
    s = re.sub(r"[^a-z0-9]", "", str(symbol or "").lower())
    if len(s) >= 3 and s not in STOP and not s.isdigit():
        out.add(s)
    return out


class TrendIndex:
    def __init__(self):
        self.by_term: dict[str, list] = defaultdict(list)     # terme -> [(création, mint, auteur X)]
        self.mints: set[str] = set()
        self.fates: dict[str, tuple[float, dict]] = {}
        self.tweets: dict[str, tuple[float, str, set]] = {}   # id -> (vu, auteur, mots)

    def add(self, mint: str, created: float, name: str, symbol: str, author: str = ""):
        if not mint or not created or mint in self.mints:
            return
        self.mints.add(mint)
        for t in terms(name, symbol):
            self.by_term[t].append((created, mint, author))

    def _fates(self, entries, known_at: float) -> tuple[int, int, int]:
        known = [self.fates[e[1]][1] for e in entries if e[1] in self.fates and self.fates[e[1]][0] <= known_at]
        return len(known), sum(bool(f["x2"] or f["migrated"]) for f in known), sum(bool(f["dead"]) for f in known)

    def features(self, mint: str, created: float, decided: float, name: str, symbol: str) -> dict:
        best = None
        for t in terms(name, symbol):
            prev = [e for e in self.by_term.get(t, ()) if created - 24 * HOUR <= e[0] < created - 0.5 and e[1] != mint]
            n6 = sum(e[0] >= created - 6 * HOUR for e in prev)
            if best is None or (n6, len(prev)) > (best[0], len(best[1])):
                best = (n6, prev, t)
        if best is None:
            return {}
        n6, prev, term = best
        n1 = sum(e[0] >= created - HOUR for e in prev)
        known, x2, dead = self._fates(prev, decided)
        return {"tend_terme": term, "tend_1h": n1, "tend_6h": n6, "tend_24h": len(prev),
                "tend_montee": round((n1 + 1) / ((len(prev) - n1) / 23 + 1), 2),
                "tend_auteurs_6h": len({e[2] for e in prev if e[2] and e[0] >= created - 6 * HOUR}),
                "tend_connus": known, "tend_x2": x2, "tend_morts": dead}

    def report(self, now: float, top: int = 12) -> dict:
        rows = []
        for t, entries in list(self.by_term.items()):
            d = [e for e in entries if now - 24 * HOUR <= e[0] <= now]
            h6 = [e for e in d if e[0] >= now - 6 * HOUR]
            if len(h6) < 3:
                continue
            n1 = sum(e[0] >= now - HOUR for e in d)
            authors = len({e[2] for e in h6 if e[2]})
            known, x2, dead = self._fates(d, now)
            rows.append({"terme": t, "h1": n1, "h6": len(h6), "h24": len(d), "auteurs": authors,
                         "montee": round((n1 + 1) / ((len(d) - n1) / 23 + 1), 2),
                         "connus": known, "x2": x2, "morts": dead, "serie": authors <= 1 and len(h6) >= 5})
        rows.sort(key=lambda r: (not r["serie"], r["auteurs"] >= 3, r["montee"], r["h6"]), reverse=True)
        by_word = defaultdict(set)
        for seen, author, ws in list(self.tweets.values()):
            if author and now - 24 * HOUR <= seen <= now:
                for w in ws:
                    by_word[w].add(author)
        themes = sorted(((w, len(a)) for w, a in by_word.items() if len(a) >= 3), key=lambda x: -x[1])[:top]
        return {"termes": rows[:top], "mots_tweets": [{"mot": w, "auteurs": n} for w, n in themes]}


def build_index(data: Path, now: float | None = None) -> TrendIndex:
    from .creators import _fate, _jsonl
    from .tweets import _ts, parse_link
    idx = TrendIndex()
    since = (now or time.time()) - 3 * 24 * HOUR
    for r in _jsonl(Path(data) / "decisions.jsonl"):
        try:
            created = _ts(r["date"]) - float(r.get("age") or 0)
            if created < since:
                continue
            link = r.get("x_link") or (r.get("details") or {}).get("Lien X") or ""
            idx.add(r["mint"], created, r.get("name") or "", r.get("symbol") or "",
                    (parse_link(link) or {}).get("pseudo", ""))
        except (KeyError, ValueError, TypeError):
            continue
    for r in _jsonl(Path(data) / "outcomes.jsonl"):
        try:
            at = _ts(r["date"])
            if at < since:
                continue
            tw = (r.get("tweet") or {}).get("donnees") or {}
            if tw.get("id"):
                idx.tweets[tw["id"]] = (at, (tw.get("auteur") or {}).get("pseudo", ""), words(tw.get("texte")))
            if r.get("verdict") not in (None, "aberrant", "introuvable"):
                idx.fates[r["mint"]] = (at + HORIZON_SEC, _fate(r))
        except (KeyError, ValueError, TypeError):
            continue
    return idx


class TrendWatch:
    def __init__(self, data_dir: Path | None = None):
        self.data = Path(data_dir) if data_dir else None
        self.idx = TrendIndex()
        self.coins: dict[str, tuple] = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._report = (0.0, None)

    def note(self, mint: str, name: str, symbol: str, link: str = "", created: float | None = None):
        from .tweets import parse_link
        with self.lock:
            if mint in self.coins:
                return
            c = (created or time.time(), name, symbol, (parse_link(link) or {}).get("pseudo", ""))
            self.coins[mint] = c
            while len(self.coins) > 3000:
                self.coins.pop(next(iter(self.coins)))
            self.idx.add(mint, *c)

    def features(self, mint: str) -> dict:
        with self.lock:
            c = self.coins.get(mint)
            return self.idx.features(mint, c[0], time.time(), c[1], c[2]) if c else {}

    def report(self) -> dict:
        with self.lock:
            at, rep = self._report
            if rep is None or time.time() - at > REPORT_CACHE_SEC:
                rep = self.idx.report(time.time())
                self._report = (time.time(), rep)
            return rep

    def refresh(self):
        if self.data is None:
            return
        idx = build_index(self.data)
        with self.lock:
            for m, c in self.coins.items():
                idx.add(m, *c)
            self.idx, self._report = idx, (0.0, None)

    def start(self):
        threading.Thread(target=self._run, name="tendances", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(8)
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:
                log.warning("Tendances : relecture impossible : %s", exc)
            self._stop.wait(REFRESH_SEC)
