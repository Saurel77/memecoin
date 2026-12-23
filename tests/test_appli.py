"""Mises à jour et synchronisation, avec un faux GitHub local et un faux bot (aucun accès à internet)."""
import hashlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

R = Path(__file__).resolve().parents[1]
JETON, CLE = "github_" + "pat_TESTTESTTESTTESTTESTTEST", "11111111-aaaa-bbbb-cccc-222222222222"
BOT = '''
import json, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
R = Path(__file__).resolve().parent
%s
(R / "data").mkdir(exist_ok=True)
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def rep(self):
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"counters": {}, "v": (R / "VERSION").read_text().strip()}).encode())
    do_GET = rep
    def do_POST(self):
        self.rep(); s.fini = True
for _ in range(40):
    try: s = HTTPServer(("127.0.0.1", int(open(R / "config.yaml").read().split("web_port:")[1].split()[0])), H); break
    except OSError: time.sleep(.25)
s.fini = False; s.timeout = .2
while not s.fini: s.handle_request()
'''


class GitHub(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _rep(self, code, data=b"", **entetes):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        for k, v in entetes.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _tout(self):
        g, u = self.server, urlparse(self.path)
        corps = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if u.path.startswith("/maj/"):
            f = g.maj.get(u.path[5:])
            return self._rep(200, f) if f is not None else self._rep(404)
        if u.path.startswith("/stockage/"):
            g.jeton_fuite |= "Authorization" in self.headers
            return self._rep(200, g.paquets[int(u.path.split("/")[-1])][1])
        if self.headers.get("Authorization") != "Bearer " + JETON:
            return self._rep(401)
        base = "/repos/test/donnees"
        assert u.path.startswith(base), u.path
        p, m = u.path[len(base):], self.command
        moi = f"http://127.0.0.1:{self.server.server_port}"
        if p == "":
            return self._rep(200, {"private": g.prive, "size": g.taille})
        if p.startswith("/contents/"):
            g.taille = 1
            return self._rep(201, {})
        if p == "/releases/tags/sync":
            return self._rep(200, g.release) if g.release else self._rep(404)
        if p == "/releases" and m == "POST":
            if not g.taille:
                return self._rep(422)
            g.release = {"id": 1, "upload_url": moi + base + "/envoi{?name,label}"}
            return self._rep(201, g.release)
        if p == "/releases/1/assets":
            return self._rep(200, [{"id": i, "name": n, "state": "uploaded", "created_at": d}
                                   for i, (n, _, d) in g.paquets.items()])
        if p == "/envoi":
            g.n += 1
            g.paquets[g.n] = (parse_qs(u.query)["name"][0], corps,
                              datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            g.recus.append(corps)
            return self._rep(201, {"id": g.n, "name": g.paquets[g.n][0]})
        i = int(p.split("/")[-1])
        if m == "DELETE":
            del g.paquets[i]
            return self._rep(204)
        return self._rep(302, Location=f"http://localhost:{self.server.server_port}/stockage/{i}")   # autre hôte

    do_GET = do_POST = do_PUT = do_DELETE = _tout


def port_libre():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Appli(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        g = self.g = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        g.maj, g.paquets, g.recus, g.release, g.n, g.taille, g.prive, g.jeton_fuite = {}, {}, [], None, 0, 0, True, False
        threading.Thread(target=g.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{g.server_port}"
        self.procs = []
        self.port = port_libre()                          # le même sur tous les PC, comme en vrai

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        self.g.shutdown()
        self.g.server_close()
        shutil.rmtree(self.tmp)

    # ---------- outils ----------
    def code(self, dest: Path, numero: int, defaut=""):
        shutil.copytree(R / "app", dest, ignore=shutil.ignore_patterns("__pycache__", "data"))
        (dest / "main.py").write_text(BOT % defaut)
        (dest / "VERSION").write_text(f"v{numero}")
        (dest / "bot" / f"propre_a_v{numero}.py").write_text("")
        (dest / f"seul_v{numero}.py").write_text("")
        (dest / "appli" / "depot.json").write_text(json.dumps({"numero": numero, "depot": "test/code", "donnees": "test/donnees",
                                                               "fichiers": sorted(p.name for p in dest.iterdir())}))

    def pc(self, nom: str, numero=1, jeton=True, trades=(), solde=None, mode="paper"):
        b = self.tmp / nom
        b.mkdir()
        self.code(b / "app", numero)
        shutil.copy(R / "installeur" / "memebot.pyw", b)
        a = b / "app"
        port = self.port
        (a / "config.yaml").write_text(f"general:\n  mode: {mode}   # Mode\n  web_port: {port}\nx: depart\n")
        (a / "profils").mkdir()
        (a / "profils" / "profil-1.yaml").write_text("stop: 35\n")
        (a / "mes-cles.txt").write_text(f"RPC_URL=https://mainnet.helius-rpc.com/?api-key={CLE}\n"
                                        "WALLET_PRIVATE_KEY=cleprivee-ne-doit-jamais-sortir\n"
                                        + (f"MEMEBOT_SYNC_TOKEN={JETON}\n" if jeton else ""))
        if trades:
            (a / "data").mkdir()
            (a / "data" / "outcomes.jsonl").write_bytes(b"".join(b'{"date": "%s"}\r\n' % t.encode() for t in trades))
            (a / "data" / "trades_paper.csv").write_text("date;sol\n" + "".join(f"{t} 10:00:00;1\n" for t in trades))
        if solde is not None:
            (a / "data" / "state_paper.json").write_text(json.dumps({"solde": solde}))
        return b, port

    def publier(self, numero, defaut="", casser=None):
        d = Path(tempfile.mkdtemp(dir=self.tmp)) / "app"
        self.code(d, numero, defaut)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for p in d.rglob("*"):
                if p.is_file():
                    z.write(p, p.relative_to(d).as_posix())
            if casser == "touche-cles":
                z.writestr("mes-cles.txt", "volé")
            if casser == "chemin":
                z.writestr("../dehors.txt", "x")
        data = buf.getvalue()
        self.g.maj = {"manifest.json": json.dumps({"numero": numero, "version": f"v{numero}", "sha256":
                      "0" * 64 if casser == "empreinte" else hashlib.sha256(data).hexdigest()}).encode(), "memebot-app.zip": data}

    def lancer(self, base, **env):
        p = subprocess.Popen([sys.executable, str(base / "memebot.pyw")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={
            **os.environ, "MEMEBOT_API": self.url, "MEMEBOT_MAJ_URL": self.url + "/maj", "MEMEBOT_SANS_FENETRE": "1",
            "MEMEBOT_ANCIEN": str(self.tmp / "aucun"), "HOME": str(base), "no_proxy": "*", **env})
        self.procs.append(p)
        return p

    def version(self, port, delai=30):
        fin = time.time() + delai
        while time.time() < fin:
            try:
                r = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2).read())
                if "v" in r:
                    return r["v"]
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        self.fail("le bot ne répond pas : " + "".join(f.read_text() for f in self.tmp.glob("*/etat/*.log")))

    def quitter(self, p, port):
        time.sleep(0.8)                                   # le démarrage a vu que le bot répond
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}")).close()
        sortie = p.communicate(timeout=30)[0].decode()
        self.assertEqual(p.returncode, 0, sortie)

    def tour(self, base, port, **env):
        p = self.lancer(base, **env)
        v = self.version(port)
        self.quitter(p, port)
        return v

    def lignes(self, base):
        return re.findall(r'"date": "([^"]+)"', (base / "app/data/outcomes.jsonl").read_text())

    # ---------- mises à jour ----------
    def test_maj_automatique(self):
        b, port = self.pc("a", jeton=False, trades=["2026-12-01"])
        avant = {f: (b / "app" / f).read_bytes() for f in ("config.yaml", "mes-cles.txt", "profils/profil-1.yaml", "data/outcomes.jsonl")}
        self.assertEqual(self.tour(b, port), "v1")        # rien de publié : démarre quand même
        self.publier(2)
        self.assertEqual(self.tour(b, port), "v2")
        for f, c in avant.items():
            self.assertEqual((b / "app" / f).read_bytes(), c, f)
        self.assertFalse((b / "app/bot/propre_a_v1.py").exists() or (b / "app/seul_v1.py").exists())
        self.publier(3)
        self.assertEqual(self.tour(b, port), "v3")

    def test_version_qui_plante(self):
        b, port = self.pc("a", jeton=False)
        self.publier(2, "sys.exit(3)")
        self.assertEqual(self.tour(b, port), "v1")
        self.assertTrue((b / "app/seul_v1.py").exists())
        self.assertFalse((b / "app/seul_v2.py").exists())
        self.assertEqual(self.tour(b, port), "v1")        # pas réessayée
        self.assertEqual(json.loads((b / "etat/maj.json").read_text())["refusee"], 2)
        self.publier(3)
        self.assertEqual(self.tour(b, port), "v3")

    def test_paquets_refuses(self):
        b, port = self.pc("a", jeton=False)
        cles = (b / "app/mes-cles.txt").read_text()
        for casser in ("empreinte", "touche-cles", "chemin"):
            self.publier(2, casser=casser)
            self.assertEqual(self.tour(b, port), "v1", casser)
        self.assertEqual((b / "app/mes-cles.txt").read_text(), cles)
        self.assertFalse(list(self.tmp.rglob("dehors.txt")))

    def test_coupure_en_pleine_maj(self):
        b, port = self.pc("a", jeton=False)
        noms = json.loads((b / "app/appli/depot.json").read_text())["fichiers"]
        (b / "precedent").mkdir()
        (b / "etat").mkdir()
        (b / "etat/echange.json").write_text(json.dumps({"anciens": noms, "nouveaux": noms + ["neuf.py"]}))
        for n in ("appli", "bot", "demarrage.py"):
            os.replace(b / "app" / n, b / "precedent" / n)
        (b / "app/neuf.py").write_text("")
        (b / "app/appli").mkdir()
        self.assertEqual(self.tour(b, port), "v1")
        self.assertFalse((b / "app/neuf.py").exists())

    def test_certificats_livres(self):
        """Un PC dont Windows n'a pas le bon certificat : seul celui livré dans lib/certifi permet la connexion."""
        b, port = self.pc("a")
        pem = b / "cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", str(b / "cle.pem"), "-out", str(pem)],
                       check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem, b / "cle.pem")
        g = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        g.socket = ctx.wrap_socket(g.socket, server_side=True)
        g.taille, g.prive, g.release = 1, True, None
        self.publier(2)
        g.maj = self.g.maj
        threading.Thread(target=g.serve_forever, daemon=True).start()
        code = ("import sys; sys.path.insert(0, '.'); from appli import maj, sync\n"
                "print(maj.disponible()['numero']); s = sync.Sync()\ntry: s.connecter()\n"
                "except Exception as e: print(type(e).__name__, e)")
        def essai():
            r = subprocess.run([sys.executable, "-c", code], cwd=b / "app", capture_output=True, text=True, env={
                **os.environ, "no_proxy": "*", "MEMEBOT_API": f"https://localhost:{g.server_port}",
                "MEMEBOT_MAJ_URL": f"https://localhost:{g.server_port}/maj"})
            return r.stdout + r.stderr
        self.assertIn("CERTIFICATE_VERIFY_FAILED", essai())
        (b / "app/lib/certifi").mkdir(parents=True)
        shutil.copy(pem, b / "app/lib/certifi/cacert.pem")
        sortie = essai()
        self.assertTrue(sortie.startswith("2"), sortie)
        self.assertNotIn("CERTIFICATE", sortie)
        g.shutdown()
        g.server_close()

    # ---------- synchronisation ----------
    def test_deux_pc(self):
        a, pa = self.pc("a", trades=["2026-12-01", "2026-12-03"], solde=5)
        self.tour(a, pa)
        b, pb = self.pc("b")
        self.tour(b, pb)
        self.assertEqual(self.lignes(b), ["2026-12-01", "2026-12-03"])
        self.assertEqual(json.loads((b / "app/data/state_paper.json").read_text()), {"solde": 5})
        # réglage changé sur B pendant que le bot tourne -> envoyé -> reçu sur A
        p = self.lancer(b, MEMEBOT_T_REGLAGES="0.5")
        self.version(pb)
        (b / "app/profils/profil-1.yaml").write_text("stop: 20\n")
        time.sleep(3)
        self.quitter(p, pb)
        self.tour(a, pa)
        self.assertEqual((a / "app/profils/profil-1.yaml").read_text(), "stop: 20\n")
        self.assertFalse(self.g.jeton_fuite)
        self.assertLessEqual(len(self.g.paquets), 12)

    def test_historiques_reunis(self):
        a, pa = self.pc("a", trades=["2026-12-01", "2026-12-03"], solde=5)
        b, pb = self.pc("b", trades=["2026-12-01", "2026-12-02"], solde=9)
        self.tour(a, pa)
        self.tour(b, pb)                                  # premier contact : on réunit, rien n'est perdu
        tout = ["2026-12-01", "2026-12-02", "2026-12-03"]
        self.assertEqual(self.lignes(b), tout)
        csv = (b / "app/data/trades_paper.csv").read_text().split()
        self.assertEqual([l[:10] for l in csv if l.startswith("2026")], tout)
        self.assertEqual(csv[0], "date;sol")
        self.assertTrue(list((b / "sauvegardes").glob("donnees-*.zip")))
        self.tour(a, pa)
        self.assertEqual(self.lignes(a), tout)

    def test_deux_bots_en_meme_temps(self):
        a, pa = self.pc("a", trades=["2026-12-01"])
        self.tour(a, pa)
        b, pb = self.pc("b")
        p = self.lancer(b)
        time.sleep(1)
        v = self.version(pb)
        self.assertEqual(v, "v1")
        time.sleep(1.5)                                   # le temps de signaler que B est allumé
        with (b / "app/data/outcomes.jsonl").open("ab") as f:
            f.write(b'{"date": "2026-12-05"}\n')
        # pendant ce temps un troisième PC envoie autre chose
        c, _ = self.pc("c", trades=["2026-12-04"])
        code = ("import sys; sys.path.insert(0, '.'); from appli.sync import Sync; s = Sync(); s.connecter(); "
                "s.envoyer('donnees'); print(s.ailleurs())")
        r = subprocess.run([sys.executable, "-c", code], cwd=c / "app", capture_output=True, text=True,
                           env={**os.environ, "MEMEBOT_API": self.url, "no_proxy": "*"})
        self.assertNotIn("None", r.stdout, r.stderr)      # B est vu comme allumé
        self.quitter(p, pa)
        self.assertEqual(self.lignes(b), ["2026-12-01", "2026-12-04", "2026-12-05"])

    def test_aucune_cle_envoyee(self):
        a, pa = self.pc("a", trades=["2026-12-01"])
        (a / "app/data/bot.log").write_text("api-key=" + CLE)
        (a / "app/data/credits.jsonl").write_text("{}")
        self.tour(a, pa)
        noms = []
        for d in self.g.recus:
            if d[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(d)) as z:
                    noms += z.namelist()
                    for n in z.namelist():
                        for secret in (CLE, JETON, "cleprivee"):
                            self.assertNotIn(secret.encode(), z.read(n))
        self.assertIn("data/outcomes.jsonl", noms)
        self.assertFalse([n for n in noms if "cles" in n or "log" in n or "credits" in n or "env" in n])
        # une clé glissée dans un fichier de données bloque l'envoi
        n = len(self.g.paquets)
        (a / "app/data/outcomes.jsonl").write_text('{"date": "x", "u": "' + CLE + '"}\n')
        self.tour(a, pa)
        self.assertFalse(any(CLE.encode() in zipfile.ZipFile(io.BytesIO(d)).read(m) for d in self.g.recus if d[:2] == b"PK"
                             for m in zipfile.ZipFile(io.BytesIO(d)).namelist()))
        self.assertEqual(len(self.g.paquets), n)

    def test_depot_public_refuse_et_panne(self):
        self.g.prive = False
        a, pa = self.pc("a", trades=["2026-12-01"])
        self.tour(a, pa)
        self.assertEqual(self.g.recus, [])
        self.assertIn("public", json.loads((a / "etat/appli.json").read_text())["sync"])
        self.tour(a, pa, MEMEBOT_API="http://127.0.0.1:9", MEMEBOT_MAJ_URL="http://127.0.0.1:9")   # sans internet

    def test_mode_reel_ne_voyage_pas(self):
        a, pa = self.pc("a", mode="live", trades=["2026-12-01"])
        self.tour(a, pa)
        b, pb = self.pc("b")
        self.tour(b, pb)
        self.assertIn("mode: paper", (b / "app/config.yaml").read_text())

    # ---------- premier lancement ----------
    def test_cles_au_premier_lancement(self):
        a, pa = self.pc("a", jeton=False)
        (a / "app/mes-cles.txt").unlink()
        p = self.lancer(a)
        url = f"http://127.0.0.1:{pa}"
        for _ in range(100):
            try:
                if json.loads(urllib.request.urlopen(url + "/appli/etat").read())["cles"]:
                    break
            except OSError:
                pass
            time.sleep(0.1)
        def envoyer(corps, **h):
            return urllib.request.urlopen(urllib.request.Request(url + "/appli/cles", data=json.dumps(corps).encode(), headers=h))
        with self.assertRaises(urllib.error.HTTPError):   # un autre site ne peut pas poster ici
            envoyer({"RPC_URL": "https://pirate"}, Origin="https://pirate.example")
        with self.assertRaises(urllib.error.HTTPError):
            envoyer({"RPC_URL": "pas une adresse"})
        envoyer({"RPC_URL": "https://x/?api-key=1", "WALLET_PRIVATE_KEY": "refusee"}, Origin=url).close()
        self.version(pa)
        self.quitter(p, pa)
        t = (a / "app/mes-cles.txt").read_text()
        self.assertIn("RPC_URL=https://x/?api-key=1", t)
        self.assertNotIn("refusee", t)

    def test_cles_telechargees_et_ancien_dossier(self):
        a, pa = self.pc("a", jeton=False)
        (a / "app/mes-cles.txt").unlink()
        (a / "Downloads").mkdir()
        f = a / "Downloads" / "memebot-cles (1).txt"
        f.write_text("# x\r\nMEMEBOT_SYNC_TOKEN=" + JETON + "\r\n")
        vieux = self.tmp / "vieux"
        (vieux / "data").mkdir(parents=True)
        (vieux / "data/outcomes.jsonl").write_text('{"date": "2026-11-01"}\n')
        (vieux / "config.yaml").write_text((a / "app/config.yaml").read_text().replace("depart", "ancien"))
        (vieux / "mes-cles.txt").write_text("RPC_URL=https://ancienne/?api-key=9\nWALLET_PRIVATE_KEY=w\n")
        self.tour(a, pa, MEMEBOT_ANCIEN=str(vieux))
        self.assertFalse(f.exists())
        t = (a / "app/mes-cles.txt").read_text()
        self.assertIn("ancienne", t)
        self.assertIn(JETON, t)
        self.assertIn("x: ancien", (a / "app/config.yaml").read_text())
        self.assertEqual(self.lignes(a), ["2026-11-01"])
        self.assertTrue((vieux / "data/outcomes.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
