"""Fabrique une version publiable dans dist/ : memebot-app.zip, manifest.json et Memebot-Setup.exe.

    python outils/fabriquer.py --numero 12 --depot proprietaire/memebot

Lancé automatiquement par GitHub à chaque modification (voir .github/workflows/publier.yml).
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

R = Path(__file__).resolve().parents[1]
INTERDITS = {"config.yaml", "profils", "data", "mes-cles.txt", ".env"}
SECRET = re.compile(rb"api-key=[0-9a-f]{8}-[0-9a-f]{4}|github_pat_[A-Za-z0-9_]{20}|ghp_[A-Za-z0-9]{30}"
                    rb"|(?m:^(?:RPC_URL|JUPITER_API_KEY|PUMPPORTAL_API_KEY|WALLET_PRIVATE_KEY|MEMEBOT_SYNC_TOKEN)=[^\s]{8,})")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--numero", type=int, required=True)
    a.add_argument("--depot", required=True)
    a.add_argument("--donnees")
    a.add_argument("--sans-exe", action="store_true")
    a = a.parse_args()

    for p in R.rglob("*"):
        rel = p.relative_to(R)
        if p.is_file() and rel.parts[0] not in ("dist", ".git") and "__pycache__" not in rel.parts and SECRET.search(p.read_bytes()):
            sys.exit(f"ARRÊT : une clé semble présente dans {rel}")
    trouves = [n for n in INTERDITS if (R / "app" / n).exists()]
    if trouves:
        sys.exit(f"ARRÊT : ne doit pas être dans app/ : {trouves}")

    dist = R / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    app = dist / "app"
    shutil.copytree(R / "app", app, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-deps",
                           "--no-compile", "--target", str(app / "lib"), "--platform", "win_amd64",
                           "--python-version", "3.12", "--implementation", "cp", "--only-binary=:all:",
                           "-r", str(R / "app" / "requirements-appli.txt")])
    shutil.rmtree(app / "lib" / "bin", ignore_errors=True)
    version = f"{(R / 'app' / 'VERSION').read_text(encoding='utf-8').strip()}+{a.numero}"
    (app / "VERSION").write_text(version + "\n", encoding="utf-8")
    fiche = app / "appli" / "depot.json"
    fiche.write_text(json.dumps({"numero": a.numero, "depot": a.depot, "donnees": a.donnees or a.depot.split("/")[0] + "/memebot-donnees",
                                 "donnees_autre": a.depot + "-donnees",
                                 "fichiers": sorted(p.name for p in app.iterdir())}, indent=1), encoding="utf-8")

    z = dist / "memebot-app.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as f:
        for p in sorted(app.rglob("*")):
            if p.is_file():
                f.write(p, p.relative_to(app).as_posix())
    (dist / "manifest.json").write_text(json.dumps({
        "numero": a.numero, "version": version, "sha256": hashlib.sha256(z.read_bytes()).hexdigest(),
        "taille": z.stat().st_size}, indent=1), encoding="utf-8")
    if not a.sans_exe:
        subprocess.check_call(["makensis", "-V2", f"-DVERSION={version}", str(R / "installeur" / "memebot.nsi")])
    print(version, "->", ", ".join(f"{p.name} ({p.stat().st_size // 1024} Ko)" for p in dist.iterdir() if p.is_file()))


main()
