"""Démarrage de l'appli Memebot (Windows, sans console).

1. ouvre la fenêtre sur un écran d'attente ;
2. vérifie et installe les mises à jour ;
3. demande les clés si ce PC n'en a pas ;
4. récupère réglages et données des autres PC ;
5. lance le bot, puis envoie les changements tant qu'il tourne et à la fermeture.

Sans internet ou si GitHub ne répond pas, le bot démarre quand même avec ce qu'il a.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from appli import maj                                                                       # noqa: E402
from appli.commun import (APP, BASE, ETAT, ecrire_cles, ecrire_json, importer_cles_telechargees,  # noqa: E402
                          journal, lire_cles, lire_json)
from appli.sync import ErreurSync, Sync, fusionner                                          # noqa: E402

RELANCER = 75
ANCIEN = Path(os.environ.get("MEMEBOT_ANCIEN") or Path.home() / "Downloads" / "memebot-pumpfun" / "memebot")
ecran = {"etape": "Démarrage…", "erreur": "", "cles": False}


def port_web() -> int:
    try:
        m = re.search(r"(?m)^\s+web_port:\s*(\d+)", (APP / "config.yaml").read_text(encoding="utf-8"))
        return int(m.group(1)) if m else 8787
    except OSError:
        return 8787


def etape(texte: str):
    ecran["etape"] = texte
    journal(texte)


# ---------- écran d'attente ----------
PAGE = (Path(__file__).resolve().parent / "appli" / "attente.html")


class Attente(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _rep(self, code, corps: bytes, genre: str):
        self.send_response(code)
        self.send_header("Content-Type", genre + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def do_GET(self):
        if self.path == "/appli/etat":
            self._rep(200, json.dumps(ecran).encode(), "application/json")
        elif self.path.startswith("/api/"):
            self._rep(503, b"{}", "application/json")
        else:
            self._rep(200, PAGE.read_bytes(), "text/html")

    def do_POST(self):
        origine, hote = self.headers.get("Origin"), self.headers.get("Host", "")
        n = int(self.headers.get("Content-Length") or 0)
        if self.path != "/appli/cles" or (origine and not origine.endswith("//" + hote)) or not 0 < n < 20_000:
            return self._rep(403, b"{}", "application/json")
        try:
            v = json.loads(self.rfile.read(n))
            if not str(v.get("RPC_URL") or "").strip().startswith("https://"):
                raise ValueError("L'adresse Helius doit commencer par https://")
            ecrire_cles(v)
            self._rep(200, b"{}", "application/json")
        except (ValueError, AttributeError) as e:
            self._rep(400, json.dumps({"erreur": str(e)}).encode(), "application/json")


class Serveur(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def servir(port: int) -> Serveur:
    s = Serveur(("127.0.0.1", port), Attente)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


# ---------- fenêtre ----------
class Fenetre:
    """Fenêtre d'appli (Edge ou Chrome sans barre d'adresse). À défaut, le navigateur habituel."""

    def __init__(self, port: int):
        self.url, self.proc, self.debut = f"http://localhost:{port}", None, time.time()

    def ouvrir(self):
        deja = getattr(sys, "_memebot_fenetre", None)              # fenêtre ouverte avant la mise à jour
        if deja:
            self.proc, self.debut = deja
            return
        if os.environ.get("MEMEBOT_SANS_FENETRE"):
            return
        self.debut = time.time()
        for exe in self._navigateurs():
            try:
                self.proc = subprocess.Popen([str(exe), f"--app={self.url}", f"--user-data-dir={BASE / 'fenetre'}",
                                              "--no-first-run", "--no-default-browser-check",
                                              "--disable-background-mode", "--window-size=1400,900"])
                return
            except OSError:
                continue
        webbrowser.open(self.url)

    @staticmethod
    def _navigateurs():
        racines = [os.environ.get(v) for v in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        for sous in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            for r in racines:
                if r and (Path(r) / sous).is_file():
                    yield Path(r) / sous

    def fermee(self) -> bool:
        """Vrai si l'utilisateur a fermé la fenêtre. Un navigateur qui rend la main tout de suite a confié la
        page à un autre processus : on ne peut alors pas savoir, et seul « Quitter » arrête le bot."""
        if self.proc is None or self.proc.poll() is None:
            return False
        if time.time() - self.debut < 15:
            self.proc = None
            return False
        return True


# ---------- le bot ----------
def lancer_bot() -> subprocess.Popen:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    sortie = (ETAT / "bot-sortie.log").open("wb")
    return subprocess.Popen([str(exe), str(APP / "main.py")], cwd=APP, stdin=subprocess.DEVNULL, stdout=sortie,
                            stderr=subprocess.STDOUT, env={**os.environ, "MEMEBOT_APPLI": "1", "PYTHONUTF8": "1"},
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def bot_repond(port: int, delai=2) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=delai) as r:
            return "counters" in json.loads(r.read())
    except (OSError, ValueError):
        return False


def attendre_bot(p: subprocess.Popen, port: int, maxi=120) -> bool:
    fin = time.time() + maxi
    while time.time() < fin and p.poll() is None:
        if bot_repond(port):
            return True
        time.sleep(0.5)
    return False


def arreter_bot(p: subprocess.Popen, port: int):
    if p.poll() is None:
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}"), timeout=5).close()
        except OSError:
            pass
        try:
            p.wait(40)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)


def derniere_erreur() -> str:
    try:
        lignes = (ETAT / "bot-sortie.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()
        return re.sub(r"(api-key=)[\w-]+", r"\1…", "\n".join(lignes[-8:]))
    except OSError:
        return ""


# ---------- étapes ----------
def reprendre_ancien_dossier():
    """Une seule fois : reprend données, réglages et clés de l'ancien dossier « memebot-pumpfun » de ce PC."""
    fiche = ETAT / "import.json"
    if fiche.exists() or not (ANCIEN / "data").is_dir() or ANCIEN.resolve() == APP.resolve():
        return
    etape("Reprise de ton ancien dossier memebot-pumpfun…")
    s = Sync()
    for genre in ("reglages", "donnees"):
        s.sauvegarder(genre)
    contenu = {}
    for p in [ANCIEN / "config.yaml", *(ANCIEN / "profils").glob("*.yaml"), *(ANCIEN / "data").rglob("*")]:
        if p.is_file() and not p.name.endswith((".log", ".tmp")):
            contenu[p.relative_to(ANCIEN).as_posix()] = p.read_bytes()
    fusionner(contenu, garder_local=True)
    if not lire_cles().get("RPC_URL"):
        for nom in (".env", "mes-cles.txt"):
            if (ANCIEN / nom).is_file():
                shutil.copy2(ANCIEN / nom, APP / nom)
    ecrire_json(fiche, {"depuis": str(ANCIEN), "date": time.strftime("%Y-%m-%d %H:%M")})


