import json
import time
import unittest
from unittest import mock

from tau import actions, agent, scanners
from tau.llm import LLMError
from tau.scanners import Finding
from tau.store import Store


class FakeLLM:
    def __init__(self, reply=None, fail=False):
        self.reply, self.fail, self.calls = reply, fail, []

    def chat_json(self, messages, schema):
        self.calls.append(messages)
        if self.fail:
            raise LLMError("down")
        return self.reply

    def chat(self, messages, **kw):
        self.calls.append(messages)
        return "ok"


def findings():
    return [
        Finding("journal:size", "warn", "System logs use 3.0 GB", "",
                [{"action": "vacuum_journal", "params": {}}]),
        Finding("unit:system:foo.service", "warn", "Service foo.service has failed", "",
                [{"action": "restart_unit", "params": {"unit": "foo.service", "scope": "system"}}]),
        Finding("boot", "info", "Boot took 20s"),
        # A scanner bug producing a bad candidate must be dropped, never offered.
        Finding("bad", "warn", "Bad", "", [{"action": "rm_rf", "params": {}}]),
    ]


class ActionTests(unittest.TestCase):
    def test_unknown_action_rejected(self):
        with self.assertRaises(actions.ActionError):
            actions.get("rm_rf")

    def test_unit_name_validated(self):
        a = actions.get("restart_unit")
        a.validate({"unit": "sshd.service", "scope": "system"})
        for bad in ("sshd.service; rm -rf ~", "../x.service", "sshd", "-x.service --now"):
            with self.subTest(bad=bad), self.assertRaises(actions.ActionError):
                a.validate({"unit": bad, "scope": "system"})
        with self.assertRaises(actions.ActionError):
            a.validate({"unit": "a.service", "scope": "root"})

    def test_no_param_actions_reject_params(self):
        with self.assertRaises(actions.ActionError):
            actions.get("dnf_upgrade").validate({"extra": "--nogpgcheck"})

    def test_dry_run_runs_nothing(self):
        with mock.patch("subprocess.run") as run:
            ok, out = actions.execute("dnf_upgrade", {}, dry_run=True)
        run.assert_not_called()
        self.assertTrue(ok)
        self.assertIn("sudo dnf upgrade", out)

    def test_root_action_uses_noninteractive_sudo(self):
        with mock.patch("subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            actions.execute("vacuum_journal", {})
        self.assertEqual(run.call_args[0][0][:2], ["sudo", "-n"])

    def test_user_unit_restart_skips_sudo(self):
        self.assertFalse(actions.needs_root("restart_unit", {"unit": "a.service", "scope": "user"}))


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.cfg = {"safety": {"auto_approve": [], "dry_run": True}}

    def test_model_can_only_pick_listed_candidates(self):
        llm = FakeLLM({"summary": "Mostly fine.", "tips": ["look at boot"],
                       "recommendations": [{"candidate": 1, "reason": "logs are big"},
                                           {"candidate": 99, "reason": "hallucinated"},
                                           {"candidate": 1, "reason": "dup"}]})
        r = agent.analyze(findings(), llm, self.store)
        self.assertEqual([p["action"] for p in r.new_proposals], ["vacuum_journal"])
        self.assertEqual(r.new_proposals[0]["reason"], "logs are big")
        prompt = llm.calls[0][1]["content"]
        self.assertNotIn("rm_rf", prompt)
        self.assertEqual(r.tips, ["look at boot"])

    def test_fallback_without_model(self):
        r = agent.analyze(findings(), FakeLLM(fail=True), self.store)
        self.assertFalse(r.used_llm)
        self.assertEqual({p["action"] for p in r.new_proposals}, {"vacuum_journal", "restart_unit"})

    def test_no_duplicate_pending_and_denied_not_repeated(self):
        agent.analyze(findings(), None, self.store)
        r2 = agent.analyze(findings(), None, self.store)
        self.assertEqual(r2.new_proposals, [])
        pid = self.store.pending()[0]["id"]
        agent.deny(self.store, pid)
        r3 = agent.analyze(findings(), None, self.store)
        self.assertNotIn(pid, [p["id"] for p in r3.new_proposals])
        self.assertEqual(len(self.store.pending()), 1)

    def test_apply_once_only(self):
        agent.analyze(findings(), None, self.store)
        pid = self.store.pending()[0]["id"]
        ok, out = agent.apply(self.store, pid, self.cfg)
        self.assertTrue(ok)
        self.assertIn("dry run", out)
        ok2, out2 = agent.apply(self.store, pid, self.cfg)
        self.assertFalse(ok2)
        self.assertIn("done", out2)

    def test_password_needed_keeps_fix_pending(self):
        agent.analyze(findings(), None, self.store)
        pid = self.store.pending()[0]["id"]
        cfg = {"safety": {"dry_run": False}}
        with mock.patch("tau.actions.execute",
                        return_value=(False, "needs your password: run `tau apply <id>`")):
            ok, out = agent.apply(self.store, pid, cfg)
        self.assertFalse(ok)
        self.assertIn(f"tau apply {pid}", out)
        self.assertEqual(self.store.get(pid)["status"], "pending")

    def test_resolved_problems_expire(self):
        agent.analyze(findings(), None, self.store)
        agent.analyze([Finding("boot", "info", "Boot took 20s")], None, self.store)
        self.assertEqual(self.store.pending(), [])

    def test_auto_approve(self):
        r = agent.analyze(findings(), None, self.store)
        cfg = {"safety": {"auto_approve": ["vacuum_journal"], "dry_run": True}}
        done = agent.auto_apply(self.store, cfg, r.new_proposals)
        self.assertEqual([p["action"] for p, _, _ in done], ["vacuum_journal"])

    def test_render(self):
        r = agent.analyze(findings(), None, self.store)
        text = agent.render(r, self.store.pending(), markdown=True)
        self.assertIn("Suggested fixes", text)
        self.assertIn("Boot took", text)


class ScannerTests(unittest.TestCase):
    T = {"disk_percent": 85, "cache_mb": 2000, "trash_mb": 1000, "journal_mb": 1000, "temp_c": 85,
         "battery_health_percent": 70, "memory_available_percent": 10, "journal_errors": 50,
         "downloads_old_mb": 2000}

    def test_parse_size(self):
        self.assertEqual(scanners.parse_size(" 1.5G in the file system."), 1_500_000_000)
        self.assertEqual(scanners.parse_size("24.0M"), 24_000_000)
        self.assertIsNone(scanners.parse_size("nothing"))

    def test_failed_units_parsed(self):
        def fake(argv, timeout=60):
            if "--failed" in argv:
                return (0, "● bluetooth.service loaded failed failed Bluetooth\n") if "--user" not in argv \
                    else (0, "")
            return (0, "some log")
        with mock.patch.object(scanners, "run", side_effect=fake):
            out = scanners.scan_failed_units(self.T)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].candidates[0]["params"], {"unit": "bluetooth.service", "scope": "system"})

    def test_updates_parsed(self):
        def fake(argv, timeout=60):
            if argv[0] == "dnf":
                return 100, "kernel-core.x86_64  6.12.1-200.fc41  updates\nfirefox.x86_64 133.0-1.fc41 updates\n"
            return None
        with mock.patch.object(scanners, "run", side_effect=fake), \
                mock.patch("shutil.which", return_value=None):
            out = scanners.scan_updates(self.T)
        self.assertEqual(out[0].title, "2 system updates available")
        self.assertIn("kernel", out[0].detail)

    def test_journal_errors_grouped(self):
        lines = "\n".join(f"usb 1-{i}: device not accepting address {i}" for i in range(60))
        def fake(argv, timeout=60):
            return (0, "Archived and active journals take up 200.0M in the file system.") \
                if "--disk-usage" in argv else (0, lines)
        with mock.patch.object(scanners, "run", side_effect=fake):
            out = scanners.scan_journal(self.T)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].severity, "warn")
        self.assertIn("60x", out[0].detail)

    def test_scan_all_survives_broken_scanner(self):
        def boom(t):
            raise RuntimeError("x")
        boom.__name__ = "scan_boom"
        with mock.patch.object(scanners, "SCANNERS", [boom]):
            out = scanners.scan_all(self.T)
        self.assertEqual(out[0].key, "error:scan_boom")


class DaemonTests(unittest.TestCase):
    def test_phone_approve_and_commands(self):
        from tau.daemon import Daemon
        store = Store(":memory:")
        cfg = {"safety": {"auto_approve": [], "dry_run": True},
               "telegram": {"enabled": False}, "ntfy": {"enabled": False},
               "schedule": {"scan_every_hours": 0, "brief_time": ""}}
        agent.analyze(findings(), None, store)
        pid = store.pending()[0]["id"]
        d = Daemon(cfg, FakeLLM(), store)
        d.notifier.telegram = tg = mock.Mock()
        d.handle({"callback_query": {"id": "c", "data": f"ok:{pid}"}})
        self.assertEqual(store.get(pid)["status"], "done")
        d.handle({"callback_query": {"id": "c", "data": "ok:; rm -rf"}})  # ignored
        d.handle({"message": {"text": "/fixes"}})
        d.handle({"message": {"text": "why is my laptop slow?"}})
        self.assertEqual(tg.send.call_args[0][0], "ok")


if __name__ == "__main__":
    unittest.main()
