"""Interface web locale (http://localhost:PORT), accessible uniquement depuis ton ordinateur."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import Config, ConfigError, cross_checks, is_claude_profile, schema_for_ui

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent / "static"
RESTART_KEYS = {("general", "mode"), ("general", "web_port"), ("execution", "jupiter_base_url"),
                ("execution", "pumpportal_ws"), ("execution", "rpc_max_rps"), ("sources", "trade_feed")}


def page() -> bytes:
    """La page, avec le numéro de version lu sur le disque (fini les faux bandeaux « nouvelle version »)."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    try:
        version = (STATIC.parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        html = re.sub(r'const PAGE_VERSION = "[^"]*"', lambda _: f"const PAGE_VERSION = {json.dumps(version)}", html, count=1)
    except OSError:
        pass
    return html.replace("</body>", '<script src="/appli.js"></script>\n</body>').encode("utf-8")


def appli_infos() -> dict:
    """État de l'appli Windows (mise à jour, synchronisation), écrit par demarrage.py."""
    if not os.environ.get("MEMEBOT_APPLI"):
        return {"appli": False}
    from appli.commun import ETAT, lire_json
    return {"appli": True, **lire_json(ETAT / "appli.json")}


def apply_active_profile(engine, store):
    """Envoie au moteur les réglages effectifs du profil actif (mode Dark compris)."""
    n = store.active
    raw = store.load(n)
    engine.send("config", cfg=raw.effective(), profile_name=store.name(n), dark=raw.dark_enabled)
    engine.profiles_info = store.summary()
    tracker = getattr(engine, "outcomes", None)
    if tracker is not None:
        tracker.enabled, tracker.horizon_min = raw.analysis.enabled, raw.analysis.horizon_min


def make_handler(engine, store):
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):   # pas de bruit dans la console
            pass

        def _json(self, code: int, data):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 1_000_000:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode("utf-8"))
            except ValueError:
                return {}

        def _same_origin(self) -> bool:
            # protège contre un site web qui essaierait d'envoyer des commandes à ton bot
            origin = self.headers.get("Origin")
            host = self.headers.get("Host", "")
            return origin is None or origin.endswith("//" + host)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                body = page()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/appli.js":
                body = (STATIC / "appli.js").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/api/appli":
                self._json(200, appli_infos())
            elif url.path == "/api/state":
                self._json(200, engine.snapshot())
            elif url.path == "/api/decisions":
                qs = parse_qs(url.query)
                q = (qs.get("q") or [""])[0]
                scr = (qs.get("screened") or ["1"])[0] != "0"
                self._json(200, {"results": engine.search_decisions(q, scr)})
            elif url.path == "/api/calendar":
                import time as _t
                qs = parse_qs(url.query)
                try:
                    y, m = map(int, ((qs.get("month") or [""])[0] or _t.strftime("%Y-%m")).split("-"))
                    if not 1 <= m <= 12:
                        raise ValueError
                except ValueError:
                    return self._json(400, {"error": "mois invalide"})
                cal = engine.journal.calendar(y, m)
                self._json(200, {**cal, "sol_usd": engine.sol_usd, "mode": engine.executor.name})
            elif url.path == "/api/daily":
                self._json(200, engine.journal.daily())
            elif url.path == "/api/winrate":
                try:
                    period = float((parse_qs(url.query).get("period") or ["0"])[0] or 0)
                except ValueError:
                    period = 0
                self._json(200, engine.journal.winrate(period))
            elif url.path == "/api/learn":
                lr = getattr(engine, "learner", None)
                self._json(200, lr.report() if lr is not None else {"etat": "indisponible"})
            elif url.path == "/api/credits":
                from . import credits
                self._json(200, credits.METER.report())
            elif url.path == "/api/wallets":
                kw = getattr(engine, "kols", None)
                self._json(200, kw.report() if kw is not None else {"error": "indisponible"})
            elif url.path == "/api/decider":
                self._json(200, engine.decider_report())
            elif url.path == "/api/missed":
                from .analysis import missed
                tracker = getattr(engine, "outcomes", None)
                if tracker is None:
                    return self._json(200, {"count": 0, "suivis": 0, "items": []})
                try:
                    period = float((parse_qs(url.query).get("period") or ["0"])[0] or 0)
                except ValueError:
                    period = 0
                self._json(200, missed(tracker.results_path, period))
            elif url.path == "/api/analysis":
                from .analysis import report
                qs = parse_qs(url.query)
                prof = (qs.get("profile") or [""])[0] or None
                days = float((qs.get("days") or ["0"])[0] or 0) or None
                tracker = getattr(engine, "outcomes", None)
                if tracker is None:
                    return self._json(200, {"error": "suivi indisponible"})
                with lock:
                    current = store.load(store.active).to_dict()
                    names = [p["name"] for p in store.summary()["profiles"]]
                rep = report(tracker.results_path, current, prof, days)
                self._json(200, {**rep, "suivi": tracker.status(), "profil_actif": store.name(store.active),
                                 "profils": names})
            elif url.path == "/api/config":
                try:
                    n = int((parse_qs(url.query).get("profile") or [store.active])[0])
                    with lock:
                        values = store.load(n).to_dict()
                        summary = store.summary()
                except (ValueError, ConfigError) as exc:
                    return self._json(400, {"errors": [str(exc)]})
                self._json(200, {"values": values, "schema": schema_for_ui(), "profiles": summary, "editing": n})
            else:
                self._json(404, {"error": "introuvable"})

        def do_POST(self):
            if not self._same_origin():
                return self._json(403, {"error": "origine refusée"})
            data = self._body()
            path = urlparse(self.path).path
            try:
                with lock:
                    result = self._post(path, data)
            except ConfigError as exc:
                return self._json(400, {"errors": str(exc).splitlines()})
            if result is None:
                return self._json(404, {"error": "introuvable"})
            self._json(200, {"ok": True, **result})

        def _post(self, path: str, data: dict):
            if path == "/api/start":
                engine.send("start")
            elif path == "/api/stop":
                engine.send("stop")
            elif path == "/api/quit":
                log.info("Fermeture demandée depuis l'interface.")
                engine.quit_requested = True
            elif path == "/api/appli/jeton":
                from appli.commun import ecrire_cles
                if not ecrire_cles({"MEMEBOT_SYNC_TOKEN": data.get("jeton")}):
                    raise ConfigError("jeton vide")
            elif path == "/api/signaux":
                sw = getattr(engine, "signals", None)
                if sw is None or not sw.accept(str(data.get("nom") or ""), bool(data.get("accepter", True))):
                    raise ConfigError("signal non proposé")
            elif path == "/api/wallets":
                kw = getattr(engine, "kols", None)
                if kw is None:
                    raise ConfigError("suivi des wallets indisponible")
                try:
                    if data.get("retirer"):
                        kw.remove(str(data["retirer"]))
                    else:
                        kw.add(data.get("nom"), data.get("adresse"), data.get("twitch"))
                except (ValueError, OSError) as exc:
                    raise ConfigError(str(exc))
            elif path == "/api/sell":
                engine.send("sell", mint=data.get("mint"))
            elif path == "/api/reset":
                engine.send("reset")
            elif path == "/api/credits/calage":
                from . import credits
                try:
                    n = int(float(str(data.get("credits", "")).replace(" ", "").replace(" ", "").replace(",", ".")))
                    credits.METER.set_calage(n, (data.get("fin_cycle") or "").strip() or None)
                except ValueError as exc:
                    raise ConfigError(f"calage refusé : {exc}")
                return credits.METER.report()
            elif path == "/api/capital":
                try:
                    sol = float(str(data.get("sol", "")).replace(",", "."))
                except ValueError:
                    raise ConfigError("montant invalide")
                err = engine.capital_error(sol)
                if err:
                    raise ConfigError(err)
                engine.send("set_capital", sol=sol)
                return {"capital": sol}
            elif path == "/api/config":
                n = int(data.get("profile") or store.active)
                new = Config(data.get("values") or {})
                if is_claude_profile(store.name(n)):
                    new.risk.paper_only = True           # profil de test : toujours en simulation
                errs = cross_checks(new.effective())          # le mode Dark doit aussi être cohérent
                if errs:
                    raise ConfigError("\n".join("Mode Dark : " + e for e in errs))
                old = store.load(n).to_dict()
                restart = [f"{s}.{k}" for s, k in RESTART_KEYS if old[s][k] != new.to_dict()[s][k]]
                store.save(new, n)
                if n == store.active:
                    apply_active_profile(engine, store)
                else:
                    engine.profiles_info = store.summary()
                return {"restart_required": restart, "applied": n == store.active}
            elif path == "/api/analysis/apply":
                sec, key = str(data.get("path", "")).split(".", 1)
                n = store.active
                c = store.load(n)
                values = c.to_dict()
                if sec not in values or key not in values[sec]:
                    raise ConfigError(f"réglage inconnu : {sec}.{key}")
                values[sec][key] = data.get("value")
                new = Config(values)
                if is_claude_profile(store.name(n)):
                    new.risk.paper_only = True
                store.save(new, n)
                apply_active_profile(engine, store)
                log.info("🧪 Analyse : %s.%s = %s appliqué au profil « %s »", sec, key, data.get("value"), store.name(n))
                return {"applied": True}
            elif path == "/api/profile/activate":
                store.activate(data.get("profile"))
                apply_active_profile(engine, store)
                log.info("👤 Profil actif : %s", store.name(store.active))
            elif path == "/api/profile/rename":
                store.rename(data.get("profile"), data.get("name"))
                if is_claude_profile(store.name(int(data.get("profile")))):
                    c = store.load(int(data.get("profile")))
                    c.risk.paper_only = True
                    store.save(c, int(data.get("profile")))
                engine.profiles_info = store.summary()
                if int(data.get("profile")) == store.active:
                    engine.send("profile_name", name=store.name(store.active))
            elif path == "/api/profile/copy":
                store.copy(data.get("from"), data.get("to"))
                if int(data.get("to")) == store.active:
                    apply_active_profile(engine, store)
                else:
                    engine.profiles_info = store.summary()
            else:
                return None
            return {}

    return Handler


class _Server(ThreadingHTTPServer):
    # Sous Windows, « réutiliser l'adresse » laisse DEUX bots écouter le même port sans erreur : deux fenêtres
    # tournaient alors en même temps (deux connexions PumpPortal -> coupure temporaire du flux).
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True


def start_web(engine, store, port: int) -> ThreadingHTTPServer:
    server = _Server(("127.0.0.1", port), make_handler(engine, store))
    threading.Thread(target=server.serve_forever, name="web", daemon=True).start()
    log.info("🖥  Interface : http://localhost:%d", port)
    return server