def mettre_a_jour() -> bool:
    etape("Vérification des mises à jour…")
    try:
        m = maj.disponible()
        if not m:
            return False
        etape(f"Installation de la version {m.get('version')}…")
        maj.installer(m)
        return True
    except Exception as e:                                       # jamais bloquant : on garde la version en place
        journal(f"Mise à jour impossible : {e!r}")
        infos["message"], infos["alerte"] = "Mise à jour impossible cette fois, nouvel essai au prochain lancement.", True
        return False


def demander_cles():
    importer_cles_telechargees()
    if lire_cles().get("RPC_URL"):
        return
    etape("En attente de tes clés…")
    ecran["cles"] = True
    while not lire_cles().get("RPC_URL"):
        importer_cles_telechargees()
        if fenetre.fermee():
            sys.exit(0)
        time.sleep(1)
    ecran["cles"] = False


infos: dict = {"sync": "", "sync_active": None, "sync_erreur": False, "message": "", "alerte": False}
fenetre: Fenetre


def publier():
    ecrire_json(ETAT / "appli.json", infos)


def essai_sync(action, quoi: str) -> bool:
    """Exécute une action de synchro ; une panne est affichée dans l'appli, jamais bloquante."""
    try:
        action()
        infos["sync"], infos["sync_erreur"] = f"Synchronisé à {time.strftime('%H:%M')}", False
        ok = True
    except Exception as e:
        raison = str(e) if isinstance(e, ErreurSync) else "GitHub ne répond pas"
        infos["sync"], infos["sync_erreur"] = f"Synchronisation en échec : {raison}", True
        journal(f"Synchro ({quoi}) : {e!r}")
        ok = False
    publier()
    return ok


def recevoir_tout(s: Sync):
    s.connecter()
    ailleurs = s.ailleurs()
    if ailleurs:
        infos["message"], infos["alerte"] = f"Le bot semble aussi allumé sur {ailleurs} : n'en garde qu'un en marche.", True
    s.recevoir("reglages")
    s.recevoir("donnees")


