"""Suivi après coup : que sont devenus les coins achetés, rejetés ou écartés par le bot ?

Pour chaque coin, le bot note sa market cap au moment de la décision. Après un délai (30 min par défaut),
il récupère l'historique du prix minute par minute (bougies GeckoTerminal, gratuit) et calcule :
- le PIC atteint après la décision (le meilleur prix de vente possible), et quand ;
- le CREUX avant ce pic (aurait-on été sorti par le stop avant ?) ;
- si l'objectif de prise de bénéfice a été atteint AVANT le stop (= « gagnant » au sens du bot) ;
- le prix à la fin du suivi (pour comparaison seulement : un coin peut passer de 20k à 2k en 5 min).

Les résultats sont écrits dans data/outcomes.jsonl ; les coins en attente survivent à un redémarrage.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .http import RateLimitedClient

log = logging.getLogger(__name__)

GECKO = "https://api.geckoterminal.com/api/v2"
SUPPLY = 1_000_000_000          # offre d'un token pump.fun : prix x 1 milliard = market cap
MAX_TRIES = 4
MAX_SANE_X = 500                # au-delà, les données de prix sont incohérentes

# Coins dont on ne suit pas l'évolution : règles fixées par l'utilisateur (tweet obligatoire, Mayhem)
NOT_TRACKED = ("pas de tweet rattaché", "aucun lien X", "Mayhem", "métadonnées du token illisibles",
               "infos du token illisibles", "infos illisibles", "a migré (source")


@dataclass
class Pending:
    mint: str
    symbol: str
    decision: str                 # ACHAT | rejeté | écarté | non acheté
    reasons: list
    t0: float                     # moment de la décision (epoch)
    ref_mcap_usd: float
    profile: str = ""
    source: str = ""
    curve_key: str = ""
    stop_pct: float = 35.0
    tp_multiple: float = 1.5
    features: dict = field(default_factory=dict)
    due: float = 0.0
    tries: int = 0
    # mesures ajoutées en 2026.12.06-1 (voir bot/replay.py) :
    policy: dict = field(default_factory=dict)      # règles de sortie du profil au moment de la décision
    costs: dict = field(default_factory=dict)       # frais d'un aller-retour simulé
    snapshots: dict = field(default_factory=dict)   # « photo standard » : âge (s) -> variables à cet âge
    fine_path: list = field(default_factory=list)   # [secondes après la décision, x] toutes les ~5 s
    context: dict = field(default_factory=dict)     # contexte de marché au moment de la décision
    brut: dict = field(default_factory=dict)        # trades bruts des 45 premières secondes (2026.12.08-3)
    chart: dict = field(default_factory=dict)       # chart seconde par seconde depuis la création (bot/chart.py, 2026.12.13-1)
    tweet: dict = field(default_factory=dict)       # tweet rattaché : texte, auteur, lectures (bot/tweets.py, 2026.12.23-2)


def should_track(decision: str, reasons: list) -> bool:
    first = (reasons or [""])[0]
    return not any(k in first for k in NOT_TRACKED)


def analyse_candles(candles: list, t0: float, ref_mcap_usd: float, stop_pct: float, tp_multiple: float) -> dict:
    """candles : [[ts, open, high, low, close, volume], …] en $ par token (n'importe quel ordre)."""
    minute0 = int(t0 // 60 * 60)
    rows = sorted((c for c in candles if c[0] >= minute0), key=lambda c: c[0])
    if not rows:
        raise ValueError("aucune bougie après la décision")
    path = []
    for c in rows:
        ts, _o, hi, lo, cl = c[0], float(c[1]), float(c[2]), float(c[3]), float(c[4])
        if ts == minute0 and t0 - minute0 > 15:
            hi = lo = cl            # la bougie de la décision contient surtout des prix d'AVANT : on n'en garde que la clôture
        path.append((ts, hi, lo, cl))
    ref = ref_mcap_usd / SUPPLY if ref_mcap_usd and ref_mcap_usd > 0 else path[0][3]
    ref_note = ""
    if not (0.25 <= path[0][3] / ref <= 4):        # market cap notée par le bot incohérente : on prend la 1re clôture
        ref, ref_note = path[0][3], "prix de référence corrigé"
    peak_i = max(range(len(path)), key=lambda i: path[i][1])
    peak = path[peak_i][1]
    low_before = min(p[2] for p in path[:peak_i + 1])
    stop_level, tp_level = ref * (1 - stop_pct / 100), ref * tp_multiple
    tp_i = next((i for i, p in enumerate(path) if p[1] >= tp_level), None)
    stop_i = next((i for i, p in enumerate(path) if p[2] <= stop_level), None)
    if peak / ref > MAX_SANE_X:
        verdict = "aberrant"           # données de prix incohérentes (ex. courbe achetée en entier par le créateur)
    elif tp_i is not None and (stop_i is None or tp_i < stop_i):
        verdict = "gagnant"
    elif tp_i is not None and tp_i == stop_i:
        verdict = "incertain"          # objectif et stop dans la même minute : impossible de savoir lequel d'abord
    else:
        verdict = "perdant"
    return {
        "peak_x": round(peak / ref, 3),
        "peak_mcap_usd": round(peak * SUPPLY),
        "peak_after_min": max(0.0, round((path[peak_i][0] - t0) / 60, 1)),
        "low_before_peak_x": round(low_before / ref, 3),
        "stop_hit": stop_i is not None,
        "stop_before_peak": stop_i is not None and stop_i < peak_i,
        "tp_hit_min": round((path[tp_i][0] - t0) / 60, 1) if tp_i is not None else None,
        "verdict": verdict,
        "final_x": round(path[-1][3] / ref, 3),
        "candles": len(path),
        # trajectoire minute par minute (x le prix de décision) : sert à tester les règles de sortie après coup
        "path": [[round((p[0] - t0) / 60, 1), _r(p[1] / ref), _r(p[2] / ref), _r(p[3] / ref)] for p in path[:60]],
        **({"note": ref_note} if ref_note else {}),
    }


def _r(v: float) -> float:
    return float(f"{v:.4g}")


def catchup_nets(data_dir: Path) -> dict[str, dict]:
    """Résultats nets rattrapés (tools/nets_manquants.py) : mint -> {net, path?, source_net}. Seuls ceux qui ont un net."""
    out = {}
    try:
        with open(Path(data_dir) / "nets_rattrapage.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("net") and e.get("mint"):
                    out[e["mint"]] = e
    except OSError:
        pass
    return out


def merge_catchup(row: dict, catchup: dict[str, dict]) -> dict:
    """Ligne de outcomes.jsonl complétée (net, bougies) si elle n'en a pas ; `net_source` dit d'où vient le net."""
    e = catchup.get(row.get("mint"))
    if row.get("net") or not e:
        return row
    row = dict(row, net=e["net"], net_source=e.get("source_net"))
    if e.get("path") and not row.get("path"):
        row["path"] = e["path"]
    if row.get("verdict") == "introuvable" and e.get("verdict_relu"):
        row["verdict"] = e["verdict_relu"]                # bougies introuvables à l'époque, relues depuis
    return row


def load_results(data_dir: Path, with_catchup: bool = True) -> list[dict]:
    """Toutes les lignes de outcomes.jsonl, avec les résultats nets rattrapés pour les anciennes (avant le 06/12)."""
    catchup = catchup_nets(data_dir) if with_catchup else {}
    rows = []
    try:
        with open(Path(data_dir) / "outcomes.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(merge_catchup(json.loads(line), catchup))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


BRAKE_COINS = 30            # coins migrés « aux critères » regardés par la pause automatique


def migrated_eligible(r: dict) -> bool:
    """Coin migré qui remplissait les critères (acheté ou non), prix suivi dans le pool (depuis 2026.12.29-1 ;
    avant, la référence DexScreener était en retard et le résultat n'est pas fiable)."""
    return (r.get("source") == "migré" and r.get("decision") in ("ACHAT", "non acheté")
            and bool(r.get("fine_path")) and (r.get("net") or {}).get("pnl_pct") is not None)


class OutcomeTracker:
    def __init__(self, data_dir: Path, horizon_min: float = 30, enabled: bool = True,
                 client: RateLimitedClient | None = None):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.results_path = self.dir / "outcomes.jsonl"
        self.pending_path = self.dir / "outcomes_pending.json"
        self.horizon_min = horizon_min
        self.enabled = enabled
        self.client = client or RateLimitedClient(GECKO, min_interval_sec=2.5, timeout=15, retries=2)
        self.lock = threading.Lock()
        self.pending: dict[str, Pending] = {}
        self.recent: dict[str, dict] = {}          # mint -> dernier résultat (pour l'interface)
        self.errors = deque(maxlen=20)
        self.dropped_dead = 0
        self.migrated_nets: deque[float] = deque(maxlen=BRAKE_COINS)
        self._stop = threading.Event()
        self._load()

    # ------------------------------------------------------------------ persistance
    def _load(self):
        try:
            for d in json.loads(self.pending_path.read_text(encoding="utf-8")):
                p = Pending(**d)
                self.pending[p.mint + "|" + p.decision] = p
        except (OSError, ValueError, TypeError):
            pass
        try:
            with open(self.results_path, encoding="utf-8") as fh:
                last: deque[str] = deque(maxlen=2000)
                for line in fh:
                    last.append(line)
                    if "migré" in line:                   # tout le fichier : ces coins sont peu nombreux
                        try:
                            self._note_migrated(json.loads(line))
                        except ValueError:
                            pass
                for line in last:
                    try:
                        r = json.loads(line)
                        self.recent[r["mint"]] = r
                    except (ValueError, KeyError):
                        continue
        except OSError:
            pass

    def _note_migrated(self, r: dict):
        if migrated_eligible(r):
            self.migrated_nets.append(r["net"]["pnl_pct"])

    def migrated_brake(self) -> tuple[int, float] | None:
        """(nombre de coins, résultat net moyen en %) si les derniers migrés « aux critères » auraient perdu."""
        nets = list(self.migrated_nets)
        if len(nets) < BRAKE_COINS or sum(nets) > 0:
            return None
        return len(nets), sum(nets) / len(nets)

    def _save_pending(self):
        try:
            tmp = self.pending_path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(p) for p in self.pending.values()], ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.pending_path)
        except OSError as exc:
            log.debug("suivi : sauvegarde impossible (%s)", exc)

    # ------------------------------------------------------------------ API moteur
    def add(self, p: Pending):
        if not self.enabled or not should_track(p.decision, p.reasons):
            return
        p.due = p.t0 + self.horizon_min * 60
        with self.lock:
            key = p.mint + "|" + p.decision
            if key in self.pending or len(self.pending) > 5000:
                return
            self.pending[key] = p
            self._save_pending()

    def attach(self, mint: str, snapshots: dict | None = None, fine_path: list | None = None,
               brut: dict | None = None, chart: dict | None = None, tweet: dict | None = None,
               migrated: bool | None = None, ref_mcap_usd: float | None = None) -> bool:
        """Complète un coin en attente de suivi (photo standard, trajectoire fine). False s'il n'est plus suivi.
        `migrated` : ne toucher qu'aux suivis pris sur la courbe (False) ou après la migration (True), pour ne pas
        mélanger les deux trajectoires d'un même coin."""
        with self.lock:
            keys = [k for k, p in self.pending.items() if k.split("|", 1)[0] == mint
                    and (migrated is None or str(p.source).startswith("migr") == migrated)]
            for k in keys:
                p = self.pending[k]
                if snapshots:
                    p.snapshots = {**p.snapshots, **{str(a): f for a, f in snapshots.items()}}
                if fine_path:
                    p.fine_path = list(fine_path)
                if brut:
                    p.brut = brut
                if chart and len(chart.get("s") or []) >= len((p.chart or {}).get("s") or []):
                    p.chart = chart
                if tweet:
                    p.tweet = tweet
                if ref_mcap_usd:
                    p.ref_mcap_usd = float(ref_mcap_usd)
            if keys:
                self._save_pending()
            return bool(keys)

    def has(self, mint: str) -> bool:
        with self.lock:
            return any(k.split("|", 1)[0] == mint for k in self.pending)

    @staticmethod
    def _extra(p: Pending) -> dict:
        return {k: v for k, v in (("snapshots", p.snapshots), ("fine_path", p.fine_path), ("context", p.context),
                                  ("policy", p.policy), ("costs", p.costs), ("brut", p.brut),
                                  ("chart", p.chart), ("tweet", p.tweet)) if v}

    def discard(self, mint: str) -> bool:
        """Arrête le suivi d'un coin (ex. coin mort juste après son rejet). Il est noté « mort » : exclu de
        l'onglet Analyse, mais gardé comme exemple négatif pour le score appris."""
        with self.lock:
            keys = [k for k in self.pending if k.split("|", 1)[0] == mint]
            for k in keys:
                p = self.pending.pop(k, None)
                if p is not None:
                    try:
                        with open(self.results_path, "a", encoding="utf-8") as fh:
                            fh.write(json.dumps({
                                "date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.t0)), "mint": p.mint,
                                "symbol": p.symbol, "decision": p.decision, "reasons": p.reasons, "profile": p.profile,
                                "source": p.source, "ref_mcap_usd": round(p.ref_mcap_usd or 0), "features": p.features,
                                "verdict": "mort", "checked_at": round(time.time()), **self._extra(p)},
                                ensure_ascii=False) + "\n")
                    except OSError:
                        pass
            if keys:
                self.dropped_dead += 1
                self._save_pending()
            return bool(keys)

    def status(self) -> dict:
        with self.lock:
            return {"en_attente": len(self.pending), "suivis": len(self.recent), "horizon_min": self.horizon_min,
                    "morts_ignores": self.dropped_dead,
                    "erreurs": list(self.errors)[-3:]}

    def outcome(self, mint: str) -> dict | None:
        return self.recent.get(mint)

    # ------------------------------------------------------------------ travail en tâche de fond
    def start(self):
        threading.Thread(target=self._run, name="suivi", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(3):
            try:
                self.process_due()
            except Exception as exc:                       # le suivi ne doit jamais arrêter le bot
                log.debug("suivi : %s", exc)

    def process_due(self, now: float | None = None, limit: int = 5):
        now = now or time.time()
        with self.lock:
            due = sorted((p for p in self.pending.values() if p.due <= now), key=lambda p: p.due)[:limit]
        for p in due:
            key = p.mint + "|" + p.decision
            try:
                res = self.measure(p)
            except Exception as exc:
                p.tries += 1
                self.errors.append(f"{p.symbol} : {str(exc)[:80]}")
                if p.tries >= MAX_TRIES:
                    res = {"verdict": "introuvable", "error": str(exc)[:120]}
                else:
                    p.due = now + 120 * p.tries
                    with self.lock:
                        self._save_pending()
                    continue
            entry = {"date": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p.t0)), "mint": p.mint,
                     "symbol": p.symbol, "decision": p.decision, "reasons": p.reasons, "profile": p.profile,
                     "source": p.source, "ref_mcap_usd": round(p.ref_mcap_usd or 0), "stop_pct": p.stop_pct,
                     "tp_multiple": p.tp_multiple, "horizon_min": self.horizon_min, "features": p.features,
                     "checked_at": round(time.time()), **res, **self._extra(p)}
            net = self._net(entry)
            if net is not None:
                entry["net"] = net
            try:
                with open(self.results_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                pass
            self._note_migrated(entry)
            with self.lock:
                self.recent[p.mint] = entry
                while len(self.recent) > 5000:                    # mémoire bornée
                    self.recent.pop(next(iter(self.recent)))
                self.pending.pop(key, None)
                self._save_pending()

    @staticmethod
    def _net(entry: dict) -> dict | None:
        """Résultat net (frais compris) si le bot avait acheté ce coin à sa décision, avec ses règles de sortie."""
        if not entry.get("policy") or not entry.get("costs") or entry.get("verdict") == "aberrant":
            return None
        try:
            from .replay import net_result
            return net_result(entry, entry["policy"], entry["costs"])
        except Exception as exc:                 # le suivi ne doit jamais s'arrêter pour ça
            log.debug("résultat net impossible pour %s : %s", entry.get("symbol"), exc)
            return None

    def measure(self, p: Pending) -> dict:
        pools = self._pools(p)
        if not pools:
            raise RuntimeError("aucun marché trouvé")
        limit = int(self.horizon_min) + 5
        candles: dict[int, list] = {}
        for addr in pools[:2]:                      # bonding curve + pool après migration
            data = self.client.get(f"/networks/solana/pools/{addr}/ohlcv/minute",
                                   params={"aggregate": 1, "limit": limit, "currency": "usd", "token": "base",
                                           "before_timestamp": int(p.t0 + self.horizon_min * 60 + 60)})
            for c in ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []:
                ts = int(c[0])
                if ts in candles:            # même minute sur deux marchés : on fusionne
                    o = candles[ts]
                    candles[ts] = [ts, o[1], max(o[2], c[2]), min(o[3], c[3]), c[4], o[5] + c[5]]
                else:
                    candles[ts] = [ts, *c[1:6]]
        end = p.t0 + self.horizon_min * 60 + 60
        rows = [c for c in candles.values() if c[0] <= end]
        return analyse_candles(rows, p.t0, p.ref_mcap_usd, p.stop_pct, p.tp_multiple)

    def _pools(self, p: Pending) -> list[str]:
        data = self.client.get(f"/networks/solana/tokens/{p.mint}/pools")
        pools = [((d.get("attributes") or {}).get("address")) for d in data.get("data") or []]
        pools = [a for a in pools if a]
        if not pools and p.curve_key:
            pools = [p.curve_key]
        return pools
