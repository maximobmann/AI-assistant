"""Background service: scheduled checks, morning brief, and phone chat."""

from __future__ import annotations

import logging
import threading
import time

from . import agent, vault
from .llm import LLMError, Ollama
from .notify import Notifier, proposal_buttons
from .store import Store

log = logging.getLogger("tau.daemon")

HELP = """I'm Tau, watching your PC.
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

    # ------------------------------------------------------------ checks
    def run_check(self, brief: bool) -> None:
        if not self.check_lock.acquire(blocking=False):
            return  # a check is already running
        try:
            report = agent.check(self.cfg, self.llm, self.store)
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

    def scheduler(self) -> None:
        every = float(self.cfg["schedule"]["scan_every_hours"]) * 3600
        brief_at = self.cfg["schedule"].get("brief_time", "")
        last_scan = 0.0
        # Don't fire a brief just because the service (re)started late in the day.
        last_brief_day = time.strftime("%Y-%m-%d") if time.strftime("%H:%M") >= brief_at else ""
        while not self.stop.is_set():
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            if brief_at and time.strftime("%H:%M", now) >= brief_at and last_brief_day != today:
                last_brief_day = today
                last_scan = time.time()
                self.run_check(brief=True)
            elif every > 0 and time.time() - last_scan >= every:
                last_scan = time.time()
                self.run_check(brief=False)
            self.stop.wait(30)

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
