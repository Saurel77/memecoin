"""Lanceur de Memebot, volontairement minuscule : il n'est jamais remplacé par les mises à jour automatiques,
et répare l'installation si le PC s'est éteint au milieu d'une mise à jour."""
import json
import os
import runpy
import shutil
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
APP, ETAT, PRECEDENT = BASE / "app", BASE / "etat", BASE / "precedent"
os.environ["MEMEBOT_BASE"] = str(BASE)
ETAT.mkdir(exist_ok=True)
sys.dont_write_bytecode = True
if sys.stdout is None:                       # pythonw : pas de console
    sys.stdout = sys.stderr = (ETAT / "lanceur.log").open("a", encoding="utf-8")


def supprimer(p):
    if p.is_dir():
        shutil.rmtree(p)
    elif p.exists():
        p.unlink()


def reparer():
    fiche = ETAT / "echange.json"
    if not fiche.exists():
        return
    plan = json.loads(fiche.read_text(encoding="utf-8"))
    for n in plan["nouveaux"]:
        if n not in plan["anciens"]:
            supprimer(APP / n)
    for n in plan["anciens"]:
        if (PRECEDENT / n).exists():
            supprimer(APP / n)
            os.replace(PRECEDENT / n, APP / n)
    fiche.unlink()


code = 0
for _ in range(3):
    reparer()
    for m in [m for m in sys.modules if m == "appli" or m.startswith("appli.")]:
        del sys.modules[m]
    try:
        runpy.run_path(str(APP / "demarrage.py"), run_name="__main__")
        code = 0
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0
    if code != 75:                           # 75 : mise à jour installée (ou annulée), on relit le code
        break
    time.sleep(0.3)
sys.exit(code)
