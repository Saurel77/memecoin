"""Installe les dépendances seulement si requirements.txt a changé depuis la dernière fois.

Appelé automatiquement par « Lancer le bot.bat » à chaque démarrage.
"""
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
req = ROOT / "requirements.txt"
marker = Path(sys.prefix) / "memebot-requirements.sha256"

digest = hashlib.sha256(req.read_bytes()).hexdigest()
if marker.exists() and marker.read_text().strip() == digest:
    sys.exit(0)
print("Mise à jour des dépendances…")
code = subprocess.call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", str(req)])
if code == 0:
    marker.write_text(digest)
sys.exit(code)