def principal() -> int:
    global fenetre
    port = port_web()
    fenetre = Fenetre(port)
    if bot_repond(port):                                          # déjà lancé : on montre juste la fenêtre
        fenetre.ouvrir()
        return 0
    try:
        attente = servir(port)
    except OSError:                                               # double-clic pendant le démarrage
        fenetre.ouvrir()
        return 0
    fenetre.ouvrir()
    if os.environ.pop("MEMEBOT_DEJA_MAJ", None) is None and mettre_a_jour():
        attente.shutdown()
        attente.server_close()
        return relancer_apres_maj()                               # repart avec le nouveau code
    reprendre_ancien_dossier()
    demander_cles()

    s = Sync()
    infos["sync_active"] = s.active
    if s.active:
        etape("Récupération de tes réglages et de tes données…")
        essai_sync(lambda: recevoir_tout(s), "réception")
    else:
        infos["sync"] = "Synchronisation entre tes PC : non activée."
    publier()

    port_final = port_web()
    etape("Lancement du bot…")
    attente.shutdown()
    attente.server_close()
    p = lancer_bot()
    if not attendre_bot(p, port_final):
        if p.poll() is None:
            p.kill()
            p.wait(10)
        if maj.a_confirmer() and maj.refuser():
            return relancer_apres_maj()
        return montrer_erreur(port)
    maj.confirmer()
    journal("Bot démarré")

    if s.active and not infos["sync_erreur"]:
        essai_sync(lambda: s.signaler(True), "signal")
    suivre(p, s, port_final)
    return 0


def suivre(p: subprocess.Popen, s: Sync, port: int):
    """Tant que le bot tourne : réglages envoyés dans la minute, données toutes les 30 min, fin à la fermeture."""
    t_regl = t_donn = t_signe = time.time()
    while p.poll() is None and not fenetre.fermee():
        time.sleep(1)
        t = time.time()
        if not s.active:
            continue
        if t - t_regl > PERIODE_REGLAGES:
            t_regl = t
            if s.modifie("reglages"):
                essai_sync(lambda: envoyer(s, "reglages"), "réglages")
        if t - t_donn > PERIODE_DONNEES:
            t_donn = t
            if s.modifie("donnees"):
                essai_sync(lambda: envoyer(s, "donnees"), "données")
        if t - t_signe > 20 * 60 and s.release is not None:
            t_signe = t
            essai_sync(lambda: s.signaler(True), "signal")
    arreter_bot(p, port)
    if s.active:
        for genre in ("reglages", "donnees"):
            if s.modifie(genre):
                essai_sync(lambda: envoyer(s, genre, arrete=True), genre)
        if s.release is not None:
            essai_sync(lambda: s.signaler(False), "signal")
    journal("Memebot fermé")


PERIODE_REGLAGES = float(os.environ.get("MEMEBOT_T_REGLAGES") or 60)
PERIODE_DONNEES = float(os.environ.get("MEMEBOT_T_DONNEES") or 1800)


def envoyer(s: Sync, genre: str, arrete=False):
    if s.release is None:                                         # pas d'internet au lancement : on se connecte maintenant
        s.connecter()
    if s.en_retard(genre):                                        # un autre PC a envoyé depuis : ne rien écraser
        if not arrete:
            raise ErreurSync("un autre PC a envoyé des changements, ils seront réunis à la fermeture")
        s.recevoir(genre)
    s.envoyer(genre)


def montrer_erreur(port: int) -> int:
    ecran.update(etape="Le bot n'a pas démarré", erreur=derniere_erreur() or "Voir le dossier etat, fichier bot-sortie.log.")
    journal("Le bot n'a pas démarré")
    servir(port)
    fin = time.time() + 600
    while time.time() < fin and not fenetre.fermee():
        time.sleep(1)
    return 1


def relancer_apres_maj() -> int:
    """memebot.pyw relit demarrage.py quand il reçoit ce code : c'est le code en place qui continue."""
    sys._memebot_fenetre = (fenetre.proc, fenetre.debut)
    os.environ["MEMEBOT_DEJA_MAJ"] = "1"
    return RELANCER


if __name__ == "__main__":
    try:
        code = principal()
    except SystemExit:
        raise
    except BaseException:
        journal(traceback.format_exc())
        raise
    sys.exit(code)
