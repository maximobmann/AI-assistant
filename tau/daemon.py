"""Background service: always-on watching, scheduled checks, morning brief, phone chat.

Tau stays on until you turn him off (`tau off` or /off). The setting is saved,
so it survives restarts and reboots."""

from __future__ import annotations

import logging
import threading
import time

from . import agent, scanners, vault
from .llm import LLMError, Ollama
from .notify import Notifier, proposal_buttons
from .store import Store

log = logging.getLogger("tau.daemon")

HELP = """I'm Tau, watching your PC all the time.
/on – I keep watching (the default)
/off – I pause until you turn me back on
/status – am I on, and what's going on
/check – run a full check now
/fixes – list suggested fixes waiting for you
/history – what I've done lately
/help – this message
Anything else you type, I'll answer using what I know about your PC."""


class Daemon:
    def __init__(self, cfg: dict, llm: Ollama, store: Store):
        self.cfg, self.llm, self.store = cfg, llm, store
        self.notifier = Notifier(cfg)
        self.history: list[dict] = []
        self.check_lock = threading.Lock()
        self.stop = threading.Event()
        # Problems already messaged about, per kind of check, so each alerts only once.
        self.alerted_quick: set[str] = set()
        self.alerted_full: set[str] = set()
        self.wake = threading.Event()    # set by /on to check right away
        self.last_scan = self.last_watch = 0.0
        self.last_brief_day = ""

    # ------------------------------------------------------------ checks
    def run_check(self, brief: bool) -> None:
        if not self.check_lock.acquire(blocking=False):
            return  # a check is already running
        try:
            report = agent.check(self.cfg, self.llm, self.store)
            problems = {f.key: f for f in report.findings if f.severity in ("warn", "crit")}
            new = [f for k, f in problems.items()
                   if k not in self.alerted_full and k not in self.alerted_quick]
            self.alerted_full = set(problems)
            if not brief:  # the brief lists every problem anyway
                self._alert(new)
            done = agent.auto_apply(self.store, self.cfg, report.new_proposals)
            pending = self.store.pending()
            vault.write_report(self.cfg, agent.render(report, pending, markdown=True))
            if brief:
                self.notifier.send(agent.render(report, []), title="Tau morning brief")
            for p, ok, out in done:
                self.notifier.send(f"{'✅' if ok else '⚠️'} Auto-ran: {agent.describe_proposal(p)}\n{out}")
            # Ask about each new fix (and, for the brief, everything still waiting).
            ask = pending if brief else [p for p in report.new_proposals
                                         if self.store.get(p["id"])["status"] == "pending"]
            for p in ask:
                self.notifier.send(agent.describe_proposal(p), proposal_buttons(p["id"]))
        except Exception:  # noqa: BLE001 - keep the service alive
            log.exception("check failed")
        finally:
            self.check_lock.release()

    def watch(self) -> bool:
        """Quick check without the model. Alerts on problems that are new since last time.
        Returns True if a new problem showed up."""
        found = scanners.scan_all(self.cfg["thresholds"], scanners=scanners.QUICK_SCANNERS)
        problems = {f.key: f for f in found if f.severity in ("warn", "crit")}
        new = [f for k, f in problems.items()
               if k not in self.alerted_quick and k not in self.alerted_full]
        # Problems that went away are forgotten, so they alert again if they come back.
        self.alerted_quick = set(problems)
        self._alert(new)
        return bool(new)

    def _alert(self, findings: list) -> None:
        for f in findings:
            icon = "🔴" if f.severity == "crit" else "🟠"
            self.notifier.send(f"{icon} {f.title}\n{f.detail[:500]}".strip(), title="Tau alert")

    def tick(self, now: float | None = None) -> None:
        """One step of the always-on loop: brief, full check, or quick watch, whichever is due."""
        sched = self.cfg["schedule"]
        every = float(sched.get("scan_every_hours", 2)) * 3600
        watch_every = float(sched.get("watch_every_minutes", 10)) * 60
        brief_at = sched.get("brief_time", "")
        now = time.time() if now is None else now
        lt = time.localtime(now)
        today = time.strftime("%Y-%m-%d", lt)
        if brief_at and time.strftime("%H:%M", lt) >= brief_at and self.last_brief_day != today:
            self.last_brief_day, self.last_scan, self.last_watch = today, now, now
            self.run_check(brief=True)
        elif every > 0 and now - self.last_scan >= every:
            self.last_scan = self.last_watch = now
            self.run_check(brief=False)
        elif watch_every > 0 and now - self.last_watch >= watch_every:
            self.last_watch = now
            if self.watch():
                # Something new went wrong: get the model's take and any fixes right away.
                self.last_scan = now
                self.run_check(brief=False)

    def scheduler(self) -> None:
        brief_at = self.cfg["schedule"].get("brief_time", "")
        # Don't fire a brief just because the service (re)started late in the day.
        self.last_brief_day = time.strftime("%Y-%m-%d") if time.strftime("%H:%M") >= brief_at else ""
        was_active = None
        while not self.stop.is_set():
            active = self.store.is_active()  # re-read each time, so `tau off` works while running
            if active != was_active:
                log.info("Tau is %s", "on" if active else "off (paused)")
                if active:
                    self.last_scan = self.last_watch = 0.0  # just turned on: look right away
                was_active = active
            if active:
                try:
                    self.tick()
                except Exception:  # noqa: BLE001 - keep the loop alive
                    log.exception("scheduler tick failed")
            self.wake.wait(30)
            self.wake.clear()

    # ------------------------------------------------------------ phone
    def handle(self, u: dict) -> None:
        tg = self.notifier.telegram
        if "callback_query" in u:
            cq = u["callback_query"]
            verb, _, pid = cq.get("data", "").partition(":")
            if not pid.isdigit():
                return
            if verb == "ok":
                tg.answer_callback(cq["id"], "Working on it…")
                ok, out = agent.apply(self.store, int(pid), self.cfg)
                tg.send(f"{'✅ Done' if ok else '⚠️ Not done'} (#{pid})\n{out}")
            elif verb == "no":
                tg.answer_callback(cq["id"])
                tg.send(agent.deny(self.store, int(pid)))
            return
        text = (u.get("message") or {}).get("text", "").strip()
        if not text:
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            tg.send(HELP)
        elif cmd == "/on":
            self.store.set_active(True)
            self.wake.set()
            tg.send("👀 I'm on. Watching your PC; running a check now.")
        elif cmd == "/off":
            self.store.set_active(False)
            tg.send("😴 I'm off. No checks or alerts until you send /on. "
                    "I'll still answer if you message me.")
        elif cmd == "/status":
            tg.send(self.status())
        elif cmd == "/check":
            tg.send("Checking your PC… this takes a minute or two.")
            threading.Thread(target=self.run_check, kwargs={"brief": True}, daemon=True).start()
        elif cmd == "/fixes":
            pending = self.store.pending()
            if not pending:
                tg.send("No fixes waiting.")
            for p in pending:
                tg.send(agent.describe_proposal(p), proposal_buttons(p["id"]))
        elif cmd == "/history":
            h = self.store.history(10)
            tg.send("\n".join(f"#{p['id']} {p['action']}: {p['status']}" for p in h) or "Nothing yet.")
        else:
            try:
                tg.send(agent.chat(self.llm, self.store, self.history, text))
            except LLMError as e:
                tg.send(f"I can't reach the model right now: {e}")

    def status(self) -> str:
        on = self.store.is_active()
        scan = self.store.last_scan()
        lines = ["👀 On: watching your PC." if on else "😴 Off: paused. Send /on to resume."]
        if scan:
            mins = int((time.time() - scan["created"]) / 60)
            lines.append(f"Last full check: {mins} min ago. {scan['summary']}")
        lines.append(f"Fixes waiting: {len(self.store.pending())}")
        return "\n".join(lines)

    def poll(self) -> None:
        tg = self.notifier.telegram
        while not self.stop.is_set():
            try:
                for u in tg.updates():
                    self.handle(u)
            except Exception as e:  # noqa: BLE001 - network blips shouldn't kill the loop
                log.warning("telegram poll error: %s", e)
                self.stop.wait(15)

    def run(self) -> None:
        threading.Thread(target=self.scheduler, name="scheduler", daemon=True).start()
        if self.notifier.telegram:
            log.info("listening on Telegram")
            self.poll()
        else:
            log.info("no Telegram configured; running scheduled checks only")
            self.stop.wait()
