"""Profils de réglages : 5 profils renommables, chacun avec ses propres réglages.

Fichiers :
- config.yaml           réglages communs à tous les profils (mode, simulation, frais…)
- profils/profils.yaml  profil actif + noms
- profils/profil-N.yaml réglages du profil N (analyse, filtres, sorties, risque, mode Dark…)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

from .config import (GLOBAL_SECTIONS, PROFILE_SECTIONS, Config, ConfigError, build_config, is_claude_profile,
                     read_yaml, save_config)

log = logging.getLogger(__name__)

N_PROFILES = 5
MAX_NAME = 30


class ProfileStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.config_path = self.root / "config.yaml"
        self.dir = self.root / "profils"
        self.meta_path = self.dir / "profils.yaml"
        self.warnings: list[str] = []
        self._init()

    # ---------- création / migration ----------
    def _init(self):
        if self.meta_path.exists():
            return
        self.dir.mkdir(exist_ok=True)
        # Première fois : les réglages actuels (config.yaml) deviennent les 5 profils de départ
        base, _ = build_config(read_yaml(self.config_path))
        self.warnings += base.warnings
        for n in range(1, N_PROFILES + 1):
            save_config(base, self._profile_path(n), PROFILE_SECTIONS, f"Profil {n}")
        save_config(base, self.config_path, GLOBAL_SECTIONS, "Réglages communs à tous les profils")
        self._write_meta({"actif": 1, "noms": [f"Profil {n}" for n in range(1, N_PROFILES + 1)]})
        self.warnings.append("Profils créés : tes réglages actuels ont été copiés dans les 5 profils")

    def _profile_path(self, n: int) -> Path:
        return self.dir / f"profil-{n}.yaml"

    # ---------- méta ----------
    def _meta(self) -> dict:
        meta = read_yaml(self.meta_path)
        names = list(meta.get("noms") or [])
        names = (names + [f"Profil {n}" for n in range(len(names) + 1, N_PROFILES + 1)])[:N_PROFILES]
        active = meta.get("actif", 1)
        if not isinstance(active, int) or not 1 <= active <= N_PROFILES:
            active = 1
        return {"actif": active, "noms": [str(x) for x in names]}

    def _write_meta(self, meta: dict):
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text("# Profil actif et noms des profils\n" + yaml.safe_dump(meta, allow_unicode=True), encoding="utf-8")
        os.replace(tmp, self.meta_path)

    @property
    def active(self) -> int:
        return self._meta()["actif"]

    @property
    def names(self) -> list[str]:
        return self._meta()["noms"]

    def name(self, n: int) -> str:
        return self.names[n - 1]

    def _check(self, n) -> int:
        try:
            n = int(n)
        except (TypeError, ValueError):
            raise ConfigError("profil invalide") from None
        if not 1 <= n <= N_PROFILES:
            raise ConfigError("profil invalide")
        return n

    # ---------- réglages ----------
    def load(self, n: int | None = None) -> Config:
        """Réglages bruts du profil n (communs + profil), mis à jour si besoin."""
        n = self._check(n or self.active)
        data = read_yaml(self.config_path)
        data = {k: v for k, v in data.items() if k in GLOBAL_SECTIONS or k not in PROFILE_SECTIONS}
        data.update({k: v for k, v in read_yaml(self._profile_path(n)).items() if k not in GLOBAL_SECTIONS})
        cfg, needs_save = build_config(data)
        if needs_save:
            self.save(cfg, n)
        return cfg

    def save(self, cfg: Config, n: int):
        n = self._check(n)
        if is_claude_profile(self.name(n)):
            cfg.risk.paper_only = True          # profil de test de Claude : toujours en simulation
        save_config(cfg, self.config_path, GLOBAL_SECTIONS, "Réglages communs à tous les profils")
        save_config(cfg, self._profile_path(n), PROFILE_SECTIONS, f"Profil {n} — {self.name(n)}")

    def activate(self, n: int):
        meta = self._meta()
        meta["actif"] = self._check(n)
        self._write_meta(meta)

    def rename(self, n: int, name: str):
        n = self._check(n)
        name = " ".join(str(name or "").split())[:MAX_NAME]
        if not name:
            raise ConfigError("le nom ne peut pas être vide")
        meta = self._meta()
        meta["noms"][n - 1] = name
        self._write_meta(meta)
        self.save(self.load(n), n)      # met à jour l'en-tête du fichier

    def copy(self, src: int, dst: int):
        src, dst = self._check(src), self._check(dst)
        if src == dst:
            return
        self.save(self.load(src), dst)

    def summary(self) -> dict:
        meta = self._meta()
        out = []
        for n in range(1, N_PROFILES + 1):
            try:
                c = self.load(n)
                dark, paper, snipe = c.dark_enabled, c.risk.paper_only, c.snipe.enabled
            except ConfigError:
                dark = paper = snipe = False
            out.append({"n": n, "name": meta["noms"][n - 1], "dark": dark,
                        "paper_only": paper or is_claude_profile(meta["noms"][n - 1]),
                        "snipe": snipe})
        return {"active": meta["actif"], "profiles": out}
