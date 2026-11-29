"""Watcher regressions from the 03:03 dispatch snapshot. All state belongs to temporary projects."""
import argparse
import os
import sys
import time
import unittest
from unittest import mock

from test_dispatch import World, out
from test_janus import host_probe, janus, project


class Overnight(unittest.TestCase):
    def setUp(self):
        self.root, self.cfg = project()
        self.world = World()
        self.world.patch(self)

    def test_acceptance_wakes_again_and_failed_delivery_can_retry_next_pass(self):
        cfg = self.cfg
        findings = [janus.finding("backlog:done:X1", "verify acceptance")]
        log = []
        with mock.patch.object(sys.modules["janus.watch"], "herdr", side_effect=[None, {}, {}]) as prompt:
            janus.wake_on_change(cfg, log.append, "pane", findings)
            self.assertFalse(cfg.f("last_wake").exists())
            janus.wake_on_change(cfg, log.append, "pane", findings)
            self.assertTrue(cfg.f("last_wake").exists())
            janus.wake_on_change(cfg, log.append, "pane", findings)
            os.utime(cfg.f("last_wake"), (time.time() - 601,) * 2)
            janus.wake_on_change(cfg, log.append, "pane", findings)
            self.assertEqual(prompt.call_count, 3)
            janus.wake_on_change(cfg, log.append, "pane", [])
            self.assertEqual(cfg.jget("woken.json")["keys"], [])

    def test_board_notification_in_standby_leaves_the_question_pending(self):
        cfg = self.cfg
        cfg.f("standby.json").write_text('{"reason":"owner said stop"}')
        cfg.f("pane").write_text("P")
        with mock.patch.object(janus, "board_questions", return_value=[("q1", "u", "", "question")]), \
             mock.patch.object(janus, "board_rows", return_value={}), mock.patch.object(janus, "herdr", return_value={}):
            janus.cmd_watch(cfg, argparse.Namespace(alert=True))
            self.assertFalse(cfg.jget("alerted.json"))
            cfg.f("standby.json").unlink()
            janus.cmd_watch(cfg, argparse.Namespace(alert=True))
            self.assertIn("q:q1", cfg.jget("alerted.json"))

    def test_terminal_block_and_answer_survive_a_failed_host_probe(self):
        cfg = self.cfg
        unit = {"name": "u", "item": "X1", "host": "removed", "via": "pueue", "model": "m"}
        report = janus.report_path(cfg, unit)
        report.parent.mkdir()
        report.write_text("VERDICT: BLOCKED\nWaiting for owner approval to land.\n")
        directions = janus.board_dir(cfg) / "to" / "u.md"
        directions.parent.mkdir(parents=True)
        directions.write_text("- 2026-11-28 02:06 [q389] Finish the branch. Owner decides landing.\n")
        findings, _ = janus.unit_findings(cfg, {}, [unit], {})
        key, reason = next(((k, t) for k, t in findings if k == "unblock:u"), ("", ""))
        self.assertIn("q389", reason)
        self.assertIn("X1", reason)
        self.assertIn(str(report), reason)
        self.assertTrue(janus.finding(key, reason).recur)

    def test_open_unit_on_removed_host_is_visible_on_first_pass(self):
        unit = {"name": "u", "item": "X1", "host": "removed", "via": "pueue", "model": "m"}
        findings, _ = janus.unit_findings(self.cfg, {}, [unit], {})
        self.assertIn("placement:open:u", dict(findings))
        unit["relaunched"] = "u-r2"
        findings, _ = janus.unit_findings(self.cfg, {}, [unit], {})
        self.assertNotIn("placement:open:u", dict(findings))

    def test_open_unit_on_host_with_unknown_queue_remains_actionable(self):
        unit = {"name": "u", "item": "X1", "host": "here", "via": "pueue", "model": "m"}
        p = host_probe(name="here")
        p["pueue"] = None
        findings, _ = janus.unit_findings(self.cfg, {"here": p}, [unit], {})
        self.assertIn("queue", dict(findings)["placement:open:u"])
        p["pueue"] = {"tasks": {}}
        findings, _ = janus.unit_findings(self.cfg, {"here": p}, [unit], {})
        self.assertNotIn("placement:open:u", dict(findings))

    def test_watcher_fills_an_authorized_ordinary_bead_and_stops_waking_once_covered(self):
        cfg, world = self.cfg, self.world
        cfg.c["fill"] = {"watcher": True}
        cfg.c["project"]["fallback_hosts"] = ["here"]  # the test permits redirecting the offline build here
        cfg.models["m"]["kind"] = "claude"
        cfg.route["normal"] = ["m"]
        cfg.hosts["here"].update(ram_gb=64, cores=8)
        cfg.f("pane").write_text("P")
        probes = {"here": host_probe(name="here")}
        for item in ("b-1", "b-2"):
            world.bead(item)
            out(janus.cmd_backlog, cfg, argparse.Namespace(action="set", args=[item, "hold=owner-review"]))
        brief = cfg.p("briefs", "briefs") / "work.md"
        brief.write_text("ITEM: b-1\nTEST-HOST: offline\nHOST-NEEDS: none\n")
        class Beads(world.beads()):
            def create(self, title, label, desc=""):
                i = super().create(title, label, desc)
                world.units.append({"id": i, "title": title, "name": title[5:]})
                return i
        prompts = []
        def herdr(*args):
            if args[:2] == ("pane", "list"): return {"panes": [{"pane_id": "P"}]}
            if args[:2] == ("agent", "get"): return {"agent": {"agent_status": "idle"}}
            if args[:2] == ("agent", "prompt") and args[2] == "P": prompts.append(args[-1])
            return {}
        def dispatch_check(cfg, **kwargs):
            findings = janus.backlog_findings(cfg, probes, world.units)
            return [janus.finding(k, t) for k, t in findings], "", probes, world.units
        log = []
        other_steps = ("heartbeat_beat", "board_alerts", "board_sync", "tend_parked", "tend_thrash",
                       "tend_tidy", "tend_cap", "tend_tabs", "orphan_jobs")
        noop = lambda *args, **kwargs: []
        with mock.patch.multiple(sys.modules["janus.watch"], run_check=dispatch_check, **dict.fromkeys(other_steps, noop)), \
             mock.patch.multiple(janus, Beads=Beads, probe_all=lambda cfg: probes, herdr=herdr, new_tab=lambda *a: ("worker", "tab"),
                                 past_dialogs=lambda *a, **kw: None, wait_shell=noop, herdr_screen=lambda *a: ("", ""),
                                 agent_res=noop, board=lambda *a, **kw: (0, "", ""), main_checkout=lambda cwd: False,
                                 sh=lambda *a, **kw: (0, "", "")):
            janus.watch_pass(cfg, log.append)
            self.assertEqual((world.units, prompts), ([], []))
            out(janus.cmd_backlog, cfg, argparse.Namespace(action="set", args=["b-1", "hold=off"]))
            janus.watch_pass(cfg, log.append)
            self.assertEqual([(u["item"], u["host"], u["build"]) for u in world.units], [("b-1", "here", "here")], log)
            generated = cfg.p("out", "out") / "work/work.md"
            self.assertIn("--host here", generated.read_text())
            self.assertIn("--needs none", generated.read_text())
            janus.watch_pass(cfg, log.append)
            self.assertEqual((len(world.units), prompts), (1, []), log)
