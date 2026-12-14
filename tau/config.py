"""Configuration loading. Config lives in ~/.config/tau/config.toml."""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "tau"
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "tau"
CONFIG_PATH = Path(os.environ.get("TAU_CONFIG", CONFIG_DIR / "config.toml"))

DEFAULTS: dict = {
    "ollama": {"url": "http://localhost:11434", "model": "qwen3:8b", "timeout": 300, "think": False},
    "schedule": {"watch_every_minutes": 10, "scan_every_hours": 2, "brief_time": "08:00"},
    "safety": {"auto_approve": [], "dry_run": False},
    "thresholds": {
        "disk_percent": 85,
        "cache_mb": 2000,
        "trash_mb": 1000,
        "journal_mb": 1000,
        "temp_c": 85,
        "battery_health_percent": 70,
        "memory_available_percent": 10,
        "journal_errors": 50,
        "downloads_old_mb": 2000,
    },
    "telegram": {"enabled": False, "token": "", "chat_id": 0},
    "ntfy": {"enabled": False, "url": ""},
    "obsidian": {"vault_path": "", "folder": "Tau"},
}


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load(path: Path | None = None) -> dict:
    path = Path(path) if path else CONFIG_PATH
    cfg = copy.deepcopy(DEFAULTS)
    if path.exists():
        with open(path, "rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    # Secrets may come from the environment instead of the file.
    if os.environ.get("TAU_TELEGRAM_TOKEN"):
        cfg["telegram"]["token"] = os.environ["TAU_TELEGRAM_TOKEN"]
    return cfg
