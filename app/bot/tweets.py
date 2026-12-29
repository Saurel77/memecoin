"""Tweet rattaché à chaque coin : collecte en mode fantôme (2026.12.23-2).

Rien ici ne change une décision. Les variables `tw_*` sont ajoutées aux mesures du coin (photos à 20 / 45 / 90 / 180 s,
décision) et le tweet lui-même (texte, auteur) au bloc `tweet` de la ligne de `outcomes.jsonl`. Elles ne pourront
servir qu'après la preuve habituelle (tools/variables.py : ≥ 300 coins jugés, jours jamais vus, résultat net) et
l'accord de l'utilisateur.

Trois familles de mesures :
1. Répétition (sans appel réseau, depuis les coins déjà vus) : rang du coin sur le même tweet, temps depuis le premier
   coin de ce tweet, issues connues des coins précédents du même tweet (mort vite, x2, migré), coins déjà lancés sur
   des tweets du même auteur, relances du même nom / ticker. Seules les issues connues AVANT la décision comptent.
2. Le tweet, lu chez FxTwitter (api.fxtwitter.com : gratuit, sans clé, non officiel) : engagement (likes, reposts,
   réponses, vues…) lu deux fois (vers 5-15 s et vers 40 s) pour mesurer sa vitesse, auteur (abonnés, certification,
   âge du compte), média, langue, nom / ticker / adresse du coin dans le texte, liens externes.
3. L'âge du tweet à la création du coin, tiré de son identifiant (un identifiant X contient son heure de création) :
   toujours connu, même si FxTwitter ne répond pas.

FxTwitter peut refuser ou tomber : chaque échec est compté, les lectures s'espacent (pause croissante jusqu'à 10 min)
et le bot continue comme avant. Engagement : impossible à rattraper après coup (on ne lit que les chiffres
d'aujourd'hui), d'où la collecte en direct.
"""
from __future__ import annotations

import calendar
import logging
import re
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)

API = "https://api.fxtwitter.com"
TWITTER_EPOCH_MS = 1288834974657
MIN_REREAD_SEC = 15.0          # un même tweet n'est pas relu plus souvent (plusieurs coins peuvent le partager)
SECOND_READ_AGE = 38.0         # 2e lecture quand le coin a cet âge : l'engagement de la photo à 45 s est plus récent
MAX_PER_MIN = 120              # bien sous la limite annoncée par FxTwitter (1000 / min par adresse IP)
TIMEOUT_SEC = 6.0
MAX_PAUSE_SEC = 600.0
REFRESH_SEC = 30 * 60          # index des coins déjà vus (répétition), relu toutes les 30 min
DAY = 86400.0
HORIZON_SEC = 30 * 60          # issue d'un coin connue à la fin de son suivi de 30 min

_STATUS_RE = re.compile(r"(?:twitter|x)\.com/(?:#!/)?([A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/(\d{6,25})", re.I)
_COMMUNITY_RE = re.compile(r"(?:twitter|x)\.com/i/communities/(\d{6,25})", re.I)
_PROFILE_RE = re.compile(r"(?:twitter|x)\.com/(?:#!/)?@?([A-Za-z0-9_]{1,15})/?(?:[?#].*)?$", re.I)
_RESERVED = {"i", "home", "search", "intent", "share", "hashtag", "explore", "settings", "messages", "notifications",
             "login", "signup", "tos", "privacy", "communities", "compose"}
_CRYPTO_WORDS = re.compile(r"(?:\$[a-z]|\bpump\.?fun\b|\bmemecoin|\bcoin\b|\btoken\b|\bsolana\b|\bsol\b|\bca\b|\bticker\b"
                           r"|\bdex\b|\bcto\b|\bairdrop|\bcommunity takeover)", re.I)
_URL_RE = re.compile(r"https?://[^\s]+", re.I)


