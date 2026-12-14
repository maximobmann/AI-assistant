"""The fixed list of things Tau is allowed to do to your PC.

The model never writes commands. It can only recommend one of these actions,
with parameters that a scanner (not the model) supplied. Every action runs
only after you approve it, unless you list its id in safety.auto_approve.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

UNIT_RE = re.compile(r"^[A-Za-z0-9@._:\\-]+\.(service|socket|timer|mount|path)$")


class ActionError(ValueError):
    pass


@dataclass
class Action:
    id: str
    title: str
    risk: str  # low | medium | high
    root: bool
    description: str
    argv: Callable[[dict], list[str]] | None = None
    func: Callable[[dict], str] | None = None
    validate: Callable[[dict], None] = field(default=lambda p: None)

    def describe(self, params: dict) -> str:
        if self.argv:
            cmd = " ".join(self.argv(params))
            return f"{'sudo ' if self.root else ''}{cmd}"
        return self.description


def _no_params(p: dict) -> None:
    if p:
        raise ActionError("this action takes no parameters")


def _validate_unit(p: dict) -> None:
    if set(p) != {"unit", "scope"}:
        raise ActionError("restart_unit needs exactly 'unit' and 'scope'")
    if p["scope"] not in ("system", "user"):
        raise ActionError("scope must be 'system' or 'user'")
    if not UNIT_RE.match(str(p["unit"])):
        raise ActionError(f"refusing odd unit name: {p['unit']!r}")


def _validate_days(p: dict) -> None:
    if set(p) - {"days"}:
        raise ActionError("clean_user_cache only takes 'days'")
    days = p.get("days", 14)
    if not isinstance(days, int) or days < 3:
        raise ActionError("days must be an integer >= 3")


def _clean_user_cache(p: dict) -> str:
    """Delete files in ~/.cache not modified for `days` days."""
    days = p.get("days", 14)
    root = Path.home() / ".cache"
    cutoff = time.time() - days * 86400
    freed = removed = 0
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            fp = os.path.join(dirpath, name)
            try:
                st = os.lstat(fp)
                if st.st_mtime < cutoff:
                    os.unlink(fp)
                    freed += st.st_size
                    removed += 1
            except OSError:
                pass
        if dirpath != str(root):
            try:
                os.rmdir(dirpath)  # only succeeds if now empty
            except OSError:
                pass
    return f"Removed {removed} files, freed {freed / 1e6:.0f} MB from ~/.cache"


def _restart_unit_argv(p: dict) -> list[str]:
    if p["scope"] == "user":
        return ["systemctl", "--user", "restart", p["unit"]]
    return ["systemctl", "restart", p["unit"]]


ACTIONS: dict[str, Action] = {
    a.id: a
    for a in [
        Action("clean_user_cache", "Clear old files from ~/.cache", "low", False,
               "Delete files in ~/.cache untouched for N days (apps rebuild them)",
               func=_clean_user_cache, validate=_validate_days),
        Action("empty_trash", "Empty the trash", "medium", False,
               "Permanently delete everything in the trash",
               argv=lambda p: ["gio", "trash", "--empty"], validate=_no_params),
        Action("vacuum_journal", "Shrink system logs to 500 MB", "low", True,
               "Delete the oldest journal logs",
               argv=lambda p: ["journalctl", "--vacuum-size=500M"], validate=_no_params),
        Action("dnf_clean", "Clear the package download cache", "low", True,
               "Remove cached downloaded packages",
               argv=lambda p: ["dnf", "clean", "packages"], validate=_no_params),
        Action("dnf_upgrade", "Install system updates", "medium", True,
               "Upgrade all system packages",
               argv=lambda p: ["dnf", "upgrade", "-y", "--refresh"], validate=_no_params),
        Action("dnf_autoremove", "Remove unneeded packages", "medium", True,
               "Remove packages that nothing depends on anymore",
               argv=lambda p: ["dnf", "autoremove", "-y"], validate=_no_params),
        Action("flatpak_update", "Update Flatpak apps", "low", False,
               "Update all Flatpak apps and runtimes",
               argv=lambda p: ["flatpak", "update", "-y", "--noninteractive"], validate=_no_params),
        Action("flatpak_remove_unused", "Remove unused Flatpak runtimes", "low", False,
               "Uninstall runtimes no app uses",
               argv=lambda p: ["flatpak", "uninstall", "--unused", "-y", "--noninteractive"],
               validate=_no_params),
        Action("restart_unit", "Restart a failed service", "medium", True,
               "Restart a systemd unit that failed",
               argv=_restart_unit_argv, validate=_validate_unit),
    ]
}


def get(action_id: str) -> Action:
    try:
        return ACTIONS[action_id]
    except KeyError:
        raise ActionError(f"unknown action {action_id!r}") from None


def needs_root(action_id: str, params: dict) -> bool:
    a = get(action_id)
    return a.root and not (action_id == "restart_unit" and params.get("scope") == "user")


def execute(action_id: str, params: dict, interactive: bool = False, dry_run: bool = False,
            timeout: int = 1800) -> tuple[bool, str]:
    """Run an action. Returns (ok, output).

    Root actions use `sudo -n` when non-interactive (the daemon), so they only
    work if you granted passwordless sudo for that exact command (see README).
    Otherwise Tau tells you to run `tau apply <id>` in a terminal.
    """
    a = get(action_id)
    a.validate(params)
    if dry_run:
        return True, f"[dry run] would run: {a.describe(params)}"
    if a.func:
        try:
            return True, a.func(params)
        except Exception as e:  # noqa: BLE001 - report any failure to the user
            return False, f"{type(e).__name__}: {e}"
    argv = a.argv(params)
    if needs_root(action_id, params):
        argv = ["sudo"] + ([] if interactive else ["-n"]) + argv
    try:
        r = subprocess.run(argv, capture_output=not interactive, text=True, timeout=timeout)
    except FileNotFoundError:
        return False, f"{argv[0]} is not installed"
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    out = "" if interactive else ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode != 0 and not interactive and "password is required" in out:
        return False, "needs your password: run it from a terminal with `tau apply <id>`"
    tail = "\n".join(out.splitlines()[-15:])
    return r.returncode == 0, tail or f"exit code {r.returncode}"
