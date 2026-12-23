"""Synchronisation des réglages et des données entre les PC, dans un dépôt GitHub PRIVÉ.

Deux paquets, déposés comme fichiers d'une « release » nommée sync (les anciens sont effacés, le dépôt ne grossit pas) :
- reglages_… : config.yaml et profils\\          envoyé dans la minute après un changement
- donnees_…  : data\\ (trades, solde simulé, apprentissage)   envoyé toutes les 30 min et à la fermeture

Garanties :
- aucune clé n'est envoyée (mes-cles.txt et .env sont exclus, et chaque fichier est contrôlé avant l'envoi) ;
- refus d'envoyer si le dépôt n'est pas privé ;
- une copie locale est gardée dans sauvegardes\\ avant tout remplacement ;
- le mode réel / simulation ne se transmet jamais d'un PC à l'autre.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .commun import APP, BASE, ETAT, contexte_ssl, depot, ecrire_json, journal, lire_cles, lire_json

FICHE = ETAT / "sync.json"
SAUVEGARDES = BASE / "sauvegardes"
GARDER = 6
EXCLUS = re.compile(r"(^credits|\.log$|\.tmp$|\.bak$|^mes-cles|^\.env|cles.*\.txt$)", re.I)
LIGNES = (".jsonl", ".csv")
MODE = re.compile(rb"(?m)^(\s+mode:\s*)(paper|live)\b")


class ErreurSync(Exception):
    pass


class _SansJeton(urllib.request.HTTPRedirectHandler):
    """GitHub redirige les téléchargements vers un autre serveur : le jeton ne doit pas suivre."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            new.headers.pop("Authorization", None)
            new.unredirected_hdrs.pop("Authorization", None)
        return new


