"""Write reports into an Obsidian vault (optional)."""

from __future__ import annotations

import time
from pathlib import Path


def write_report(cfg: dict, markdown: str) -> Path | None:
    o = cfg["obsidian"]
    if not o.get("vault_path"):
        return None
    vault = Path(o["vault_path"]).expanduser()
    if not vault.is_dir():
        return None
    folder = vault / o.get("folder", "Tau") / "PC Reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{time.strftime('%Y-%m-%d')}.md"
    stamp = time.strftime("%H:%M")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"\n\n<!-- {stamp} -->\n{markdown}\n")
    return path
