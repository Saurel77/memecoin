"""Mises à jour automatiques du code.

À chaque lancement : lit manifest.json de la dernière version publiée, compare le numéro, télécharge le zip,
contrôle son empreinte et son contenu, puis échange le code. Réglages, profils, clés et données ne sont jamais
touchés. L'ancienne version reste dans precedent\\ : si la nouvelle ne démarre pas, elle est remise.
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from .commun import APP, BASE, ETAT, PROTEGES, contexte_ssl, depot, ecrire_json, journal, lire_json

PRECEDENT = BASE / "precedent"
ECHANGE = ETAT / "echange.json"       # présent seulement pendant un échange (repris par memebot.pyw si coupure)
FICHE = ETAT / "maj.json"
TAILLE_MAX = 80_000_000


def _url(nom: str) -> str:
    base = os.environ.get("MEMEBOT_MAJ_URL") or f"https://github.com/{depot().get('depot')}/releases/latest/download"
    return f"{base}/{nom}"


def _lire(url: str, delai: float, maxi: int) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Memebot", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=delai, context=contexte_ssl()) as r:
        data = r.read(maxi + 1)
    if len(data) > maxi:
        raise ValueError("fichier trop gros")
    return data


def disponible() -> dict | None:
    """Manifeste de la version publiée si elle est plus récente que celle installée, sinon None."""
    import json
    if not depot().get("depot") and not os.environ.get("MEMEBOT_MAJ_URL"):
        return None
    m = json.loads(_lire(_url("manifest.json"), 6, 100_000))
    n = int(m["numero"])
    if n <= int(depot().get("numero") or 0) or n == lire_json(FICHE).get("refusee"):
        return None
    return m


def _extraire(data: bytes, dest: Path):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            p = PurePosixPath(info.filename)
            if p.is_absolute() or ".." in p.parts or "\\" in info.filename or ":" in info.filename:
                raise ValueError(f"chemin refusé : {info.filename}")
            if p.parts and p.parts[0].lower() in PROTEGES:
                raise ValueError(f"la mise à jour toucherait à {p.parts[0]}")
        z.extractall(dest)
    for f in ("main.py", "demarrage.py", "VERSION", "bot/engine.py", "appli/maj.py", "appli/depot.json"):
        if not (dest / f).is_file():
            raise ValueError(f"fichier manquant : {f}")
    for f in dest.rglob("*.py"):
        if "lib" not in f.relative_to(dest).parts[:1]:
            compile(f.read_bytes(), str(f), "exec")


def installer(m: dict):
    """Télécharge, contrôle puis installe la version décrite par le manifeste."""
    data = _lire(_url("memebot-app.zip"), 60, TAILLE_MAX)
    if hashlib.sha256(data).hexdigest() != m["sha256"]:
        raise ValueError("empreinte du fichier incorrecte")
    neuf = BASE / "maj-en-cours"
    shutil.rmtree(neuf, ignore_errors=True)
    try:
        _extraire(data, neuf)
        if int(lire_json(neuf / "appli" / "depot.json").get("numero") or 0) != int(m["numero"]):
            raise ValueError("le numéro de version ne correspond pas")
        _echanger(neuf)
    finally:
        shutil.rmtree(neuf, ignore_errors=True)
    ecrire_json(FICHE, {**lire_json(FICHE), "a_confirmer": int(m["numero"]), "version": m.get("version")})
    journal(f"Mise à jour installée : {m.get('version')} (n° {m['numero']})")


def _echanger(neuf: Path):
    noms = {p.name for p in neuf.iterdir()}
    anciens = set(depot().get("fichiers") or [])        # fichiers de code de la version en place
    a_deplacer = sorted(n for n in noms | anciens if n not in PROTEGES and (APP / n).exists())
    shutil.rmtree(PRECEDENT, ignore_errors=True)
    PRECEDENT.mkdir(parents=True)
    ecrire_json(ECHANGE, {"anciens": a_deplacer, "nouveaux": sorted(noms)})
    try:
        for n in a_deplacer:
            os.replace(APP / n, PRECEDENT / n)
        for n in sorted(noms):
            os.replace(neuf / n, APP / n)
    except OSError:
        restaurer()
        raise
    ECHANGE.unlink()
    ecrire_json(ETAT / "precedent.json", {"anciens": a_deplacer, "nouveaux": sorted(noms)})


def restaurer() -> bool:
    """Remet la version d'avant. Sert aussi après une coupure en plein échange."""
    plan = lire_json(ECHANGE) or lire_json(ETAT / "precedent.json")
    if not plan:
        return False
    for n in plan["nouveaux"]:
        if n in PROTEGES or ((PRECEDENT / n).exists() is False and n in plan["anciens"]):
            continue                                    # pas encore déplacé : c'est toujours l'ancien fichier
        _supprimer(APP / n)
    for n in plan["anciens"]:
        if (PRECEDENT / n).exists():
            _supprimer(APP / n)
            os.replace(PRECEDENT / n, APP / n)
    for f in (ECHANGE, ETAT / "precedent.json"):
        f.unlink(missing_ok=True)
    return True


def _supprimer(p: Path):
    if p.is_dir():
        shutil.rmtree(p)
    elif p.exists():
        p.unlink()


def confirmer():
    """La nouvelle version a démarré : on la garde."""
    f = lire_json(FICHE)
    if f.pop("a_confirmer", None):
        ecrire_json(FICHE, f)


def a_confirmer() -> int | None:
    return lire_json(FICHE).get("a_confirmer")


def refuser():
    """La nouvelle version ne démarre pas : retour à l'ancienne, et on ne la réessaie plus."""
    f = lire_json(FICHE)
    n = f.pop("a_confirmer", None)
    f["refusee"] = n
    ok = restaurer()
    ecrire_json(FICHE, f)
    journal(f"Version n° {n} refusée (ne démarre pas), retour à la précédente : {ok}")
    return ok
