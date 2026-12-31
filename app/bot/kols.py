"""Wallets de traders connus (« KOL »), 2026.12.31-1. Leurs trades ne sont jamais copiés ; depuis 2026.12.31-2 leur
présence est un indice pour l'IA (bot/situations.py : objectif et bonus, en simulation).

Liste : bot/wallets_connus.json (livrée avec le bot) + data/wallets_suivis.json (ajouts / retraits de l'utilisateur).

1. Signal : pour chaque coin observé, quels traders connus l'ont acheté, pour combien, et s'ils revendent déjà
   (`kol_*` dans les photos et la décision). Candidats `decider.KOL_FEATURES`, essayés par bot/signals.py.
2. Copie fictive : le bot écoute leurs transactions (logsSubscribe sur leur adresse, une seule connexion de plus) et
   mesure ce qu'aurait donné la copie : achat COPY_DELAY_SEC après leur premier achat d'un coin, vente COPY_DELAY_SEC
   après qu'ils ont revendu la moitié de leur sac, frais compris. Prix lus dans la courbe (2 lectures par copie),
   résultats dans data/copies_wallets.jsonl. Rien ne passe par le portefeuille simulé.

Limites : bonding curve seulement (les journaux PumpSwap ne donnent ni le coin ni le montant). Un coin migré pendant
la copie est compté au prix de fin de courbe : c'est un minimum si le coin continue de monter, un maximum s'il chute.
Une copie sans revente au bout de HOLD_MAX_SEC est fermée au prix du moment.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import defaultdict
from pathlib import Path

from . import credits
from .chainstream import ChainTradeStream, b58decode

log = logging.getLogger(__name__)

LIST_PATH = Path(__file__).with_name("wallets_connus.json")
USAGE = "wallets connus (copie fictive)"
COPY_DELAY_SEC = 1.5            # + au plus 1 s entre deux lectures : achat fictif environ 2 s après le leur
READ_LATE_SEC = 5.0             # prix lu trop tard (RPC en panne) : copie abandonnée plutôt que faussée
HOLD_MAX_SEC = 30 * 60
MIN_BUY_SOL = 0.02              # en dessous : poussière, pas un vrai achat
MAX_OPEN = 300
DAY_CREDITS = 3_000             # plafond par jour (flux + lectures de prix) : ≈ 9 % de l'offre gratuite sur un mois
RESUBSCRIBE_SEC = 30
MIN_COPIES = 30                 # avant : aucun avis sur un wallet
MIN_DAYS = 3
CURVE_END_PRICE = 115.005 / 279.9e6     # SOL par token quand la courbe est complète (migration)


# ---------------------------------------------------------------------------- liste
def valid_address(a: str) -> bool:
    try:
        return 32 <= len(a) <= 44 and len(b58decode(a)) == 32
    except (ValueError, TypeError):
        return False


def load_list(data_dir: Path | None) -> list[dict]:
    """[{nom, x, adresses, alerte, perso}] : liste livrée, sans les retraits, plus les ajouts de l'utilisateur."""
    base = json.loads(LIST_PATH.read_text(encoding="utf-8"))["wallets"]
    own = read_own(data_dir)
    removed = set(own["retires"])
    out, seen = [], set()
    for w, perso in [(w, False) for w in base] + [(w, True) for w in own["ajouts"]]:
        adr = [a for a in w.get("adresses") or [] if valid_address(a) and a not in seen]
        if not adr or (not perso and w["nom"] in removed):
            continue
        seen.update(adr)
        out.append({"nom": w["nom"], "x": w.get("x") or "", "twitch": w.get("twitch") or "", "adresses": adr, "alerte": w.get("alerte") or "",
                    "perso": perso})
    return out


def read_own(data_dir: Path | None) -> dict:
    try:
        d = json.loads((Path(data_dir) / "wallets_suivis.json").read_text(encoding="utf-8")) if data_dir else {}
        return {"ajouts": list(d.get("ajouts") or []), "retires": list(d.get("retires") or [])}
    except (OSError, ValueError, AttributeError):
        return {"ajouts": [], "retires": []}


