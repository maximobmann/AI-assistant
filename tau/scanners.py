"""Read-only checks of the PC. Nothing in this file changes anything.

Each scanner returns a list of Findings. A finding may carry candidate
actions (from tau.actions) that would fix it; the model chooses among those.
Scanners tolerate missing tools: on a non-Fedora box they just find less.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

HOME = Path.home()


@dataclass
class Finding:
    key: str                 # stable id, e.g. "disk:/home"
    severity: str            # info | warn | crit
    title: str
    detail: str = ""
    candidates: list[dict] = field(default_factory=list)  # [{"action":..., "params":{...}}]

    def to_dict(self) -> dict:
        return asdict(self)


def run(argv: list[str], timeout: int = 60) -> tuple[int, str] | None:
    """Run a read-only command. None if the tool is missing or hangs."""
    if not shutil.which(argv[0]):
        return None
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "LC_ALL": "C"})
    except (subprocess.TimeoutExpired, OSError):
        return None
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def dir_size(path: Path, limit_s: float = 20.0) -> int:
    """Total bytes under path, skipping what we can't read. Gives up after limit_s."""
    total, start, stack = 0, time.monotonic(), [str(path)]
    while stack:
        if time.monotonic() - start > limit_s:
            break
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def mb(n: float) -> str:
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB"


_SIZE_RE = re.compile(r"([\d.]+)\s*([KMGT])i?B?\b", re.I)


def parse_size(text: str) -> int | None:
    m = _SIZE_RE.search(text)
    if not m:
        return None
    mult = {"K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)


# ---------------------------------------------------------------- scanners

def scan_disk(t: dict) -> list[Finding]:
    out, seen = [], set()
    for mount in ("/", str(HOME)):
        try:
            st = os.statvfs(mount)
        except OSError:
            continue
        dev = os.stat(mount).st_dev
        if dev in seen:
            continue
        seen.add(dev)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        pct = round(100 * (total - free) / total) if total else 0
        sev = "crit" if pct >= 95 else "warn" if pct >= t["disk_percent"] else "info"
        out.append(Finding(f"disk:{mount}", sev, f"Disk {mount} is {pct}% full",
                           f"{mb(free)} free of {mb(total)}"))
    return out


def scan_cache(t: dict) -> list[Finding]:
    size = dir_size(HOME / ".cache")
    sev = "warn" if size > t["cache_mb"] * 1e6 else "info"
    return [Finding("cache:user", sev, f"~/.cache uses {mb(size)}",
                    "App caches; files unused for 2+ weeks are safe to delete",
                    [{"action": "clean_user_cache", "params": {"days": 14}}] if sev == "warn" else [])]


def scan_trash(t: dict) -> list[Finding]:
    size = dir_size(HOME / ".local/share/Trash")
    if size < t["trash_mb"] * 1e6:
        return []
    return [Finding("trash", "warn", f"Trash holds {mb(size)}", "Emptying it is permanent",
                    [{"action": "empty_trash", "params": {}}])]


def scan_downloads(t: dict) -> list[Finding]:
    d = HOME / "Downloads"
    if not d.is_dir():
        return []
    cutoff = time.time() - 90 * 86400
    old = []
    try:
        for e in os.scandir(d):
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_mtime < cutoff:
                size = st.st_size if e.is_file(follow_symlinks=False) else dir_size(Path(e.path), 5)
                old.append((size, e.name))
    except OSError:
        return []
    total = sum(s for s, _ in old)
    if total < t["downloads_old_mb"] * 1e6:
        return []
    biggest = ", ".join(f"{n} ({mb(s)})" for s, n in sorted(old, reverse=True)[:5])
    # Deliberately no action: deleting your files is your call.
    return [Finding("downloads:old", "info", f"{mb(total)} in Downloads is over 90 days old",
                    f"Largest: {biggest}")]


def scan_journal(t: dict) -> list[Finding]:
    out = []
    r = run(["journalctl", "--disk-usage"])
    if r and r[0] == 0:
        size = parse_size(r[1].split("take up", 1)[-1]) or 0
        if size > t["journal_mb"] * 1e6:
            out.append(Finding("journal:size", "warn", f"System logs use {mb(size)}", "",
                               [{"action": "vacuum_journal", "params": {}}]))
    r = run(["journalctl", "-p", "3", "-b", "-q", "--no-pager", "-o", "cat"], timeout=60)
    if r and r[0] == 0:
        lines = [ln.strip() for ln in r[1].splitlines() if ln.strip()]
        if lines:
            # Collapse numbers so repeated errors group together.
            norm = Counter(re.sub(r"\d+", "N", ln)[:160] for ln in lines)
            top = "\n".join(f"{c}x {m}" for m, c in norm.most_common(5))
            sev = "warn" if len(lines) >= t["journal_errors"] else "info"
            out.append(Finding("journal:errors", sev, f"{len(lines)} errors logged since boot",
                               f"Most common:\n{top}"))
    return out


def scan_failed_units(t: dict) -> list[Finding]:
    out = []
    for scope, extra in (("system", []), ("user", ["--user"])):
        r = run(["systemctl", *extra, "--failed", "--no-legend", "--plain"])
        if not r or r[0] != 0:
            continue
        for line in r[1].splitlines()[:5]:
            parts = [w for w in line.split() if w not in ("●", "*")]
            if not parts:
                continue
            unit = parts[0].lstrip("●*")
            out.append(Finding(f"unit:{scope}:{unit}", "warn", f"Service {unit} has failed ({scope})",
                               _unit_log(unit, extra),
                               [{"action": "restart_unit", "params": {"unit": unit, "scope": scope}}]))
    return out


def _unit_log(unit: str, extra: list[str]) -> str:
    r = run(["journalctl", *extra, "-u", unit, "-n", "8", "--no-pager", "-q", "-o", "cat"])
    return r[1].strip()[-800:] if r else ""


def scan_updates(t: dict) -> list[Finding]:
    out = []
    r = run(["dnf", "check-update", "-q"], timeout=180)
    if r and r[0] == 100:  # dnf: 100 means updates are available
        pkgs = [ln for ln in r[1].splitlines() if len(ln.split()) == 3 and "." in ln.split()[0]]
        has_kernel = any("kernel" in p.split()[0] for p in pkgs)
        out.append(Finding("updates:dnf", "warn", f"{len(pkgs)} system updates available",
                           "Includes a kernel update" if has_kernel else "",
                           [{"action": "dnf_upgrade", "params": {}}]))
    if shutil.which("flatpak"):
        r = run(["flatpak", "remote-ls", "--updates", "--columns=application"], timeout=120)
        if r and r[0] == 0:
            n = len([ln for ln in r[1].splitlines() if ln.strip()])
            if n:
                out.append(Finding("updates:flatpak", "info", f"{n} Flatpak updates available", "",
                                   [{"action": "flatpak_update", "params": {}},
                                    {"action": "flatpak_remove_unused", "params": {}}]))
    for d in ("/var/cache/libdnf5", "/var/cache/dnf"):
        if Path(d).is_dir():
            size = dir_size(Path(d))
            if size > 1e9:
                out.append(Finding("cache:dnf", "info", f"Package cache uses {mb(size)}", "",
                                   [{"action": "dnf_clean", "params": {}}]))
            break
    return out


def scan_memory(t: dict) -> list[Finding]:
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError):
        return []
    total, avail = info.get("MemTotal", 0), info.get("MemAvailable", 0)
    swap_used = info.get("SwapTotal", 0) - info.get("SwapFree", 0)
    pct = round(100 * avail / total) if total else 100
    top = ""
    r = run(["ps", "-eo", "comm,%mem,%cpu", "--sort=-%mem"])
    if r and r[0] == 0:
        top = "Top memory users:\n" + "\n".join(r[1].splitlines()[1:6])
    sev = "warn" if pct < t["memory_available_percent"] else "info"
    return [Finding("memory", sev, f"{pct}% of RAM available ({mb(avail)} of {mb(total)})",
                    f"Swap in use: {mb(swap_used)}\n{top}")]


