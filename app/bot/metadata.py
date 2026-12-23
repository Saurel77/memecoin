"""Métadonnées d'un token pump.fun (nom, description, liens Twitter/X, Telegram, site).

Utilisé par le filtre « rattaché à un tweet » : à la création d'un token, le bot lit
ses métadonnées (fichier JSON, souvent sur IPFS) et cherche un lien vers X/Twitter.
IPFS est parfois lent : plusieurs passerelles sont essayées EN PARALLÈLE, avec une
seconde tentative, et la cause exacte d'un échec est conservée pour le diagnostic.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

import requests

TWEET_RE = re.compile(r"(?:https?://)?(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:[A-Za-z0-9_]{1,15}|i(?:/web)?)/status(?:es)?/\d+",
                      re.I)
X_RE = re.compile(r"(?:https?://)?(?:www\.|mobile\.)?(?:twitter|x)\.com/[^\s\"'<>]+", re.I)
GATEWAYS = [
    "https://pump.mypinata.cloud/ipfs/",
    "https://ipfs.io/ipfs/",
    "https://gateway.pinata.cloud/ipfs/",
    "https://dweb.link/ipfs/",
    "https://w3s.link/ipfs/",
    "https://4everland.io/ipfs/",
]
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="ipfs")
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "Mozilla/5.0 memebot", "Accept": "application/json,*/*"})


@dataclass
class SocialResult:
    ok: bool
    reasons: list
    link: str = ""
    kind: str = ""          # tweet | x | ""
    symbol: str = ""
    name: str = ""
    details: dict = field(default_factory=dict)
    image: str = ""


def image_url(meta: dict) -> str:
    """Adresse affichable du logo du token (ipfs:// converti vers une passerelle)."""
    img = str((meta or {}).get("image") or "").strip()
    if img.startswith("ipfs://"):
        img = GATEWAYS[0] + img[7:]
    return img if img.startswith("https://") and len(img) < 400 else ""


def candidate_urls(uri: str) -> list[str]:
    uri = (uri or "").strip()
    urls = [uri] if uri.startswith("http") else []
    m = re.search(r"/ipfs/([^/?#]+(?:/[^?#]*)?)", uri) or re.match(r"ipfs://(.+)", uri)
    if m:
        urls += [g + m.group(1) for g in GATEWAYS]
    return list(dict.fromkeys(urls))


def _get_json(url: str, timeout: float):
    r = _SESSION.get(url, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    data = r.json()
    if not isinstance(data, dict):
        raise RuntimeError("réponse non JSON")
    return data


def fetch_metadata(uri: str, timeout: float = 6, errors: list | None = None) -> dict | None:
    """Toutes les adresses possibles en parallèle : la première réponse valide gagne."""
    urls = candidate_urls(uri)
    if not urls:
        if errors is not None:
            errors.append("adresse des infos absente")
        return None
    futures = {_POOL.submit(_get_json, u, timeout): u for u in urls}
    pending = set(futures)
    deadline = time.time() + timeout + 1
    while pending and time.time() < deadline:
        done, pending = wait(pending, timeout=max(0.1, deadline - time.time()), return_when=FIRST_COMPLETED)
        for f in done:
            try:
                return f.result()
            except Exception as exc:
                if errors is not None:
                    host = re.sub(r"^https?://([^/]+).*", r"\1", futures[f])
                    errors.append(f"{host} : {str(exc)[:40]}")
    if errors is not None and pending:
        errors.append("délai dépassé")
    return None


def _texts(meta: dict) -> list[str]:
    out = []
    for key in ("twitter", "x", "website", "telegram", "description", "external_url"):
        v = meta.get(key)
        if isinstance(v, str):
            out.append(v)
    for sub in ("extensions", "links", "properties"):
        ext = meta.get(sub)
        if isinstance(ext, dict):
            out += [v for v in ext.values() if isinstance(v, str)]
    return out


def _x_fields(meta: dict) -> list[str]:
    """Le champ « X / Twitter » du token (celui que Terminal lit pour son filtre « Post »)."""
    out = [meta.get(k) for k in ("twitter", "x")]
    for sub in ("extensions", "links", "properties"):
        ext = meta.get(sub)
        if isinstance(ext, dict):
            out += [ext.get(k) for k in ("twitter", "x")]
    return [v for v in out if isinstance(v, str) and v.strip()]


def find_x_links(meta: dict) -> tuple[str, str]:
    """(lien vers un tweet précis, n'importe quel lien X/Twitter) — chaînes vides si absent.
    Le tweet doit être dans le champ X/Twitter du token : un tweet cité dans la description ne compte pas."""
    tweet = anyx = ""
    for text in _x_fields(meta):
        if not tweet:
            m = TWEET_RE.search(text)
            if m:
                tweet = m.group(0)
    for text in _x_fields(meta) + _texts(meta):
        if not anyx:
            m = X_RE.search(text)
            if m:
                anyx = m.group(0)
    if tweet and not anyx:
        anyx = tweet
    return tweet, anyx


def check_socials(mode: str, uri: str, reject_if_unavailable: bool = True,
                  fallback_meta: dict | None = None) -> SocialResult:
    """mode : « tweet » (lien vers un tweet précis) ou « x » (n'importe quel lien X : profil, tweet, communauté)."""
    errors: list = []
    meta = fetch_metadata(uri, errors=errors) if uri else None
    if meta is None and uri:
        time.sleep(2)                                   # seconde tentative (IPFS met parfois un moment)
        meta = fetch_metadata(uri, timeout=8, errors=errors)
    if meta is None and fallback_meta:
        meta = fallback_meta
    if meta is None:
        diag = {"Infos du token": uri or "absentes", "Erreur": " · ".join(dict.fromkeys(errors))[:200] or "inconnue"}
        return SocialResult(not reject_if_unavailable, ["métadonnées du token illisibles"], details=diag)
    tweet, anyx = find_x_links(meta)
    img = image_url(meta)
    if mode == "tweet":
        if tweet:
            return SocialResult(True, [], _full(tweet), "tweet", image=img)
        return SocialResult(False, ["pas de tweet rattaché" + (f" (lien X vers un profil seulement : {_full(anyx)})"
                                                               if anyx else "")])
    if anyx:
        return SocialResult(True, [], _full(anyx), "tweet" if tweet else "x", image=img)
    return SocialResult(False, ["aucun lien X/Twitter"])


def _full(link: str) -> str:
    return link if link.lower().startswith("http") else "https://" + link