# ---------------------------------------------------------------------------- lien et identifiant
def parse_link(link: str | None) -> dict | None:
    """Type du lien X d'un coin : tweet (id + pseudo), profil, communauté ; None si ce n'est pas un lien X."""
    s = (link or "").strip()
    if not s:
        return None
    m = _STATUS_RE.search(s)
    if m:
        handle = m.group(1)
        return {"type": "tweet", "id": m.group(2), "pseudo": "" if handle.lower() in ("i", "i/web") else handle.lower()}
    m = _COMMUNITY_RE.search(s)
    if m:
        return {"type": "communaute", "id": m.group(1)}
    m = _PROFILE_RE.search(s.split("?")[0].rstrip("/") + "/")
    if m and m.group(1).lower() not in _RESERVED:
        return {"type": "profil", "pseudo": m.group(1).lower()}
    if re.search(r"(?:twitter|x)\.com", s, re.I):
        return {"type": "autre"}
    return None


def tweet_time(tweet_id: str | int) -> float | None:
    """Heure de création (epoch, s) d'un tweet, lue dans son identifiant (« snowflake »)."""
    try:
        v = int(tweet_id)
    except (TypeError, ValueError):
        return None
    if v < 1 << 32:                     # anciens identifiants (avant fin 2010) : pas d'heure dedans
        return None
    return ((v >> 22) + TWITTER_EPOCH_MS) / 1000


def norm(s: str | None) -> str:
    """Minuscules, sans accents ni ponctuation (pour comparer un nom de coin et un texte)."""
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", s)


def _x_time(s: str | None) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(str(s), "%a %b %d %H:%M:%S +0000 %Y")))
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------- lecture d'une réponse FxTwitter
def _author(a: dict, at: float | None) -> dict:
    a = a or {}
    joined = _x_time(a.get("joined"))
    verif = a.get("verification") or {}
    bio = str(a.get("description") or "")
    return {"pseudo": str(a.get("screen_name") or "").lower(), "nom": str(a.get("name") or "")[:80],
            "abonnes": a.get("followers"), "abonnements": a.get("following"), "tweets": a.get("statuses"),
            "certifie": bool(verif.get("verified")), "certif_type": str(verif.get("type") or ""),
            "compte_jours": round((at - joined) / DAY, 1) if joined and at else None,
            "bio": bio[:200], "site": str(((a.get("website") or {}).get("display_url")) or "")[:80]}


def parse_status(js: dict) -> dict | None:
    """Champs utiles d'une réponse /2/status/:id (ou /:pseudo/status/:id) ; None si le tweet est illisible."""
    st = (js or {}).get("status") or (js or {}).get("tweet")
    if not isinstance(st, dict) or not st.get("id"):
        return None
    created = st.get("created_timestamp") or _x_time(st.get("created_at"))
    media = st.get("media") or {}
    kind = "video" if media.get("videos") else "photo" if media.get("photos") else ("autre" if media.get("all") else "")
    raw = (st.get("raw_text") or {}).get("text") or st.get("text") or ""
    urls = [u for u in _URL_RE.findall(str(st.get("text") or "")) if not re.search(r"(?:x|twitter)\.com|t\.co/", u)]
    for f in ((st.get("raw_text") or {}).get("facets") or []):
        if isinstance(f, dict) and f.get("type") == "url" and f.get("replacement"):
            urls.append(str(f["replacement"]))
    return {"id": str(st["id"]), "texte": str(st.get("text") or raw)[:600], "cree": created,
            "likes": st.get("likes"), "reposts": st.get("reposts", st.get("retweets")), "reponses": st.get("replies"),
            "citations": st.get("quotes"), "favoris": st.get("bookmarks"), "vues": st.get("views"),
            "langue": str(st.get("lang") or ""), "media": kind, "sensible": bool(st.get("possibly_sensitive")),
            "note": st.get("community_note") is not None, "reponse_a": bool(st.get("replying_to")),
            "citation": bool(st.get("quote")), "liens": list(dict.fromkeys(urls))[:5],
            "auteur": _author(st.get("author") or {}, created)}


def parse_profile(js: dict, now: float) -> dict | None:
    u = (js or {}).get("user")
    if not isinstance(u, dict) or not u.get("screen_name"):
        return None
    return {"auteur": _author(u, now)}