class Sync:
    def __init__(self):
        self.jeton = lire_cles().get("MEMEBOT_SYNC_TOKEN")
        self.depot = depot().get("donnees")
        self.api = (os.environ.get("MEMEBOT_API") or "https://api.github.com").rstrip("/")
        self.ouvrir = urllib.request.build_opener(_SansJeton(), urllib.request.HTTPSHandler(context=contexte_ssl())).open
        self.release: dict | None = None
        f = lire_json(FICHE)
        if not f.get("pc"):
            nom = re.sub(r"[^A-Za-z0-9-]", "-", socket.gethostname())[:20] or "PC"
            f["pc"] = f"{nom}-{uuid.uuid4().hex[:4]}"
            ecrire_json(FICHE, f)
        self.pc = f["pc"]

    @property
    def active(self) -> bool:
        return bool(self.jeton and self.depot)

    # ---------- GitHub ----------
    def _req(self, methode: str, url: str, corps=None, accept="application/vnd.github+json", delai=30):
        if not url.startswith("http"):
            url = f"{self.api}/repos/{self.depot}{url}"
        h = {"Authorization": f"Bearer {self.jeton}", "Accept": accept, "User-Agent": "Memebot",
             "X-GitHub-Api-Version": "2022-11-28"}
        data = corps
        if isinstance(corps, (dict, list)):
            data = json.dumps(corps).encode()
            h["Content-Type"] = "application/json"
        elif corps is not None:
            h["Content-Type"] = "application/octet-stream"
        try:
            with self.ouvrir(urllib.request.Request(url, data=data, headers=h, method=methode), timeout=delai) as r:
                rep = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise ErreurSync("jeton GitHub refusé ou expiré") from None
            if e.code in (403, 404) and methode == "GET" and url.endswith("/repos/" + str(self.depot)):
                raise ErreurSync(f"dépôt {self.depot} introuvable avec ce jeton") from None
            raise
        return rep if accept.endswith("octet-stream") else (json.loads(rep) if rep else None)

    def connecter(self):
        try:
            infos = self._req("GET", "")
        except ErreurSync:
            autre = depot().get("donnees_autre")            # second nom possible du dépôt des données
            if not autre or autre == self.depot:
                raise
            premier, self.depot = self.depot, autre
            try:
                infos = self._req("GET", "")
            except ErreurSync:
                self.depot = premier
                raise
        if infos.get("private") is not True:
            raise ErreurSync("le dépôt des données est public : synchronisation refusée")
        try:
            self.release = self._req("GET", "/releases/tags/sync")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            if not infos.get("size"):               # dépôt vide : une release a besoin d'un premier fichier
                try:
                    self._req("PUT", "/contents/LISEZ-MOI.md", {
                        "message": "Dépôt de synchronisation de Memebot",
                        "content": "RG9ubsOpZXMgc3luY2hyb25pc8OpZXMgZGUgTWVtZWJvdC4gTmUgcmllbiBtb2RpZmllciBpY2kuCg=="})
                except urllib.error.HTTPError as e2:
                    if e2.code not in (409, 422):   # déjà présent
                        raise
            self.release = self._req("POST", "/releases", {"tag_name": "sync", "name": "Synchronisation Memebot"})

    def _paquets(self, debut: str) -> list[dict]:
        """Paquets de ce type, du plus récent au plus ancien."""
        out, page = [], 1
        while True:
            lot = self._req("GET", f"/releases/{self.release['id']}/assets?per_page=100&page={page}")
            out += lot
            if len(lot) < 100:
                break
            page += 1
        return sorted((a for a in out if a["name"].startswith(debut) and a.get("state", "uploaded") == "uploaded"),
                      key=lambda a: a["id"], reverse=True)

    def _deposer(self, nom: str, data: bytes) -> dict:
        url = self.release["upload_url"].split("{")[0] + "?name=" + urllib.parse.quote(nom)
        return self._req("POST", url, data, delai=300)

    # ---------- contenu local ----------
    @staticmethod
    def _fichiers(genre: str) -> dict[str, Path]:
        if genre == "reglages":
            fs = [APP / "config.yaml", *sorted((APP / "profils").glob("*.yaml"))]
        else:
            fs = sorted(p for p in (APP / "data").rglob("*") if p.is_file())
        return {p.relative_to(APP).as_posix(): p for p in fs if p.is_file() and not EXCLUS.search(p.name)}

    def _empreinte(self, genre: str) -> str:
        h = hashlib.sha256()
        for nom, p in self._fichiers(genre).items():
            if genre == "reglages":
                h.update(nom.encode() + MODE.sub(rb"\1-", p.read_bytes()))
            else:
                st = p.stat()
                h.update(f"{nom}|{st.st_size}|{st.st_mtime_ns}".encode())
        return h.hexdigest()

    def _zip(self, genre: str) -> bytes:
        secrets = [v.encode() for k, v in lire_cles().items() if len(v) >= 12 and k != "LIVE_TRADING_CONFIRM"]
        m = [re.search(rb"api-key=([\w-]{12,})", s) for s in secrets]
        secrets += [x.group(1) for x in m if x]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for nom, p in self._fichiers(genre).items():
                data = p.read_bytes()
                if any(s in data for s in secrets):
                    raise ErreurSync(f"une clé se trouve dans {nom} : envoi annulé")
                if nom.endswith(LIGNES) and data and not data.endswith(b"\n"):
                    data = data[:data.rfind(b"\n") + 1]     # ligne en cours d'écriture par le bot
                z.writestr(nom, data)
        return buf.getvalue()

    def modifie(self, genre: str) -> bool:
        return self._empreinte(genre) != lire_json(FICHE).get("empreinte_" + genre)

    def _noter(self, genre: str, ident, empreinte: str):
        f = lire_json(FICHE)
        f["vu_" + genre], f["empreinte_" + genre] = ident, empreinte
        f["date_" + genre] = time.time()
        ecrire_json(FICHE, f)

    # ---------- envoyer / recevoir ----------
    def envoyer(self, genre: str):
        if not self._fichiers(genre):
            return
        emp = self._empreinte(genre)                        # avant la lecture : un changement pendant l'envoi repartira
        data = self._zip(genre)
        t = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        a = self._deposer(f"{genre}_{t}_{self.pc}_{uuid.uuid4().hex[:4]}.zip", data)
        self._noter(genre, a["id"], emp)
        journal(f"Synchro : {genre} envoyé ({len(data) / 1e6:.1f} Mo)")
        for vieux in self._paquets(genre + "_")[GARDER:]:
            self._req("DELETE", f"/releases/assets/{vieux['id']}")

    def en_retard(self, genre: str) -> bool:
        """Vrai si un autre PC a déposé un paquet que ce PC n'a pas encore reçu."""
        paquets = self._paquets(genre + "_")
        return bool(paquets) and paquets[0]["id"] != lire_json(FICHE).get("vu_" + genre)

    def recevoir(self, genre: str) -> bool:
        """Applique le dernier paquet s'il vient d'un autre PC. Vrai si quelque chose a changé ici."""
        paquets = self._paquets(genre + "_")
        if not paquets or paquets[0]["id"] == lire_json(FICHE).get("vu_" + genre):
            return False
        data = self._req("GET", f"/releases/assets/{paquets[0]['id']}", accept="application/octet-stream", delai=300)
        self._appliquer(genre, data, fusion=self.modifie(genre))
        self._noter(genre, paquets[0]["id"], "" if self._fusionne else self._empreinte(genre))
        journal(f"Synchro : {genre} reçu ({paquets[0]['name']}{', fusionné' if self._fusionne else ''})")
        return True

    def _appliquer(self, genre: str, data: bytes, fusion: bool):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            contenu = {}
            for nom in z.namelist():
                p = PurePosixPath(nom)
                permis = nom == "config.yaml" or (len(p.parts) == 2 and p.parts[0] == "profils" and p.suffix == ".yaml") \
                    if genre == "reglages" else p.parts[:1] == ("data",) and len(p.parts) > 1
                if not permis or ".." in p.parts or "\\" in nom or ":" in nom or EXCLUS.search(p.name):
                    raise ErreurSync(f"fichier inattendu dans la synchronisation : {nom}")
                contenu[nom] = z.read(nom)
        self.sauvegarder(genre)
        self._fusionne = fusionner(contenu, garder_local=fusion)

    def sauvegarder(self, genre: str):
        fichiers = self._fichiers(genre)
        if not fichiers:
            return
        SAUVEGARDES.mkdir(parents=True, exist_ok=True)
        dest = SAUVEGARDES / f"{genre}-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for nom, p in fichiers.items():
                z.write(p, nom)
        for vieux in sorted(SAUVEGARDES.glob(f"{genre}-*.zip"))[:-5]:
            vieux.unlink(missing_ok=True)

    # ---------- « le bot tourne déjà ailleurs » ----------
    def ailleurs(self) -> str | None:
        """Nom d'un autre PC où le bot semble allumé (signe de vie de moins de 45 min)."""
        for a in self._paquets("actif_"):
            pc = a["name"][len("actif_"):].rsplit(".", 1)[0]
            age = time.time() - datetime.fromisoformat(a["created_at"].replace("Z", "+00:00")).timestamp()
            if pc != self.pc and age < 45 * 60:
                return pc.rsplit("-", 1)[0]
        return None

    def signaler(self, allume: bool):
        for a in self._paquets(f"actif_{self.pc}."):
            self._req("DELETE", f"/releases/assets/{a['id']}")
        if allume:
            self._deposer(f"actif_{self.pc}.txt", b"allume\n")


