"""Command line: `tau check`, `tau fixes`, `tau apply 3`, `tau chat`, `tau run`, `tau doctor`."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from . import agent, config, llm as llm_mod, notify, scanners, vault
from .store import Store


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tau", description="Local AI assistant that looks after your PC")
    ap.add_argument("--config", help="path to config.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check the PC and suggest fixes")
    c.add_argument("--no-llm", action="store_true", help="skip the model, use built-in rules")
    c.add_argument("--skip", default="", help="comma-separated checks to skip, e.g. updates,journal")
    sub.add_parser("scan", help="raw findings only (no model, nothing saved)")
    sub.add_parser("fixes", help="list fixes waiting for approval")
    a = sub.add_parser("apply", help="run a suggested fix (asks for sudo password if needed)")
    a.add_argument("id", type=int)
    d = sub.add_parser("deny", help="skip a suggested fix")
    d.add_argument("id", type=int)
    sub.add_parser("history", help="fixes run or skipped recently")
    sub.add_parser("chat", help="talk to Tau about your PC in the terminal")
    sub.add_parser("run", help="run the background service (phone + schedule)")
    sub.add_parser("on", help="turn Tau on: always watching (the default)")
    sub.add_parser("off", help="turn Tau off: no checks or alerts until `tau on`")
    sub.add_parser("status", help="is Tau on, is the service running, what's waiting")
    sub.add_parser("doctor", help="check that Ollama and phone messaging are set up")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = config.load(args.config)
    store = Store(config.DATA_DIR / "tau.db")
    llm = llm_mod.from_config(cfg)

    if args.cmd == "scan":
        for f in scanners.scan_all(cfg["thresholds"]):
            print(f"[{f.severity}] {f.title}")
            if f.detail:
                print("    " + f.detail.replace("\n", "\n    "))
        return 0

    if args.cmd == "check":
        skip = {s.strip() for s in args.skip.split(",") if s.strip()}
        print("Checking your PC…", file=sys.stderr)
        report = agent.check(cfg, None if args.no_llm else llm, store, skip)
        pending = store.pending()
        print(agent.render(report, pending))
        path = vault.write_report(cfg, agent.render(report, pending, markdown=True))
        if path:
            print(f"\nSaved to {path}")
        if pending:
            print("\nRun `tau apply <id>` to do a fix, or `tau deny <id>` to skip it.")
        return 0

    if args.cmd == "fixes":
        pending = store.pending()
        print("\n".join(agent.describe_proposal(p) for p in pending) or "No fixes waiting.")
        return 0

    if args.cmd == "apply":
        p = store.get(args.id)
        if not p or p["status"] != "pending":
            print(f"Fix #{args.id} isn't waiting for approval.")
            return 1
        print(agent.describe_proposal(p))
        if input("Run it? [y/N] ").strip().lower() != "y":
            return 1
        ok, out = agent.apply(store, args.id, cfg, interactive=True)
        print(("Done. " if ok else "Failed. ") + out)
        return 0 if ok else 1

    if args.cmd == "deny":
        print(agent.deny(store, args.id))
        return 0

    if args.cmd == "history":
        for p in store.history():
            print(f"#{p['id']} {p['action']} {p['params'] or ''}: {p['status']}  {p['result'][:100]}")
        return 0

    if args.cmd == "chat":
        history: list[dict] = []
        print("Ask me about your PC (Ctrl-D to quit). Run `tau check` first for fresh data.")
        while True:
            try:
                msg = input("you> ").strip()
            except EOFError:
                print()
                return 0
            if msg:
                try:
                    print("tau>", agent.chat(llm, store, history, msg))
                except llm_mod.LLMError as e:
                    print("error:", e)

    if args.cmd == "run":
        from .daemon import Daemon
        Daemon(cfg, llm, store).run()
        return 0

    if args.cmd in ("on", "off"):
        store.set_active(args.cmd == "on")
        if args.cmd == "on":
            print("👀 Tau is on and watching your PC.")
            if not _service_running():
                print("   (the background service isn't running: systemctl --user enable --now tau)")
        else:
            print("😴 Tau is off. No checks or alerts until you run `tau on` (or send /on).")
        return 0

    if args.cmd == "status":
        print(f"Tau is {'ON, watching' if store.is_active() else 'OFF (paused)'}")
        print(f"Background service: {'running' if _service_running() else 'not running'}")
        scan = store.last_scan()
        if scan:
            print(f"Last full check: {int((time.time() - scan['created']) / 60)} min ago")
        print(f"Fixes waiting: {len(store.pending())}")
        return 0

    if args.cmd == "doctor":
        return doctor(cfg, llm)
    return 1


def _service_running() -> bool:
    r = scanners.run(["systemctl", "--user", "is-active", "tau"], timeout=10)
    return bool(r) and r[1].strip() == "active"


def doctor(cfg: dict, llm: llm_mod.Ollama) -> int:
    ok = True
    print(f"Config: {config.CONFIG_PATH} ({'found' if config.CONFIG_PATH.exists() else 'missing, using defaults'})")
    try:
        models = llm.ping()
        has = any(m == llm.model or m.split(":")[0] == llm.model for m in models)
        print(f"Ollama: reachable; model {llm.model} {'installed' if has else 'NOT installed'}")
        if not has:
            print(f"   fix: ollama pull {llm.model}")
            ok = False
    except llm_mod.LLMError as e:
        print(f"Ollama: {e}\n   fix: sudo systemctl enable --now ollama")
        ok = False
    t = cfg["telegram"]
    if t.get("enabled"):
        if not t.get("token"):
            print("Telegram: enabled but no token")
            ok = False
        elif not t.get("chat_id"):
            try:
                print(f"Telegram: set chat_id in config. Chats that messaged your bot: "
                      f"{notify.chat_id_hint(t['token'])}")
            except Exception as e:  # noqa: BLE001
                print(f"Telegram: token check failed: {e}")
            ok = False
        else:
            notify.Telegram(t["token"], t["chat_id"]).send("👋 Tau is connected.")
            print("Telegram: sent a test message to your phone")
    else:
        print("Telegram: off (optional)")
    print("All good." if ok else "Fix the items above, then run `tau doctor` again.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