# ---------------------------------------------------------------------------- variables d'un coin
def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def tweet_features(info: dict, reading: dict | None, coin: dict) -> dict:
    """Variables `tw_*` d'un coin : lien (info), dernière lecture FxTwitter (reading) et coin {nom, symbole, mint,
    cree}."""
    f: dict = {"tw_type": info.get("type", "aucun")}
    created = coin.get("cree")
    tt = tweet_time(info.get("id")) if info.get("type") == "tweet" else None
    if tt and created:
        f["tw_age_min"] = round((created - tt) / 60, 1)
    if not reading:
        f["tw_lu"] = False
        return f
    data, at = reading.get("data") or {}, reading.get("t")
    f["tw_lu"] = True
    if created and at:
        f["tw_lu_age"] = round(at - created, 1)
    a = data.get("auteur") or {}
    for k in ("abonnes", "abonnements", "tweets", "compte_jours"):
        if _num(a.get(k)) is not None:
            f["tw_auteur_" + k] = a[k]
    f["tw_auteur_certifie"] = bool(a.get("certifie"))
    f["tw_auteur_certif_type"] = a.get("certif_type") or ""
    name, sym = norm(coin.get("nom")), norm(coin.get("symbole"))
    bio_handle = norm(a.get("bio")) + "|" + norm(a.get("pseudo")) + "|" + norm(a.get("nom"))
    f["tw_auteur_bio_crypto"] = bool(_CRYPTO_WORDS.search(a.get("bio") or ""))
    f["tw_auteur_nom_coin"] = bool((len(name) >= 3 and name in bio_handle) or (len(sym) >= 3 and sym in bio_handle))
    f["tw_auteur_site"] = bool(a.get("site"))
    if info.get("type") != "tweet" or "id" not in data:
        return f
    eng = [_num(data.get(k)) for k in ("likes", "reposts", "reponses", "citations")]
    for k, v in zip(("likes", "reposts", "reponses", "citations"), eng):
        if v is not None:
            f["tw_" + k] = v
    for k in ("favoris", "vues"):
        if _num(data.get(k)) is not None:
            f["tw_" + k] = data[k]
    cree = data.get("cree") or tt
    if cree and at:
        age_min = max(1.0, (at - cree) / 60)
        if any(v is not None for v in eng):
            f["tw_engagement_min"] = round(sum(v or 0 for v in eng) / age_min, 3)
        if _num(data.get("vues")) is not None:
            f["tw_vues_min"] = round(data["vues"] / age_min, 2)
    text = data.get("texte") or ""
    nt = norm(text)
    f.update({"tw_media": data.get("media") or "aucun", "tw_langue": data.get("langue") or "",
              "tw_longueur": len(text), "tw_reponse": bool(data.get("reponse_a")),
              "tw_citation": bool(data.get("citation")), "tw_note": bool(data.get("note")),
              "tw_sensible": bool(data.get("sensible")),
              "tw_nom_dans_texte": bool((len(name) >= 3 and name in nt) or (len(sym) >= 3 and sym in nt)),
              "tw_ticker_dans_texte": bool(sym and re.search(r"\$" + re.escape(coin.get("symbole") or "") + r"\b",
                                                             text, re.I)),
              "tw_mint_dans_texte": bool(coin.get("mint") and coin["mint"] in text),
              "tw_crypto_dans_texte": bool(_CRYPTO_WORDS.search(text)),
              "tw_liens_externes": len(data.get("liens") or []),
              "tw_github": any("github.com" in u for u in data.get("liens") or []) or "github.com" in text.lower()})
    return f


# ---------------------------------------------------------------------------- coins déjà vus (répétition)
def _fate(r: dict) -> dict:
    from .creators import _fate as creator_fate
    return creator_fate(r)


