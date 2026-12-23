"""Créateur de tous les coins connus (decisions.jsonl, outcomes.jsonl, historique.jsonl), lu dans leur bonding curve
(bot/creators.py, getMultipleAccounts par 100, RPC public gratuit) → data/createurs.json {mint: créateur}.

Usage : .venv\\Scripts\\python.exe tools\\createurs.py        (ne relit que les coins nouveaux)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from bot import creators as C            # noqa: E402

DATA = ROOT / "data"
OUT = DATA / "createurs.json"


def known_coins() -> dict[str, float]:
    return C.known_coins(DATA)


def load() -> dict[str, str | None]:
    return C.load_creators(DATA)


def build_index(creators: dict, coins: dict[str, float]) -> C.CreatorIndex:
    return C.build_index(DATA, creators, coins)


def status(profile: str = "claude") -> dict:
    """Où en est le signal fantôme (coins signalés jugés depuis son début, verdict quand il y en a 300)."""
    import historique as H
    cfg, _p = H.load_profile(profile)
    w = C.CreatorWatch(DATA, None, lambda: cfg)
    w.refresh()
    return w.state


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    from bot.history import PublicRpc
    coins = known_coins()
    have = load()
    todo = [m for m in coins if m not in have]
    print(f"{len(coins)} coins connus, {len(todo)} créateurs à lire ({(len(todo) + 99) // 100} appels)", flush=True)
    rpc = PublicRpc(min_interval=0.5)
    for i in range(0, len(todo), 1000):
        have.update(C.fetch_creators(rpc, todo[i:i + 1000]))
        OUT.write_text(json.dumps(have), encoding="utf-8")
        print(f"  {min(i + 1000, len(todo))}/{len(todo)}", flush=True)
    found = sum(1 for m in coins if have.get(m))
    per = {}
    for m in coins:
        c = have.get(m)
        if c:
            per[c] = per.get(c, 0) + 1
    multi = sum(1 for n in per.values() if n > 1)
    print(f"créateur trouvé pour {found}/{len(coins)} coins · {len(per)} créateurs · {multi} avec plusieurs coins "
          f"({sum(n for n in per.values() if n > 1)} coins)", flush=True)
    st = status()
    print(f"Signal fantôme : {st.get('suivi')} · évaluation : {(st.get('evaluation') or {}).get('verdict', 'pas encore')}")


if __name__ == "__main__":
    main()