def scan_temps(t: dict) -> list[Finding]:
    out = []
    for hw in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        try:
            name = (hw / "name").read_text().strip()
            temps = [int(p.read_text()) / 1000 for p in hw.glob("temp*_input")]
        except (OSError, ValueError):
            continue
        if temps and max(temps) >= t["temp_c"]:
            out.append(Finding(f"temp:{name}", "warn", f"{name} is running hot: {max(temps):.0f}°C",
                               "Check fans/dust, or what's using the CPU/GPU"))
    return out


def scan_battery(t: dict) -> list[Finding]:
    out = []
    for bat in Path("/sys/class/power_supply").glob("BAT*"):
        for pre in ("energy", "charge"):
            try:
                full = int((bat / f"{pre}_full").read_text())
                design = int((bat / f"{pre}_full_design").read_text())
            except (OSError, ValueError):
                continue
            if design:
                health = round(100 * full / design)
                sev = "warn" if health < t["battery_health_percent"] else "info"
                out.append(Finding(f"battery:{bat.name}", sev, f"Battery health is {health}%",
                                   "Capacity compared with when it was new"))
            break
    return out


def scan_boot(t: dict) -> list[Finding]:
    r = run(["systemd-analyze"])
    if not r or r[0] != 0:
        return []
    m = re.search(r"=\s*([\dmin.\s]+s)\s*$", r[1].splitlines()[0])
    blame = run(["systemd-analyze", "blame", "--no-pager"])
    slow = "\n".join(ln.strip() for ln in blame[1].splitlines()[:5]) if blame and blame[0] == 0 else ""
    return [Finding("boot", "info", f"Boot took {m.group(1).strip() if m else '?'}",
                    f"Slowest startup services:\n{slow}")]


SCANNERS = [scan_disk, scan_cache, scan_trash, scan_downloads, scan_journal,
            scan_failed_units, scan_updates, scan_memory, scan_temps, scan_battery, scan_boot]


# Cheap checks (no network, no big directory walks) for the frequent watch loop.
QUICK_SCANNERS = [scan_disk, scan_memory, scan_temps, scan_failed_units, scan_battery]


def scan_all(thresholds: dict, skip: set[str] | None = None,
             scanners: list | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for s in scanners or SCANNERS:
        if skip and s.__name__.removeprefix("scan_") in skip:
            continue
        try:
            findings.extend(s(thresholds))
        except Exception as e:  # noqa: BLE001 - one broken check must not kill the scan
            findings.append(Finding(f"error:{s.__name__}", "info", f"{s.__name__} failed", str(e)))
    order = {"crit": 0, "warn": 1, "info": 2}
    return sorted(findings, key=lambda f: order.get(f.severity, 3))