class TweetIndex:
    """Coins déjà vus : par tweet, par auteur, par nom et par ticker → [(heure de création, mint)] ; issues connues."""

    def __init__(self):
        self.by_tweet: dict[str, list] = {}
        self.by_author: dict[str, list] = {}
        self.by_name: dict[str, list] = {}
        self.by_symbol: dict[str, list] = {}
        self.fates: dict[str, tuple[float, dict]] = {}
        self.mints: set[str] = set()

    def add(self, mint: str, created: float, info: dict | None, name: str = "", symbol: str = ""):
        if not mint or mint in self.mints or not created:
            return
        self.mints.add(mint)
        info = info or {}
        if info.get("type") == "tweet":
            self.by_tweet.setdefault(info["id"], []).append((created, mint))
        if info.get("pseudo"):
            self.by_author.setdefault(info["pseudo"], []).append((created, mint, info.get("id") or ""))
        n, s = norm(name), norm(symbol)
        if len(n) >= 2:
            self.by_name.setdefault(n, []).append((created, mint))
        if len(s) >= 2:
            self.by_symbol.setdefault(s, []).append((created, mint))

    def add_fate(self, mint: str, known_at: float, row: dict):
        self.fates[mint] = (known_at, _fate(row))

    def features(self, mint: str, created: float, decided: float, info: dict | None, name: str = "",
                 symbol: str = "") -> dict:
        """Répétition, sans fuite du futur : coins créés avant celui-ci, issues connues avant la décision."""
        info = info or {}
        f: dict = {}

        def before(lst):
            return [e for e in lst if e[0] < created - 0.5 and e[1] != mint]

        def fates(lst):
            known = [self.fates[e[1]][1] for e in lst if e[1] in self.fates and self.fates[e[1]][0] <= decided]
            return {"connus": len(known), "morts": sum(x["dead"] for x in known),
                    "x2": sum(x["x2"] or x["migrated"] for x in known)}
        if info.get("type") == "tweet":
            prev = before(self.by_tweet.get(info["id"], []))
            f["tw_rang"] = len(prev) + 1
            f["tw_rang_1h"] = sum(1 for e in prev if e[0] >= created - 3600) + 1
            if prev:
                f["tw_premier_ecart_min"] = round((created - min(e[0] for e in prev)) / 60, 1)
                fa = fates(prev)
                f.update({"tw_prec_connus": fa["connus"], "tw_prec_morts": fa["morts"], "tw_prec_x2": fa["x2"]})
        if info.get("pseudo"):
            prev = [e for e in before(self.by_author.get(info["pseudo"], [])) if e[0] >= created - 7 * DAY]
            f["tw_auteur_coins_7j"] = len(prev)
            f["tw_auteur_tweets_7j"] = len({e[2] for e in prev if e[2]})
            if prev:
                fa = fates(prev)
                f.update({"tw_auteur_connus": fa["connus"], "tw_auteur_morts": fa["morts"], "tw_auteur_x2": fa["x2"]})
        n, s = norm(name), norm(symbol)
        if len(n) >= 2:
            f["nom_relances_24h"] = sum(1 for e in before(self.by_name.get(n, [])) if e[0] >= created - DAY)
        if len(s) >= 2:
            f["ticker_relances_24h"] = sum(1 for e in before(self.by_symbol.get(s, [])) if e[0] >= created - DAY)
        return f


def _ts(date: str) -> float:
    return time.mktime(time.strptime(date, "%Y-%m-%d %H:%M:%S"))


def build_index(data: Path) -> TweetIndex:
    """Index depuis data/decisions.jsonl (lien X, nom, ticker, âge) et data/outcomes.jsonl (issues)."""
    from .creators import _jsonl
    idx = TweetIndex()
    rows = []
    for r in _jsonl(Path(data) / "decisions.jsonl"):
        try:
            link = r.get("x_link") or (r.get("details") or {}).get("Lien X") or ""
            rows.append((_ts(r["date"]) - float(r.get("age") or 0), r["mint"], link, r.get("name") or "",
                         r.get("symbol") or ""))
        except (KeyError, ValueError, TypeError):
            continue
    rows.sort()
    for created, mint, link, name, sym in rows:
        idx.add(mint, created, parse_link(link), name, sym)
    for r in _jsonl(Path(data) / "outcomes.jsonl"):
        if r.get("verdict") in (None, "aberrant", "introuvable"):
            continue
        try:
            idx.add_fate(r["mint"], _ts(r["date"]) + float(r.get("horizon_min") or 30) * 60, r)
        except (KeyError, ValueError, TypeError):
            continue
    return idx


