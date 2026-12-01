"""Regressions from the collection-rig handoff on November 30."""
import argparse
import contextlib
import io
import unittest
from unittest import mock

from test_janus import janus, project


class StartupAndFindings(unittest.TestCase):
    def test_codex_trust_requires_the_exact_new_tree_and_a_cleared_dialog(self):
        d, cfg = project()
        h = dict(cfg.hosts["here"], root=str(d))
        tree = str(d.resolve() / "worktrees/unit")
        folder, fresh = janus.prepare_remote_tree(cfg, "here", h, "unit", tree)
        self.assertEqual((folder, fresh), (tree, True))
        self.assertEqual(janus.prepare_remote_tree(cfg, "here", h, "unit", tree), (tree, False))
        screen = f"Folder access\n  {folder}\nTrust this folder?\n› 1. Trust and continue"
        with mock.patch("time.sleep"):
            for is_new, shown, ready in [(True, screen, True), (False, screen, False),
                                         (True, screen.replace(folder, folder + "-other"), False)]:
                send = mock.Mock()
                result = janus.past_dialogs(iter([shown, "OpenAI Codex · Update available", "OpenAI Codex · Update available"]).__next__, send,
                                            codex_folder=("here", tree), fresh=is_new)
                if ready:
                    self.assertIsNone(result)
                    send.assert_called_once_with("Enter")
                else:
                    self.assertIn("here", result); self.assertIn(tree, result)
                    send.assert_not_called()
            for after in (screen, "", None):
                send = mock.Mock()
                self.assertIn("did not clear", janus.past_dialogs(iter([screen, after]).__next__, send, tries=2,
                              codex_folder=("here", tree), fresh=True))
                send.assert_called_once_with("Enter")

    def test_board_answer_keeps_done_report_and_resumes_blocked_unit(self):
        d, cfg = project()
        u = {"name": "unit", "host": "here", "via": "tmux"}
        p = janus.report_path(cfg, u); p.parent.mkdir()
        with mock.patch.object(janus, "get_unit", return_value=(None, u)), mock.patch.object(janus, "cmd_resume") as resume:
            for q, state in enumerate(("DONE", "BLOCKED"), 1):
                report = f"VERDICT: {state}\nEvidence.\n".encode()
                p.write_bytes(report)
                janus.board(cfg, "post", "unit", "question", "result?")
                with contextlib.redirect_stdout(io.StringIO()):
                    rc, message = janus.cmd_answer(cfg, argparse.Namespace(id=f"q{q}", answer="verified"))
                self.assertEqual((rc, message), (0, [f"answered q{q}"]))
                if state == "DONE":
                    resume.assert_not_called(); self.assertEqual(p.read_bytes(), report)
                else:
                    self.assertIn("verified", resume.call_args.args[1].message)
            # The watcher still sees BLOCKED; the newer, authoritative remote report is DONE.
            u["host"] = "far"; cfg.hosts["far"] = {"ssh": "far", "root": "/r"}
            def copy_report(cmd, **kwargs):
                self.assertIn("far:/r/out/unit/REPORT.md", cmd)
                p.write_text("VERDICT: DONE\n")
                return 0, "", ""
            resume.reset_mock()
            with mock.patch.object(janus, "sh", copy_report), contextlib.redirect_stdout(io.StringIO()):
                janus.answer_unit(cfg, "unit", "q3", "verified")
            resume.assert_not_called()

    def test_watch_reports_elapsed_processing_including_unlocked_step(self):
        _, cfg = project()
        clock = [1000]
        def run(cfg, log, pre):
            with cfg.unlocked():
                clock[0] += 70
                janus.STEP_S["sync"] = 70
        with mock.patch.object(janus, "watch_step"), mock.patch.object(janus, "sync_ticker"), \
             mock.patch.object(janus, "read_remote"), mock.patch.object(janus, "watch_pass", run), \
             mock.patch.object(janus, "now", lambda: clock[0]):
            janus.cmd_watch(cfg, argparse.Namespace())
        self.assertIn("watcher processing elapsed 70 s; slowest: sync 70 s", cfg.f("watch.log").read_text())
        self.assertEqual(cfg.jget("watch_lock.json"), {"t": 1070, "held": 70, "slow": {"sync": 70}})

    def test_disk_advice_uses_only_eligible_cleanup_for_that_host(self):
        _, cfg = project()
        plan = [["disk", "here", "over budget", 5], ["cache", "far:/cache/old", "old", 10],
                ["cache", "here:/cache/kept", "old", 6]]
        cfg.jput("tidy.json", {"at": 1000, "plan": janus.apply_holds(cfg, plan, {"/cache/kept": {}})})
        msg = dict(janus.tidy_findings(cfg))["disk:here"]
        self.assertIn("no eligible", msg); self.assertIn(janus.ts(1000), msg); self.assertNotIn("janus tidy", msg)
        cfg.jput("tidy.json", {"at": 1000, "plan": plan})
        self.assertIn("janus tidy --dry-run", dict(janus.tidy_findings(cfg))["disk:here"])

    def test_only_support_root_panes_are_exempt_from_orphan_findings(self):
        _, cfg = project()
        tabs = []
        def herdr(*args):
            if args[:2] == ("tab", "list"): return {"tabs": tabs}
            if args[:2] == ("tab", "create"):
                label = args[args.index("--label") + 1]
                tabs.append({"tab_id": label, "label": label, "pane_count": 2})
                return {"root_pane": {"pane_id": label + "-root"}}
        with mock.patch.object(janus, "ws_id", return_value="ws"), mock.patch.object(janus, "herdr", herdr):
            janus.support_tabs(cfg, True)
            agents = {p: {"workspace_id": "ws", "tab_id": "status", "pane_id": p} for p in ("status-root", "split")}
            self.assertEqual(list(dict(janus.pane_findings(cfg, [], agents))), ["orphan:pane:split"])
