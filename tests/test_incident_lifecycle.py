"""Lifecycle regressions from the collection-rig November incidents."""
import argparse
import copy
import unittest
from unittest import mock

from test_janus import janus, project


class IncidentLifecycle(unittest.TestCase):
    def setUp(self):
        self.d, self.cfg = project()
        self.u = {"name": "sweep", "id": "u1", "host": "here", "model": "m",
                  "via": "tmux", "tmux": "janus-sweep@t", "started": 1}
        self.report = janus.report_path(self.cfg, self.u)
        self.report.parent.mkdir()
        self.hs = {"here": {"ok": True, "tmux": [self.u["tmux"]], "pueue": {"tasks": {}}}}
        self.bd = mock.Mock()
        self.bd.units.side_effect = lambda: [copy.deepcopy(self.u)]
        self.bd.save.side_effect = self.save

    def save(self, u):
        saved = copy.deepcopy(u)
        self.u.update(saved)
        for field in ("busy", "parked"):
            if field not in saved:
                self.u.pop(field, None)

    def findings(self):
        return dict(janus.unit_findings(self.cfg, self.hs, [self.u], {})[0])

    def test_01_state_next_command_and_owned_board_wait_resume_only_once(self):
        for state in ("**State / next command:** `WAITING here:708`", "- State: `WAITING here:708`",
                      "## State / next command\nWAITING here:708"):
            self.report.write_text(f"VERDICT: PENDING\n{state}\nPreviously here:707 failed\n")
            self.assertEqual(janus.waiting_line_jobs(self.cfg, self.u), ["here:708"])
        self.report.write_text("VERDICT: PENDING (here:708 running; previous here:707 failed)\n")
        card = self.cfg.p("board_dir", "board") / "agents/sweep.md"
        card.parent.mkdir(parents=True)
        fields = "- project: t\n- updated: 2026-11-29 10:14\n- state: waiting\n- step: waiting on here:708\n"
        card.write_text(fields.replace("project: t", "project: other"))
        self.assertNotIn("parked:sweep:finished", self.findings())
        self.u["started"] = 1700000000
        card.write_text(fields)
        task = {"status": {"Done": {"result": "Success"}}, "label": "unit:other@t"}
        self.hs["here"]["pueue"]["tasks"]["708"] = task
        self.assertNotIn("parked:sweep:finished", self.findings())
        task["label"] = "unit:sweep@t"
        card.write_text(fields.replace("2026", "2020"))
        self.assertNotIn("parked:sweep:finished", self.findings())
        card.write_text(fields)
        self.assertIn("parked:sweep:finished", self.findings())
        self.u["via"] = "pueue"
        with mock.patch.object(janus, "Beads", return_value=self.bd), mock.patch.object(janus, "park_tab"), \
                mock.patch.object(janus, "resume_unit", return_value="resumed") as wake, mock.patch.object(janus, "resume_message", return_value="results"):
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.u.pop("_park", None)
            self.findings()
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
        self.assertEqual(wake.call_count, 1)
        self.assertEqual(self.u["handled_jobs"], ["here:708"])
        self.report.write_text("State / next command: WAITING here:709 and here:710")
        self.u.update(parked={"jobs": ["here:709", "here:710"]}, _park=["here:709", "here:710"])
        for snapshot in (None, {"tasks": {"710": {"status": "Running"}}}):
            with self.subTest(snapshot=snapshot), mock.patch.object(janus, "Beads", return_value=self.bd), mock.patch.object(janus, "resume_unit") as wake:
                self.hs["here"]["pueue"] = snapshot
                janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
                wake.assert_not_called()
                self.assertEqual(self.u["handled_jobs"], ["here:708"])

    def test_02_dead_resume_new_owned_work_reconciles_without_another_prompt(self):
        self.u.update(parked={"jobs": ["here:1233"]}, busy={"op": "resume", "pid": 2**30, "at": 2})
        self.report.write_text("VERDICT: PENDING\nWAITING here:1236\n")
        self.hs["here"].update(tmux_busy=[self.u["tmux"]])
        task = {"label": "unit:sweep@other", "status": "Running", "group": "jobs"}
        self.hs["here"]["pueue"]["tasks"]["1236"] = task
        with mock.patch.object(janus, "Beads", return_value=self.bd), mock.patch.object(janus, "resume_unit") as wake:
            self.assertNotIn("--abort", self.findings()["unit:sweep:interrupted"])
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertIn("busy", self.u)
            task["label"] = "unit:sweep@t"
            self.findings()
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            wake.assert_not_called()
        self.assertNotIn("busy", self.u)
        self.assertNotIn("parked", self.u)
        self.assertEqual(self.u["handled_jobs"], ["here:1233"])

    def test_06_busy_footer_with_prompt_still_in_editor_is_not_delivery(self):
        from test_fix48 import TmuxAgents
        t = TmuxAgents()
        draft = t.HELD + "\n" + t.FOOT + " · esc to interrupt"
        sent, cmds, result = t.submit([t.IDLE] + [draft] * 10)
        self.assertIsInstance(result, janus.Err)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sum(cmd.endswith(" Enter") for cmd in cmds), 1)
        with self.subTest("the next pass checks this prompt"): self.check_later_pass()

    def test_09_interrupted_prestart_claim_can_release_slot_without_removing_files(self):
        self.u.update(via="starting", busy={"op": "launch", "phase": "preparing", "pid": 2**30, "at": 2})
        self.report.write_text("keep original work")
        self.assertIn("janus close sweep --abort", self.findings()["unit:sweep:interrupted"])
        janus.close_abort(self.cfg, self.bd, self.u)
        self.assertEqual(self.bd.run.call_args.args[:2], ("close", "u1"))
        self.assertEqual(self.report.read_text(), "keep original work")
        self.bd.reset_mock()
        self.u["busy"]["phase"] = "starting"
        self.assertNotIn("--abort", self.findings()["unit:sweep:interrupted"])
        with self.assertRaises(janus.Err):
            janus.close_abort(self.cfg, self.bd, self.u)
        self.bd.run.assert_not_called()
        with self.subTest("lost final save and ambiguous host"): self.check_lost_final_save()

    def check_lost_final_save(self):
        self.u.update(via="starting", run="sweep.1", busy={"op": "launch", "phase": "submitting",
                                                          "route": "pueue", "pid": 2**30, "at": 2})
        task = {"label": "sweep@t", "group": "agents", "status": "Running"}
        self.hs["here"]["pueue"]["tasks"] = {"7": task, "8": dict(task)}
        with mock.patch.object(janus, "Beads", return_value=self.bd):
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertEqual(self.u["via"], "starting")
            self.hs["here"]["ok"] = False
            self.hs["here"]["pueue"]["tasks"].pop("8")
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertEqual(self.u["via"], "starting")
            self.hs["here"]["ok"] = True
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
        self.assertEqual((self.u["via"], self.u["task"], self.u["run"]), ("pueue", 7, "sweep.1"))
        self.assertNotIn("busy", self.u)
        for route in ("tmux", "herdr"):
            with self.subTest(route=route), mock.patch.object(janus, "Beads", return_value=self.bd), \
                    mock.patch.object(janus, "herdr_agents", return_value={"sweep": {"pane_id": "p1", "agent_status": "working"}}):
                self.u.update(via="starting", pane="p1", busy={"op": "launch", "phase": "submitting", "route": route, "pid": 2**30})
                self.hs["here"]["tmux_busy"] = [self.u["tmux"]]
                janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
                self.assertEqual(self.u["via"], route)
                self.assertNotIn("busy", self.u)

    def check_later_pass(self):
        from test_fix48 import TmuxAgents
        self.u.update(_park=["here:3"], parked={"jobs": ["here:3"]})
        self.report.write_text("WAITING here:3")
        screens = []
        def screen(*args, **kwargs):
            return (0, screens.pop(0), "")
        with mock.patch.object(janus, "Beads", return_value=self.bd), mock.patch.object(janus, "resume_message", return_value="results"), \
                mock.patch.object(janus, "resume_unit", return_value="submitted") as wake, mock.patch.object(janus, "hrun", side_effect=screen):
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertNotIn("handled_jobs", self.u)
            first = "[janus] " + self.u["busy"]["ticket"]
            screens.extend([TmuxAgents.BUSY, TmuxAgents.QUEUED.replace("[janus] Your jobs finished", first),
                            TmuxAgents.SENT.replace("[janus] Your jobs finished", first)])
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertNotIn("handled_jobs", self.u)
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
            self.assertNotIn("handled_jobs", self.u)
            janus.tend_parked(self.cfg, self.hs, [self.u], lambda _: None)
        self.assertEqual(wake.call_count, 1)
        self.assertEqual(self.u["handled_jobs"], ["here:3"])

    def test_13_send_posts_once_and_explains_ended_herdr_recipient(self):
        self.u.update(via="herdr", pane="p1")
        args = argparse.Namespace(agent="sweep", text="read the updated limits")
        with mock.patch.object(janus, "get_unit", return_value=(self.bd, self.u)), \
                mock.patch.object(janus, "board", return_value=(0, "", "")) as board, \
                mock.patch.object(janus, "herdr", return_value={"agents": [{"name": "sweep", "pane_id": "p1", "agent_status": "done"}]}) as herdr:
            rc, lines = janus.cmd_send(self.cfg, args)
        self.assertEqual(rc, 0)
        self.assertIn("posted", " ".join(lines))
        self.assertIn("ended", " ".join(lines))
        self.assertIn("janus ", " ".join(lines))
        board.assert_called_once_with(self.cfg, "send", args.agent, args.text)
        self.assertEqual([c.args for c in herdr.call_args_list], [("agent", "list")])