# ---------------------------------------------------------------------------- en direct
class TweetWatch:
    """Lit le tweet de chaque coin en tâche de fond et fournit ses variables au moteur (jamais bloquant)."""

    def __init__(self, data_dir: Path | None = None, fetch=None, enabled=lambda: True):
        self.data = Path(data_dir) if data_dir else None
        self.fetch = fetch or self._http_get
        self.enabled = enabled
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tweets")
        self.coins: dict[str, dict] = {}         # mint -> {info, nom, symbole, cree, relu}
        self.readings: dict[str, dict] = {}      # clé (id du tweet, ou @pseudo) -> {t, data} : dernière lecture
        self.first: dict[str, dict] = {}         # clé -> première lecture
        self.inflight: set[str] = set()
        self.calls = deque(maxlen=MAX_PER_MIN)
        self.pause_until = 0.0
        self.fails_in_row = 0
        self.stats = {"lectures": 0, "echecs": 0, "introuvables": 0, "limites": 0, "derniere_erreur": ""}
        self.idx: TweetIndex | None = None
        self._stop = threading.Event()
        self._session = None

    # -------- réseau
    def _http_get(self, path: str):
        """(code HTTP, JSON ou None)."""
        import requests
        if self._session is None:
            self._session = requests.Session()
            self._session.headers.update({"User-Agent": "memebot (collecte fantome)", "Accept": "application/json"})
        r = self._session.get(API + path, timeout=TIMEOUT_SEC)
        try:
            js = r.json()
        except ValueError:
            js = None
        return r.status_code, js

    @staticmethod
    def _key(info: dict) -> str | None:
        if info.get("type") == "tweet":
            return info["id"]
        if info.get("type") == "profil":
            return "@" + info["pseudo"]
        return None

    def _can_call(self, now: float) -> bool:
        if now < self.pause_until:
            return False
        if len(self.calls) >= MAX_PER_MIN and now - self.calls[0] < 60:
            return False
        return True

    def _read(self, key: str):
        try:
            path = f"/2/profile/{key[1:]}" if key.startswith("@") else f"/2/status/{key}"
            code, js = self.fetch(path)
            now = time.time()
            data = None
            if key.startswith("@") and code == 404:          # profil refusé par la v2 : essai de l'ancienne adresse
                code, js = self.fetch(f"/{key[1:]}")
                now = time.time()
            if code == 200 and js:
                data = parse_profile(js, now) if key.startswith("@") else parse_status(js)
            with self.lock:
                if data is not None:
                    self.readings[key] = {"t": now, "data": data}
                    self.first.setdefault(key, self.readings[key])
                    self.stats["lectures"] += 1
                    self.fails_in_row = 0
                elif code in (400, 404) or (code in (401, 403) and not key.startswith("@")):
                    self.stats["introuvables"] += 1          # supprimé, privé ou faux identifiant
                    self.readings.setdefault(key, {"t": now, "data": None, "code": code,
                                                   "message": str((js or {}).get("message") or "")[:80]})
                else:
                    self._failed(now, f"code {code}", limited=code == 429)
        except Exception as exc:
            with self.lock:
                self._failed(time.time(), str(exc)[:120])
        finally:
            with self.lock:
                self.inflight.discard(key)

    def _failed(self, now: float, why: str, limited: bool = False):
        self.stats["echecs"] += 1
        self.stats["limites"] += int(limited)
        self.stats["derniere_erreur"] = why
        self.fails_in_row += 1
        if limited or self.fails_in_row >= 3:            # pause croissante : 1, 2, 4… min, au plus 10 min
            self.pause_until = now + min(MAX_PAUSE_SEC, 60.0 * 2 ** max(0, self.fails_in_row - 3))

    def _request(self, key: str, now: float):
        last = self.readings.get(key)
        if key in self.inflight or (last and now - last["t"] < MIN_REREAD_SEC):
            return
        if last and last.get("data") is None:          # introuvable : pas de relecture
            return
        if not self._can_call(now):
            return
        self.inflight.add(key)
        self.calls.append(now)
        self.pool.submit(self._read, key)

    # -------- utilisé par le moteur
    def note(self, mint: str, link: str, name: str = "", symbol: str = "", created: float | None = None):
        """Un coin vient d'avoir son lien X : 1re lecture du tweet tout de suite."""
        info = parse_link(link)
        if info is None or not self.enabled():
            return
        created = created or time.time()
        with self.lock:
            if mint in self.coins:
                return
            self.coins[mint] = {"info": info, "nom": name, "symbole": symbol, "cree": created, "mint": mint,
                                "relu": False}
            while len(self.coins) > 3000:
                self.coins.pop(next(iter(self.coins)))
            if self.idx is not None:                      # les coins suivants sur le même tweet le voient
                self.idx.add(mint, created, info, name, symbol)
            key = self._key(info)
            if key:
                self._request(key, time.time())

    def tick(self, mint: str, age: float):
        """2e lecture quand le coin atteint SECOND_READ_AGE s (vitesse de l'engagement)."""
        if age < SECOND_READ_AGE:
            return
        with self.lock:
            c = self.coins.get(mint)
            if c is None or c["relu"]:
                return
            c["relu"] = True
            key = self._key(c["info"])
            if key:
                self._request(key, time.time())

    def features(self, mint: str, name: str = "", symbol: str = "") -> dict:
        with self.lock:
            c = self.coins.get(mint)
            if c is None:
                return {}
            if name and not c["nom"]:
                c["nom"] = name
            if symbol and not c["symbole"]:
                c["symbole"] = symbol
            key = self._key(c["info"])
            reading = self.readings.get(key) if key else None
            first = self.first.get(key) if key else None
            idx = self.idx
        f = tweet_features(c["info"], reading, c)
        if first is not None and reading is not None and first is not reading and first.get("data"):
            d0, d1 = first["data"], reading.get("data") or {}
            dt = (reading["t"] - first["t"]) / 60
            if dt > 0 and _num(d0.get("likes")) is not None and _num(d1.get("likes")) is not None:
                f["tw_likes_gain_min"] = round((d1["likes"] - d0["likes"]) / dt, 2)
            if dt > 0 and _num(d0.get("vues")) is not None and _num(d1.get("vues")) is not None:
                f["tw_vues_gain_min"] = round((d1["vues"] - d0["vues"]) / dt, 1)
        if idx is not None:
            f.update(idx.features(mint, c["cree"], time.time(), c["info"], c["nom"], c["symbole"]))
        return f

    def block(self, mint: str) -> dict | None:
        """Le tweet lui-même (texte, auteur, lectures) pour la ligne de outcomes.jsonl, analysé plus tard."""
        with self.lock:
            c = self.coins.get(mint)
            if c is None:
                return None
            key = self._key(c["info"])
            reading, first = (self.readings.get(key), self.first.get(key)) if key else (None, None)
        out = {"lien": c["info"]}
        if reading and reading.get("data"):
            d = dict(reading["data"])
            out.update({"donnees": d, "lu_age": round(reading["t"] - c["cree"], 1)})
            if first and first is not reading and first.get("data"):
                keep = ("likes", "reposts", "reponses", "citations", "favoris", "vues")
                out["premiere"] = {"lu_age": round(first["t"] - c["cree"], 1),
                                   **{k: first["data"].get(k) for k in keep if k in first["data"]}}
        elif reading is not None:
            out["introuvable"] = True
            out.update({k: reading[k] for k in ("code", "message") if reading.get(k)})
        return out

    def status(self) -> dict:
        with self.lock:
            return {**self.stats, "coins": len(self.coins), "tweets": len(self.readings),
                    "en_pause": max(0, round(self.pause_until - time.time())), "index": self.idx is not None}

    # -------- index de répétition (tâche de fond)
    def start(self):
        threading.Thread(target=self._run, name="tweets-index", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        self._stop.wait(5)
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:
                log.warning("Index des tweets impossible : %s", exc)
            self._stop.wait(REFRESH_SEC)

    def refresh(self):
        if self.data is None:
            return
        idx = build_index(self.data)
        with self.lock:
            for m, c in self.coins.items():           # coins vus depuis la dernière lecture des fichiers
                idx.add(m, c["cree"], c["info"], c["nom"], c["symbole"])
            self.idx = idx
