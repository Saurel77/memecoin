"""Étape 1 vers un bot qui décide seul : un score appris sur sa propre expérience, en MODE FANTÔME.

- Portefeuilles gagnants : à partir du suivi après coup, le bot repère les portefeuilles qui achètent tôt,
  encore et encore, des coins qui atteignent ensuite l'objectif. Leur présence devient un signal.
- Score appris : une régression logistique (pur Python, aucune dépendance) estime, pour chaque coin,
  la probabilité qu'il atteigne l'objectif (x1,5) AVANT le stop, à partir de ce que le bot voyait au moment
  de décider. Réentraînée régulièrement sur les nouveaux résultats.
- Mode fantôme : le score est calculé et affiché pour chaque coin, et enregistré pour être évalué plus tard,
  mais il ne déclenche AUCUN achat. On compare d'abord ses choix à ceux des règles.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import defaultdict
from pathlib import Path

log = logging.getLogger(__name__)

MIN_ROWS = 150           # coins suivis minimum pour entraîner
MIN_WINS = 15            # dont gagnants minimum
MAX_ROWS = 6000          # on garde les plus récents (temps de calcul borné)
RETRAIN_SEC = 3 * 3600
SMART_REFRESH_SEC = 30 * 60
EARLY_WALLETS = 20       # premiers acheteurs mémorisés par coin

FEATURES = [
    # nom, fonction de transformation (None si la valeur manque)
    ("créateur %", lambda f: _log1p(f.get("dev_pct"))),
    ("bundlers %", lambda f: _log1p(f.get("bundle_pct"))),
    ("insiders %", lambda f: _log1p(f.get("insider_pct"))),
    ("acheteurs", lambda f: _log1p(f.get("buyers"))),
    ("achats", lambda f: _log1p(f.get("buys"))),
    ("volume SOL", lambda f: _log1p(f.get("volume"))),
    ("ratio achats/ventes", lambda f: None if f.get("ratio") is None else math.log(min(max(f["ratio"], 0.05), 50))),
    ("market cap", lambda f: None if not f.get("mcap_usd") else math.log(max(f["mcap_usd"], 100))),
    ("âge", lambda f: _log1p(f.get("age"))),
    ("portefeuilles gagnants", lambda f: _log1p(f.get("smart"))),
    ("portefeuilles liés %", lambda f: _log1p(f.get("linked_pct"))),
    ("portefeuilles récents %", lambda f: _log1p(f.get("fresh_pct"))),
    ("snipe", lambda f: 1.0 if f.get("snipe") else 0.0),
    ("migré", lambda f: 1.0 if f.get("migrated") else 0.0),
]


def _log1p(v):
    if v is None:
        return None
    try:
        return math.log1p(max(float(v), 0.0))
    except (TypeError, ValueError):
        return None


def _binom_tail(k: int, n: int, p: float) -> float:
    """P(X >= k) pour X ~ Binomiale(n, p)."""
    p = min(max(p, 1e-6), 1 - 1e-6)
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    # en logarithmes : math.comb(n, i) dépasse vite ce qu'un nombre à virgule peut contenir (portefeuilles avec
    # plus de ~1 000 coins : « int too large to convert to float », l'apprentissage s'arrêtait — vu le 23/12/2026)
    lp, lq = math.log(p), math.log(1 - p)
    terms = [math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * lp + (n - i) * lq
             for i in range(k, n + 1)]
    m = max(terms)
    return min(1.0, math.exp(m) * sum(math.exp(t - m) for t in terms))


def label(row: dict):
    v = row.get("verdict")
    if v == "gagnant":
        return 1
    if v in ("perdant", "mort"):
        return 0
    return None


# ---------------------------------------------------------------------------- régression logistique
class Model:
    def __init__(self, data: dict | None = None):
        d = data or {}
        self.mean = d.get("mean", [])
        self.std = d.get("std", [])
        self.w = d.get("w", [])
        self.info = d.get("info", {})

    @property
    def ready(self) -> bool:
        # un modèle entraîné avec une autre liste de variables (ancienne version) est ignoré jusqu'au réentraînement
        return bool(self.w) and len(self.w) == 2 * len(FEATURES) + 1

    def vector(self, f: dict) -> list[float]:
        """Valeurs standardisées + un indicateur « valeur absente » par variable."""
        out = []
        for i, (_, fn) in enumerate(FEATURES):
            try:
                v = fn(f)
            except Exception:
                v = None
            if v is None:
                out += [0.0, 1.0]
            else:
                m = self.mean[i] if self.mean else 0.0
                s = self.std[i] if self.std else 1.0
                out += [(v - m) / (s or 1.0), 0.0]
        return out + [1.0]                      # biais

    def predict(self, f: dict) -> float | None:
        if not self.ready:
            return None
        z = sum(a * b for a, b in zip(self.w, self.vector(f)))
        return 1 / (1 + math.exp(-max(min(z, 30), -30)))

    def to_dict(self) -> dict:
        return {"mean": self.mean, "std": self.std, "w": self.w, "info": self.info}


def _fit_stats(rows: list[dict]):
    mean, std = [], []
    for _, fn in FEATURES:
        vals = []
        for r in rows:
            try:
                v = fn(r["features"])
            except Exception:
                v = None
            if v is not None:
                vals.append(v)
        m = sum(vals) / len(vals) if vals else 0.0
        s = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)) if len(vals) > 1 else 1.0
        mean.append(m)
        std.append(s or 1.0)
    return mean, std


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Résout a·x = b (élimination de Gauss avec pivot partiel)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        if abs(m[c][c]) < 1e-12:
            continue
        for r in range(n):
            if r != c:
                k = m[r][c] / m[c][c]
                if k:
                    mr, mc = m[r], m[c]
                    for j in range(c, n + 1):
                        mr[j] -= k * mc[j]
    return [m[i][n] / m[i][i] if abs(m[i][i]) > 1e-12 else 0.0 for i in range(n)]


def train(rows: list[dict], l2: float = 1.0, iters: int = 12) -> Model:
    """Régression logistique par Newton (IRLS) avec pénalité L2."""
    mean, std = _fit_stats(rows)
    model = Model({"mean": mean, "std": std})
    xs = [model.vector(r["features"]) for r in rows]
    ys = [label(r) for r in rows]
    d = len(xs[0])
    w = [0.0] * d
    base = sum(ys) / len(ys)
    w[-1] = math.log(max(base, 1e-3) / max(1 - base, 1e-3))
    for _ in range(iters):
        grad = [0.0] * d
        hess = [[0.0] * d for _ in range(d)]
        for x, y in zip(xs, ys):
            z = sum(a * b for a, b in zip(w, x))
            p = 1 / (1 + math.exp(-max(min(z, 30), -30)))
            g, h = p - y, max(p * (1 - p), 1e-6)
            for i in range(d):
                xi = x[i]
                if xi:
                    grad[i] += g * xi
                    hi, hx = hess[i], h * xi
                    for j in range(i, d):
                        if x[j]:
                            hi[j] += hx * x[j]
        for i in range(d):
            for j in range(i):
                hess[i][j] = hess[j][i]
            if i < d - 1:                          # pas de pénalité sur le biais
                grad[i] += l2 * w[i]
                hess[i][i] += l2
        step = _solve(hess, grad)
        w = [a - b for a, b in zip(w, step)]
        if max(abs(s) for s in step) < 1e-5:
            break
    model.w = w
    return model


def auc(scores: list[float], ys: list[int]) -> float | None:
    pos = [s for s, y in zip(scores, ys) if y == 1]
    neg = [s for s, y in zip(scores, ys) if y == 0]
    if not pos or not neg:
        return None
    ranked = sorted(scores)
    rank = {}
    for i, s in enumerate(ranked):
        rank.setdefault(s, []).append(i + 1)
    avg = {s: sum(v) / len(v) for s, v in rank.items()}
    return (sum(avg[s] for s in pos) - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


# ---------------------------------------------------------------------------- l'apprenti
class Learner:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.outcomes_path = self.dir / "outcomes.jsonl"
        self.model_path = self.dir / "model.json"
        self.smart_path = self.dir / "smart_wallets.json"
        self.model = Model()
        self.smart: dict[str, dict] = {}          # portefeuille -> {n, gagnants, score}
        self.status: dict = {"etat": "en attente de données"}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        try:
            self.model = Model(json.loads(self.model_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        try:
            self.smart = json.loads(self.smart_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    # -------- utilisation par le moteur
    def smart_count(self, wallets) -> int:
        s = self.smart
        return sum(1 for w in wallets if w in s)

    def predict(self, features: dict) -> float | None:
        try:
            return self.model.predict(features)
        except Exception:
            return None

    # -------- données
    def _rows(self) -> list[dict]:
        rows = []
        try:
            with open(self.outcomes_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if label(r) is None or not isinstance(r.get("features"), dict):
                        continue
                    if (r.get("peak_x") or 0) > 500:            # données aberrantes
                        continue
                    rows.append(r)
        except OSError:
            pass
        return rows[-MAX_ROWS:]

    def refresh_smart(self, rows: list[dict] | None = None) -> dict:
        """Portefeuilles qui achètent tôt des coins gagnants bien plus souvent que la moyenne."""
        rows = rows if rows is not None else self._rows()
        if not rows:
            return {}
        base = sum(label(r) for r in rows) / len(rows)
        n, wins = defaultdict(int), defaultdict(int)
        for r in rows:
            y = label(r)
            for w in set((r.get("features") or {}).get("early_wallets") or []):
                n[w] += 1
                wins[w] += y
        smart = {}
        total = len(rows)
        cands = [w for w, k in n.items() if 5 <= k <= 0.3 * total]   # assez vus, mais pas présents partout
        alpha = min(0.01, 0.05 / max(len(cands), 1))                   # correction pour les tests multiples
        for w in cands:
            k = n[w]
            # le portefeuille gagne-t-il bien plus souvent que le hasard ? (test binomial, seuil strict car
            # des milliers de portefeuilles sont testés : sans ça, certains « gagneraient » par pure chance)
            if wins[w] >= 3 and wins[w] / k > base and _binom_tail(wins[w], k, base) < alpha:
                smart[w] = {"n": k, "gagnants": wins[w], "taux": round(wins[w] / k * 100)}
        with self.lock:
            self.smart = smart
        try:
            self.smart_path.write_text(json.dumps(smart), encoding="utf-8")
        except OSError:
            pass
        return smart

    def retrain(self) -> dict:
        rows = self._rows()
        self.refresh_smart(rows)
        wins = sum(label(r) for r in rows)
        st = {"coins": len(rows), "gagnants": wins, "min_coins": MIN_ROWS, "min_gagnants": MIN_WINS,
              "portefeuilles_gagnants": len(self.smart), "maj": time.strftime("%Y-%m-%d %H:%M")}
        if len(rows) < MIN_ROWS or wins < MIN_WINS:
            st["etat"] = "en apprentissage"
            self.status = st
            return st
        # évaluation honnête : entraîné sur les 75 % les plus anciens, testé sur les 25 % les plus récents
        cut = int(len(rows) * 0.75)
        test = rows[cut:]
        m_eval = train(rows[:cut])
        scores = [m_eval.predict(r["features"]) for r in test]
        ys = [label(r) for r in test]
        a = auc(scores, ys)
        # mesure honnête : les coins « mort » (rejetés puis figés) sont trop faciles à classer et gonflent l'AUC ;
        # la market cap seule sert de point de comparaison (le score doit au moins faire mieux qu'elle)
        alive = [(s, y, r) for s, y, r in zip(scores, ys, test) if r.get("verdict") != "mort"]
        a_alive = auc([s for s, _, _ in alive], [y for _, y, _ in alive])
        mc = [(r["features"].get("mcap_usd"), y) for _, y, r in alive if r["features"].get("mcap_usd")]
        a_mcap = auc([m for m, _ in mc], [y for _, y in mc])
        top = sorted(zip(scores, ys), reverse=True)[:max(1, len(test) // 5)]
        model = train(rows)
        model.info = {"coins": len(rows), "gagnants": wins, "auc_test": None if a is None else round(a, 3),
                      "auc_test_sans_morts": None if a_alive is None else round(a_alive, 3),
                      "auc_mcap_seule": None if a_mcap is None else round(a_mcap, 3),
                      "taux_base": round(wins / len(rows) * 100, 1),
                      "taux_top20": round(sum(y for _, y in top) / len(top) * 100, 1),
                      "entraine": time.strftime("%Y-%m-%d %H:%M"),
                      "poids": {name: round(model.w[2 * i], 3) for i, (name, _) in enumerate(FEATURES)}}
        with self.lock:
            self.model = model
        try:
            self.model_path.write_text(json.dumps(model.to_dict()), encoding="utf-8")
        except OSError:
            pass
        st.update({"etat": "actif (mode fantôme)", **model.info})
        self.status = st
        log.info("🧠 Score appris réentraîné : %d coins, AUC test %s (sans les coins morts : %s ; market cap seule : %s), "
                 "gagnants %s %% (top 20 %% des scores : %s %%)",
                 len(rows), model.info["auc_test"], model.info["auc_test_sans_morts"], model.info["auc_mcap_seule"],
                 model.info["taux_base"], model.info["taux_top20"])
        return st

    # -------- tâche de fond
    def start(self):
        threading.Thread(target=self._run, name="apprentissage", daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self):
        last_train = last_smart = 0.0
        self._stop.wait(20)                          # laisse le bot démarrer
        while not self._stop.is_set():
            now = time.time()
            try:
                if now - last_train > RETRAIN_SEC or (not self.model.ready and now - last_train > 1800):
                    last_train = last_smart = now
                    self.retrain()
                elif now - last_smart > SMART_REFRESH_SEC:
                    last_smart = now
                    self.refresh_smart()
            except Exception as exc:
                log.warning("Apprentissage impossible : %s", exc)
            self._stop.wait(60)

    def report(self, rows: list[dict] | None = None) -> dict:
        """Évaluation du mode fantôme : les coins notés AU MOMENT de la décision, comparés à ce qu'ils sont devenus."""
        rows = rows if rows is not None else self._rows()
        scored = [r for r in rows if (r.get("features") or {}).get("shadow_score") is not None]
        bins = [(0, 0.1, "< 10 %"), (0.1, 0.25, "10 – 25 %"), (0.25, 0.5, "25 – 50 %"), (0.5, 1.01, "≥ 50 %")]
        out = []
        for lo, hi, name in bins:
            grp = [r for r in scored if lo <= r["features"]["shadow_score"] < hi]
            w = sum(label(r) for r in grp)
            out.append({"tranche": name, "coins": len(grp), "gagnants": w,
                        "taux": round(w / len(grp) * 100, 1) if grp else None})
        bought = [r for r in rows if r.get("decision") == "ACHAT"]
        bw = sum(label(r) for r in bought)
        top_smart = sorted(self.smart.items(), key=lambda kv: (-kv[1]["gagnants"], -kv[1]["taux"]))[:10]
        return {**self.status, "tranches": out, "notes": len(scored),
                "regles": {"achats": len(bought), "gagnants": bw,
                           "taux": round(bw / len(bought) * 100, 1) if bought else None},
                "top_portefeuilles": [{"wallet": w, **v} for w, v in top_smart]}
