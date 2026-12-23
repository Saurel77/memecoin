"""Chemins, clés et petits outils partagés par le démarrage, les mises à jour et la synchronisation.

Bibliothèque standard uniquement : ces fichiers tournent avant que les dépendances du bot soient chargées.

    BASE\\                 dossier d'installation (%LOCALAPPDATA%\\Programs\\Memebot)
    BASE\\app\\             code du bot + config.yaml, profils\\, data\\, mes-cles.txt
    BASE\\etat\\            état de l'appli (dernière synchro, mise à jour en cours…)
    BASE\\precedent\\       code de la version d'avant (retour en arrière)
    BASE\\sauvegardes\\     copies faites avant qu'une synchro ne remplace quelque chose
"""
from __future__ import annotations

import json
import os
import ssl
import time
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
BASE = Path(os.environ.get("MEMEBOT_BASE") or APP.parent)
ETAT = BASE / "etat"

# Jamais remplacés par une mise à jour du code.
PROTEGES = {"config.yaml", "profils", "data", "mes-cles.txt", ".env"}

CLES = ("RPC_URL", "JUPITER_API_KEY", "PUMPPORTAL_API_KEY", "MEMEBOT_SYNC_TOKEN")
FICHIER_CLES = APP / "mes-cles.txt"
MODELE_CLES = APP / "mes-cles.modele.txt"


def journal(msg: str):
    ETAT.mkdir(parents=True, exist_ok=True)
    f = ETAT / "appli.log"
    try:
        if f.exists() and f.stat().st_size > 1_000_000:
            f.replace(ETAT / "appli.ancien.log")
        with f.open("a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def contexte_ssl() -> ssl.SSLContext:
    """Certificats de Windows + ceux livrés avec l'appli (lib/certifi). Windows ne télécharge certains certificats
    qu'à la demande de ses propres programmes : sur un PC neuf, Python seul ne reconnaît pas GitHub."""
    ctx = ssl.create_default_context()
    livres = APP / "lib" / "certifi" / "cacert.pem"
    if livres.is_file():
        ctx.load_verify_locations(cafile=str(livres))
    return ctx


def lire_json(p: Path, defaut=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if defaut is None else defaut


def ecrire_json(p: Path, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def depot() -> dict:
    """Où sont publiés le code et les données : écrit par la fabrication automatique (appli/depot.json)."""
    return lire_json(APP / "appli" / "depot.json")


# ---------- clés (elles ne quittent jamais ce PC) ----------
def _valeurs(texte: str) -> dict:
    out = {}
    for ligne in texte.lstrip("\ufeff").splitlines():
        ligne = ligne.strip()
        if ligne and not ligne.startswith("#") and "=" in ligne:
            k, _, v = ligne.partition("=")
            v = v.strip().strip('"').strip("'")
            if v:
                out[k.strip()] = v
    return out


def lire_cles(p: Path | None = None) -> dict:
    out = {}
    for f in ([p] if p else [APP / ".env", FICHIER_CLES]):
        try:
            out.update(_valeurs(f.read_text(encoding="utf-8")))
        except OSError:
            pass
    return out


def ecrire_cles(valeurs: dict) -> list[str]:
    """Range des clés dans mes-cles.txt sans toucher aux autres lignes. Seuls les noms de CLES sont acceptés :
    la clé privée du portefeuille et la confirmation du mode réel ne passent jamais par ici."""
    propres = {}
    for k in CLES:
        v = str(valeurs.get(k) or "").strip()
        if v and not any(c in v for c in "\r\n"):
            propres[k] = v
    if not propres:
        return []
    src = FICHIER_CLES if FICHIER_CLES.exists() else MODELE_CLES
    lignes = src.read_text(encoding="utf-8").splitlines() if src.exists() else []
    for k, v in propres.items():
        for i, l in enumerate(lignes):
            if l.strip().startswith(k + "="):
                lignes[i] = f"{k}={v}"
                break
        else:
            lignes.append(f"{k}={v}")
    tmp = FICHIER_CLES.with_name("mes-cles.tmp")
    tmp.write_text("\n".join(lignes) + "\n", encoding="utf-8")
    os.replace(tmp, FICHIER_CLES)
    return sorted(propres)


def dossier_telechargements() -> Path:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            v, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
            p = Path(os.path.expandvars(v))
            if p.is_dir():
                return p
    except (ImportError, OSError):
        pass
    return Path.home() / "Downloads"


def importer_cles_telechargees() -> list[str]:
    """Range memebot-cles*.txt (téléchargé depuis la page privée « Mes clés ») puis supprime le fichier."""
    try:
        trouves = sorted(dossier_telechargements().glob("memebot-cles*.txt"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    if not trouves:
        return []
    noms = ecrire_cles(lire_cles(trouves[0]))
    if noms:                         # rien d'utile dedans : on ne supprime pas
        for f in trouves:
            try:
                f.unlink()
            except OSError:
                pass
        journal("Clés importées : " + ", ".join(noms))
    return noms