def of_row(r: dict, names: dict[str, str], age: int = 20) -> dict | None:
    """Traders connus d'un coin déjà suivi, `age` s après sa création : mesure du direct, sinon relue dans les trades
    bruts (coins d'avant 2026.12.31-1). None : on ne sait pas."""
    snap = (r.get("snapshots") or {}).get(str(age)) or {}
    if "kol_n" in snap:
        return {k: v for k, v in snap.items() if k.startswith("kol_")}
    b = r.get("brut") or {}
    wallets = b.get("portefeuilles")
    if not wallets or (b.get("age_fin") or 0) < age:
        return None
    seen: dict[str, list] = {}
    for d in b.get("debut") or []:
        n = names.get(wallets[d[0]])
        if n:
            seen.setdefault(n, [0.0, False])
    for t in b.get("trades") or []:
        n = names.get(wallets[t[1]]) if t[0] <= age else None
        if n:
            e = seen.setdefault(n, [0.0, False])
            if t[2] > 0:
                e[0] += t[3]
            else:
                e[1] = True
    return {"kol_n": len(seen), "kol_sol": round(sum(e[0] for e in seen.values()), 3),
            "kol_vendu": sum(e[1] for e in seen.values())}


# ---------------------------------------------------------------------------- calcul
def round_trip(x: float, costs: dict) -> float:
    """Résultat net (%) d'un achat puis d'une vente complète à x fois le prix d'achat (mêmes frais que replay)."""
    size, fixed = costs["size_sol"], costs["fixed_sol"]
    paid = size + fixed + costs.get("rent_sol", 0.0)
    got = size * (1 - costs["buy_pct"] / 100) * x * (1 - costs["sell_pct"] / 100) - fixed
    return (got / paid - 1) * 100