DATE = re.compile(rb'"date":\s*"([^"]+)"')


def _par_date(nom: str, lignes: list[bytes]) -> list[bytes]:
    """Remet les lignes de deux PC dans l'ordre du temps (tri stable ; inchangé si une ligne n'a pas de date)."""
    if nom.endswith(".csv"):
        return lignes[:1] + sorted(lignes[1:], key=lambda l: l[:19])
    dates = [DATE.search(l) for l in lignes]
    if not all(dates):
        return lignes
    return [l for _, l in sorted(zip((d.group(1) for d in dates), lignes), key=lambda x: x[0])]


def fusionner(contenu: dict[str, bytes], garder_local: bool) -> bool:
    """Écrit les fichiers reçus. Avec garder_local, les lignes présentes seulement ici sont conservées
    (historiques .jsonl et .csv) ; les autres fichiers prennent la version reçue. Vrai s'il reste du local à renvoyer."""
    reste = False
    for nom, recu in contenu.items():
        p = APP / nom
        local = p.read_bytes() if p.is_file() else b""
        if nom == "config.yaml" and local:                  # le mode réel / simulation reste propre à chaque PC
            m = MODE.search(local)
            if m:
                recu = MODE.sub(lambda x: x.group(1) + m.group(2), recu, count=1)
        elif nom == "config.yaml":
            recu = MODE.sub(rb"\1paper", recu, count=1)
        if garder_local and nom.endswith(LIGNES) and local:
            lignes = recu.splitlines()
            vues = {l.strip() for l in lignes}
            plus = [l for l in local.splitlines() if l.strip() and l.strip() not in vues]
            if nom.endswith(".csv"):
                plus = [l for l in plus if re.match(rb"\d{4}-", l)]         # pas une seconde ligne d'en-tête
            if plus:
                reste = True
                recu = b"\n".join(_par_date(nom, lignes + plus)) + b"\n"
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(recu)
        os.replace(tmp, p)
    return reste
