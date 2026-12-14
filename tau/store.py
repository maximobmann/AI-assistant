"""SQLite store for scans, proposals (suggested fixes) and their outcomes."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    findings TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    created REAL NOT NULL,
    finding_key TEXT NOT NULL,
    action TEXT NOT NULL,
    params TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | running | denied | done | failed | resolved
    result TEXT NOT NULL DEFAULT '',
    decided REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.lock, self.db:
            self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def is_active(self) -> bool:
        """Tau is on unless you turned it off (`tau off` or /off)."""
        return self.get_setting("active", "1") == "1"

    def set_active(self, on: bool) -> None:
        self.set_setting("active", "1" if on else "0")

    def add_scan(self, findings: list[dict], summary: str) -> int:
        with self.lock, self.db:
            cur = self.db.execute("INSERT INTO scans (created, findings, summary) VALUES (?,?,?)",
                                  (time.time(), json.dumps(findings), summary))
            return cur.lastrowid

    def last_scan(self) -> dict | None:
        row = self.db.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return None
        return {"id": row["id"], "created": row["created"],
                "findings": json.loads(row["findings"]), "summary": row["summary"]}

    def add_proposal(self, finding_key: str, action: str, params: dict, reason: str) -> int | None:
        """Insert a proposal unless the same fix is already pending. Returns new id or None."""
        p = json.dumps(params, sort_keys=True)
        with self.lock, self.db:
            dup = self.db.execute(
                "SELECT id FROM proposals WHERE action=? AND params=? AND status='pending'",
                (action, p)).fetchone()
            if dup:
                return None
            cur = self.db.execute(
                "INSERT INTO proposals (created, finding_key, action, params, reason) VALUES (?,?,?,?,?)",
                (time.time(), finding_key, action, p, reason))
            return cur.lastrowid

    def recently_denied(self, action: str, params: dict, days: float = 7) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM proposals WHERE action=? AND params=? AND status='denied' AND decided>?",
            (action, json.dumps(params, sort_keys=True), time.time() - days * 86400)).fetchone()
        return row is not None

    def get(self, pid: int) -> dict | None:
        row = self.db.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
        return _prop(row) if row else None

    def pending(self) -> list[dict]:
        return [_prop(r) for r in self.db.execute(
            "SELECT * FROM proposals WHERE status='pending' ORDER BY id")]

    def history(self, limit: int = 20) -> list[dict]:
        return [_prop(r) for r in self.db.execute(
            "SELECT * FROM proposals WHERE status!='pending' ORDER BY decided DESC LIMIT ?", (limit,))]

    def claim(self, pid: int) -> dict | None:
        """Atomically take a pending proposal so it can't run twice."""
        with self.lock, self.db:
            cur = self.db.execute("UPDATE proposals SET status='running' WHERE id=? AND status='pending'",
                                  (pid,))
            if cur.rowcount != 1:
                return None
        return self.get(pid)

    def finish(self, pid: int, status: str, result: str = "") -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE proposals SET status=?, result=?, decided=? WHERE id=?",
                            (status, result, time.time(), pid))

    def expire_stale(self, live_keys: set[str]) -> None:
        """Drop pending proposals whose problem no longer shows up in a scan."""
        with self.lock, self.db:
            rows = self.db.execute("SELECT id, finding_key FROM proposals WHERE status='pending'").fetchall()
            for r in rows:
                if r["finding_key"] not in live_keys:
                    self.db.execute("UPDATE proposals SET status='resolved', decided=? WHERE id=?",
                                    (time.time(), r["id"]))


def _prop(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["params"] = json.loads(d["params"])
    return d