def summarize(rows: list[dict]) -> dict:
    """Ce qu'ils gagnent, eux, contre ce qu'aurait donné la copie."""
    from .replay import bootstrap_ci
    n = len(rows)
    if not n:
        return {"copies": 0, "verdict": f"pas encore de données (0 / {MIN_COPIES})", "etat": "attente"}
    net = sorted(r["copie_pct"] for r in rows)
    own = [r["eux_pct"] for r in rows if r.get("eux_pct") is not None]
    held = sorted(r["tenue_s"] for r in rows)
    out = {"copies": n, "copie_moy": round(sum(net) / n, 1), "copie_med": round(net[n // 2], 1),
           "copie_gagnants": round(100 * sum(v > 0 for v in net) / n),
           "eux_moy": round(sum(own) / len(own), 1) if own else None,
           "eux_gagnants": round(100 * sum(v > 0 for v in own) / len(own)) if own else None,
           "tenue_s": round(held[n // 2]), "dernier": max(r["date"] for r in rows)}
    days = defaultdict(list)
    for r in rows:
        days[r["date"][:10]].append(r["copie_pct"])
    if n < MIN_COPIES or len(days) < MIN_DAYS:
        need = [f"{n} / {MIN_COPIES} copies"] * (n < MIN_COPIES) + [f"{len(days)} / {MIN_DAYS} jours"] * (len(days) < MIN_DAYS)
        out["verdict"], out["etat"] = f"pas assez de données ({', '.join(need)})", "attente"
        return out
    lo, hi = bootstrap_ci(days, level=0.99)         # 99 % : une cinquantaine de wallets sont jugés à la fois
    out["etat"] = "gagne" if lo > 0 else "perd" if hi < 0 else "incertain"
    out["verdict"] = {"gagne": "la copie gagne", "perd": "la copie perd", "incertain": "pas tranché"}[out["etat"]]
    return out


def detail(name: str, rows: list[dict], costs: dict, days: int = 14) -> dict:
    """Un trader en SOL : ce que la copie aurait gagné ou perdu à la mise du profil, jour par jour. Seulement les copies
    mesurées (tous ses coins ne le sont pas)."""
    paid = costs["size_sol"] + costs["fixed_sol"] + costs.get("rent_sol", 0.0)
    by = defaultdict(list)
    for r in rows:
        by[r["date"][:10]].append(r)

    def line(rs):
        return {"copies": len(rs), "sol": round(sum(r["copie_pct"] for r in rs) / 100 * paid, 4),
                "gagnants": round(100 * sum(r["copie_pct"] > 0 for r in rs) / len(rs)) if rs else None}
    return {"nom": name, **summarize(rows), **line(rows), "rattrapes": sum(bool(r.get("rattrapage")) for r in rows),
            "jours": [{"jour": d, **line(by[d])} for d in sorted(by, reverse=True)[:days]]}


# ---------------------------------------------------------------------------- flux
class WalletStream(ChainTradeStream):
    """Le même flux que pour les coins, abonné à des adresses de wallets. Les abonnements partent un par un (offre
    gratuite Helius) et sont redemandés s'ils restent sans réponse."""
    ws_label = USAGE

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._asked: dict[str, float] = {}

    def _max_silence(self):
        return None                 # une nuit calme est normale ; le ping détecte une connexion morte

    def _subscribe(self, wallet: str):
        self._asked.pop(wallet, None)           # fait par pump()

    def pump(self, now: float):
        """Un abonnement manquant à la fois."""
        if not self.connected:
            return
        with self._lock:
            missing = next((w for w in self._wanted if w not in self._sub_of
                            and now - self._asked.get(w, 0) > RESUBSCRIBE_SEC), None)
        if missing:
            self._asked[missing] = now
            super()._subscribe(missing)

    def subscribed(self) -> int:
        with self._lock:
            return len(self._sub_of)


# ---------------------------------------------------------------------------- suivi
class KolWatch:
    def __init__(self, data_dir: Path | None = None, rpc=None, stream: WalletStream | None = None,
                 costs=None, enabled=lambda: True):
        self.data = Path(data_dir) if data_dir else None
        self.rpc, self.stream, self.enabled = rpc, stream, enabled
        self.costs = costs                              # () -> frais du profil (replay.costs_from_cfg)
        self.lock = threading.RLock()
        self._stop = threading.Event()
        self.by_mint: dict[str, dict[str, dict]] = {}   # mint -> {nom: {sol, vendu, vu}}
        self.open: dict[tuple, dict] = {}               # (nom, mint) -> copie en cours
        self.done: dict[tuple, float] = {}              # copies déjà faites (jamais deux fois le même coin)
        self.rows: list[dict] = []
        self._day, self._day_reads, self._day_bytes0 = "", 0, 0
        self._last_read = 0.0
        self.catchup = None                             # bot/rattrapage.py
        self.lives = None                               # bot/lives.py
        self.reload()
        self._load_rows()

    # -------- liste
    def reload(self):
        lst = load_list(self.data)
        with self.lock:
            self.list = lst
            self.name_of = {a: w["nom"] for w in lst for a in w["adresses"]}

    def _write_own(self, own: dict):
        (self.data / "wallets_suivis.json").write_text(json.dumps(own, ensure_ascii=False, indent=1), encoding="utf-8")
        self.reload()

    def channels(self) -> dict[str, str]:
        return {w["nom"]: w["twitch"] for w in self.list if w["twitch"]}

    def add(self, name: str, address: str, twitch: str = ""):
        from .lives import CHANNEL
        name, address = str(name or "").strip()[:30], str(address or "").strip()
        twitch = str(twitch or "").strip().lower().rstrip("/").split("/")[-1]
        if twitch and not CHANNEL.match(twitch):
            raise ValueError("chaîne Twitch invalide")
        if not name:
            raise ValueError("donne un nom à ce wallet")
        if not valid_address(address):
            raise ValueError("adresse Solana invalide")
        with self.lock:
            if address in self.name_of:
                raise ValueError(f"déjà suivi : {self.name_of[address]}")
            own = read_own(self.data)
            known = next((w for w in json.loads(LIST_PATH.read_text(encoding="utf-8"))["wallets"]
                          if address in w["adresses"]), None)
            if known:                                   # wallet livré, retiré avant : on le remet
                own["retires"] = [n for n in own["retires"] if n != known["nom"]]
            else:
                if any(w["nom"].lower() == name.lower() for w in self.list):
                    raise ValueError("ce nom est déjà pris")
                own["ajouts"].append({"nom": name, "adresses": [address], **({"twitch": twitch} if twitch else {})})
            self._write_own(own)

    def remove(self, name: str):
        with self.lock:
            w = next((w for w in self.list if w["nom"] == name), None)
            if w is None:
                raise ValueError("wallet inconnu")
            own = read_own(self.data)
            if w["perso"]:
                own["ajouts"] = [a for a in own["ajouts"] if a["nom"] != name]
            else:
                own["retires"].append(name)
            self._write_own(own)

    # -------- signal (moteur)
    def _note(self, mint: str, name: str, buy: bool, sol: float, now: float):
        d = self.by_mint.setdefault(mint, {}).setdefault(name, {"sol": 0.0, "vendu": False, "vu": now})
        if buy:
            d["sol"] += sol
        else:
            d["vendu"] = True

    def features(self, mint: str, trades=(), early=()) -> dict:
        """Traders connus présents sur ce coin : ce que voit le moteur (achats du coin) et ce que dit leur flux.
        `trades` : (wallet, « buy » / « sell », SOL) ; `early` : acheteurs des premiers blocs (montant inconnu)."""
        seen: dict[str, dict] = {}
        with self.lock:
            names = self.name_of
            for wallet, side, sol in trades:
                n = names.get(wallet)
                if n:
                    d = seen.setdefault(n, {"sol": 0.0, "vendu": False})
                    if side == "buy":
                        d["sol"] += sol or 0.0
                    else:
                        d["vendu"] = True
            for wallet in early:
                if wallet in names:
                    seen.setdefault(names[wallet], {"sol": 0.0, "vendu": False})
            for n, d in (self.by_mint.get(mint) or {}).items():
                e = seen.setdefault(n, {"sol": 0.0, "vendu": False})
                e["sol"], e["vendu"] = max(e["sol"], d["sol"]), e["vendu"] or d["vendu"]
        out = {"kol_n": len(seen), "kol_sol": round(sum(d["sol"] for d in seen.values()), 3),
               "kol_vendu": sum(d["vendu"] for d in seen.values())}
        if seen:
            out["kol_noms"] = sorted(seen)
        if self.lives is not None:                      # absent si on ne sait pas : « pas en live » n'est pas supposé
            state = {n: self.lives.is_live(n) for n in seen}
            if not seen or any(v is not None for v in state.values()):
                out["kol_live"] = sum(bool(v) for v in state.values())
            if out.get("kol_live"):
                out["kol_live_noms"] = sorted(n for n, v in state.items() if v)
        return out

    # -------- copie fictive
    def on_trade(self, ev: dict, now: float | None = None):
        """Un trade de la bonding curve reçu par le flux des wallets."""
        now = now or time.time()
        with self.lock:
            name = self.name_of.get(ev.get("traderPublicKey") or "")
            mint, sol, tok = ev.get("mint"), float(ev.get("solAmount") or 0), float(ev.get("tokenAmount") or 0)
            if not name or ev.get("source") != "chain" or sol <= 0 or tok <= 0:
                return
            buy, key = ev["txType"] == "buy", (name, mint)
            c = self.open.get(key)
            if buy:
                if c is None and (sol < MIN_BUY_SOL or key in self.done):
                    return
                self._note(mint, name, True, sol, now)
                if c is not None:
                    c["sol"], c["tok"] = c["sol"] + sol, c["tok"] + tok
                elif len(self.open) < MAX_OPEN and self._budget(now) > DAY_CREDITS * 0.2:
                    from .creators import curve_address         # réserve de 20 % : de quoi fermer les copies ouvertes
                    self.open[key] = {"nom": name, "mint": mint, "courbe": curve_address(mint), "t0": now, "sol": sol,
                                      "live": self.lives.is_live(name) if self.lives is not None else None,
                                      "tok": tok, "vsol": 0.0, "vtok": 0.0, "lire": now + COPY_DELAY_SEC, "p0": None}
                    self.done[key] = now
                return
            self._note(mint, name, False, sol, now)
            if c is None:
                return
            c["vsol"], c["vtok"] = c["vsol"] + sol, c["vtok"] + tok
            if c["vtok"] >= c["tok"] / 2 and not c.get("sortie"):
                c.update(sortie="revente", t1=now)
                if c["p0"] is not None:
                    c["lire"] = now + COPY_DELAY_SEC

    def _budget(self, now: float) -> float:
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        got = getattr(self.stream, "received", 0)
        if day != self._day:
            self._day, self._day_reads, self._day_bytes0 = day, 0, got
        used = self._day_reads + (got - self._day_bytes0) / credits.WS_BYTES_PER_UNIT * credits.WS_CREDITS_PER_UNIT
        return DAY_CREDITS - used

    def tick(self, now: float | None = None):
        """Lit en un seul appel les prix dus (au plus un appel par seconde)."""
        now = now or time.time()
        if now - self._last_read < 1.0:
            return
        with self.lock:
            for c in self.open.values():
                if not c.get("sortie") and now - c["t0"] >= HOLD_MAX_SEC:
                    c.update(sortie="30 min", t1=now, lire=now)
            for k in [k for k, c in self.open.items() if c["lire"] and now - c["lire"] > READ_LATE_SEC]:
                del self.open[k]
            due = [(k, c) for k, c in self.open.items() if c["lire"] and c["lire"] <= now][:100]
        if not due:
            return
        self._last_read = now
        self._budget(now)
        self._day_reads += 1
        try:
            with credits.usage(USAGE):
                got = self.rpc.get_curves(sorted({c["courbe"] for _k, c in due}))
        except Exception as exc:
            log.debug("Copies fictives : prix illisibles : %s", exc)
            return
        with self.lock:
            for k, c in due:
                r = got.get(c["courbe"])
                if k not in self.open or r is None:
                    continue
                vsol, vtok, complete = r
                if complete:
                    price = CURVE_END_PRICE
                elif vsol > 0 and vtok > 0:
                    price = vsol / vtok
                else:
                    continue
                if c["p0"] is None:
                    if complete:                        # migré avant même notre achat : pas de copie possible
                        del self.open[k]
                        continue
                    c["p0"], c["lire"] = price, None
                    if c.get("sortie"):                 # ils ont revendu avant que notre achat ne passe
                        c["lire"] = max(now + 1.0, c["t1"] + COPY_DELAY_SEC)
                else:
                    self._close(k, c, price, complete)

    def _close(self, key: tuple, c: dict, price: float, migrated: bool):
        del self.open[key]
        own = None
        if c["vtok"] > 0:
            own = round(((c["vsol"] / c["vtok"]) / (c["sol"] / c["tok"]) - 1) * 100, 1)
        x = price / c["p0"]
        row = {"date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(c["t0"])), "nom": c["nom"], "mint": c["mint"],
               "mise_sol": round(c["sol"], 3), "tenue_s": round(c["t1"] - c["t0"], 1), "eux_pct": own,
               "copie_x": round(x, 4), "copie_pct": round(round_trip(x, self.costs()), 1),
               "sortie": "migré" if migrated else c["sortie"]}
        if c.get("live") is not None:
            row["live"] = c["live"]
        self._write_row(row)

    def _write_row(self, row: dict):
        self.rows.append(row)
        if self.data is not None:
            try:
                with open(self.data / "copies_wallets.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            except OSError as exc:
                log.debug("copies_wallets.jsonl : %s", exc)

    # -------- rattrapage (bot/rattrapage.py)
    def known(self, name: str, mint: str) -> bool:
        with self.lock:
            return (name, mint) in self.done

    def add_row(self, row: dict) -> bool:
        """Copie mesurée après coup ; refusée si ce coin a déjà été copié entre-temps."""
        with self.lock:
            key = (row["nom"], row["mint"])
            if key in self.done:
                return False
            self.done[key] = 0.0
            self._write_row(row)
            return True

    def _load_rows(self):
        if self.data is None:
            return
        try:
            with open(self.data / "copies_wallets.jsonl", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                        if (r["nom"], r["mint"]) in self.done:      # même coin mesuré par deux PC
                            continue
                        if isinstance(r["copie_pct"], (int, float)) and r["nom"] and r["date"] and r["tenue_s"] is not None:
                            self.rows.append(r)
                            self.done[(r["nom"], r["mint"])] = 0.0
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            pass

    # -------- interface
    def report(self) -> dict:
        with self.lock:
            rows, lst, n_open = list(self.rows), list(self.list), len(self.open)
        by = defaultdict(list)
        for r in rows:
            by[r["nom"]].append(r)
        out = [{**w, "live": self.lives.is_live(w["nom"]) if self.lives is not None and w["twitch"] else None,
                **summarize(by.get(w["nom"], []))} for w in lst]
        rank = {"gagne": 0, "incertain": 1, "perd": 2, "attente": 3}
        out.sort(key=lambda w: (rank[w["etat"]], -w["copies"], w["nom"].lower()))
        st = self.stream
        focus = None
        if self.catchup is not None:
            c = self.costs()
            focus = {"rattrapage": self.catchup.status(), "mise_sol": c["size_sol"],
                     "traders": [detail(n, by.get(n, []), c) for n in self.catchup.traders if any(w["nom"] == n for w in lst)]}
        return {"lives": self.lives.status() if self.lives is not None else None,
                "total_live": summarize([r for r in rows if r.get("live") is True]),
                "total_hors_live": summarize([r for r in rows if r.get("live") is False]),
                "focus": focus, "actif": bool(self.enabled()) and st is not None, "wallets": out, "total": summarize(rows),
                "en_cours": n_open, "ecoutes": st.subscribed() if st is not None else 0, "adresses": len(self.name_of),
                "min_copies": MIN_COPIES,
                "budget_epuise": st is not None and self._budget(time.time()) <= DAY_CREDITS * 0.2}

    # -------- tâche de fond
    def start(self):
        if self.stream is None:
            return
        self.stream.start()
        threading.Thread(target=self._run, name="wallets", daemon=True).start()

    def stop(self):
        self._stop.set()
        if self.stream is not None:
            self.stream.stop()

    def _sync_subscriptions(self, now: float):
        want = set(self.name_of) if self.enabled() and self._budget(now) > 0 else set()
        have = self.stream.watched()
        if have - want:
            self.stream.unwatch(list(have - want))
        if want - have:
            self.stream.watch(list(want - have))
        self.stream.pump(now)

    def _clean(self, now: float):
        with self.lock:
            for m in [m for m, d in self.by_mint.items() if all(now - e["vu"] > 2 * 3600 for e in d.values())]:
                del self.by_mint[m]

    def _run(self):
        last_sync = last_clean = 0.0
        while not self._stop.is_set():
            try:
                try:
                    self.on_trade(self.stream.events.get(timeout=0.25))
                    while True:
                        self.on_trade(self.stream.events.get_nowait())
                except queue.Empty:
                    pass
                now = time.time()
                if now - last_sync >= 0.5:
                    last_sync = now
                    self._sync_subscriptions(now)
                if now - last_clean > 600:
                    last_clean = now
                    self._clean(now)
                self.tick(now)
            except Exception as exc:
                log.warning("Wallets connus : %s", exc)
                self._stop.wait(5)
