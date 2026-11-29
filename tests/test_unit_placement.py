"""Unit placement against fake probes and the coordinator's cached host profiles."""
import argparse
from unittest import TestCase, mock

from test_dispatch import World, out
from test_janus import janus, project, host_probe
from test_sched import facts


class UnitPlacement(TestCase):
    def setUp(self):
        self.d, self.cfg = project('[hosts.worker]\nssh = "worker"\nroot = "/worker"\nram_gb = 64\ncores = 8\n')
        self.cfg.c["project"]["fallback_hosts"] = ["here", "worker"]
        self.cfg.hosts["here"].update(ram_gb=64, cores=8)
        self.hs = {n: host_probe(name=n) for n in self.cfg.hosts}
        self.cfg.jput(janus.FACTS, {"here": facts("mac", "aarch64"), "worker": facts("linux", "x86_64", devices=["usb"])})
        self.brief = self.d / ".janus/briefs/work.md"
        self.brief.write_text("TEST-HOST: worker; real git worktree cut from main\n")
        self.a = argparse.Namespace(host=None, test_host=None, unit="work", kind="implement")

    def choose(self, mc=None, **kwargs):
        return janus.choose(self.cfg, self.a, self.brief, mc or {}, [], self.hs, **kwargs)

    def test_preferred_host_can_be_missing_full_gone_or_unconfigured(self):
        for reason in ("unknown", "unknown queue", "full", "gone", "returning", "retired"):
            with self.subTest(reason=reason):
                self.hs["worker"] = host_probe(name="worker")
                self.cfg.jput(janus.MARKS, {})
                self.a.host = self.a.test_host = "worker"
                if reason == "unknown": self.hs.pop("worker")
                if reason == "unknown queue": self.hs["worker"].pop("pueue")
                if reason == "full": self.hs["worker"]["cap_pause"] = "pressure"
                if reason in ("gone", "returning"): self.cfg.jput(janus.MARKS, {"worker": {"mark": reason}})
                if reason == "retired": self.a.host = self.a.test_host = "obsolete"
                if reason == "full":
                    with self.assertRaises(janus.PlacementError) as err: self.choose()
                    self.assertTrue(err.exception.waiting_capacity)
                    continue
                agent, build, why = self.choose()
                self.assertEqual((agent, build), ("here", "here"))
                for host in ("here", self.a.host): self.assertIn(host, why)

    def test_an_outage_observed_after_the_placement_probe_wins(self):
        self.a.host = self.a.test_host = "worker"
        self.hs["worker"]["observed_at"] = 100
        self.cfg.jput("hosts.json", {"worker": 110})
        self.assertEqual(self.choose()[:2], ("here", "here"))
        self.hs["worker"]["observed_at"] = 120
        self.assertEqual(self.choose()[:2], ("worker", "worker"))

    def test_needs_apply_to_actual_build_lane_even_with_a_host_preference(self):
        self.brief.write_text("TEST-HOST: here\nHOST-NEEDS: device=usb\n")
        self.a.host = "here"
        with self.assertRaisesRegex(janus.PlacementError, "no device usb"): self.choose({"hosts": ["here"]})
        self.brief.write_text("HOST-NEEDS: device=usb\n")
        self.assertEqual(self.choose({"hosts": ["here"]})[:2], ("here", "worker"))
        self.a.host = "worker"
        self.assertEqual(self.choose({"hosts": ["worker"]})[:2], ("worker", "worker"))
        self.hs["worker"]["ok"] = False
        with self.assertRaises(janus.PlacementError) as err: self.choose()
        self.assertIn("device usb", str(err.exception))
        self.assertIn("worker", str(err.exception))

    def test_try_another_agent_after_brief_refusal_or_max(self):
        def preflight(n):
            if n == "worker": raise janus.Err("cannot reach a path")
        self.assertEqual(self.choose(feasibility=preflight)[:2], ("here", "worker"))
        self.assertEqual(self.choose(exclude={"worker": "--max 1 reached"})[:2], ("here", "worker"))

    def test_named_rule_and_sticky_placement_keep_host_needs(self):
        self.brief.write_text("HOST-NEEDS: device=usb\n")
        self.cfg.c["placement"] = {"^work": "here"}
        self.assertEqual(self.choose()[1], "worker")
        self.cfg.c["placement"].clear()
        sticky = self.cfg.p("out", "out") / "linux-host" / "work"
        sticky.parent.mkdir(parents=True); sticky.write_text("here")
        self.assertEqual(self.choose()[1], "worker")

    def test_named_rule_and_sticky_host_failure_report_the_substitution(self):
        self.brief.write_text("ok\n")
        self.hs["worker"]["ok"] = False
        self.cfg.c["placement"] = {"^work": "worker"}
        hn, b, why = self.choose()
        self.assertEqual((hn, b), ("here", "here"))
        self.assertIn("[placement] worker", why)
        self.cfg.c["placement"].clear()
        sticky = self.cfg.p("out", "out") / "linux-host" / "work"
        sticky.parent.mkdir(parents=True); sticky.write_text("worker")
        hn, b, why = self.choose()
        self.assertEqual((hn, b), ("here", "here"))
        self.assertIn("sticky host worker", why)

    def test_manual_launch_tries_local_after_the_preferred_remotes_tree_is_refused(self):
        World().patch(self)
        self.cfg.run.dry = True
        self.cfg.prov["local-test"] = {"enabled": True}
        self.cfg.models["client"] = {"kind": "codex", "provider": "local-test"}
        self.cfg.route["normal"] = ["client"]
        a = argparse.Namespace(unit="work", kind="implement", tier="normal", model=None, brief=str(self.brief),
                               host="worker", test_host="here", of=None, cwd=None, allow_main=True, item=None,
                               report=None, resume_of=None, budget=None)
        def probe(cfg):
            self.assertTrue(cfg.run.ro)
            return self.hs
        with mock.patch.object(janus, "probe_all", side_effect=probe), mock.patch.object(janus, "board", return_value=(0, "", "")), mock.patch.object(janus, "herdr", return_value=None):
            _, message = out(janus.cmd_launch, self.cfg, a)
        self.assertEqual(a.placed_host, "here")
        self.assertIn("model=client host=here builds on here", message)
        self.assertIn("project root", message)
        self.assertFalse(self.cfg.f(janus.MANUAL_PLACEMENTS).exists())

    def test_remote_preflight_releases_writer_and_a_new_claim_wins(self):
        import fcntl
        w = World(); w.patch(self)
        a = argparse.Namespace(unit="work", kind="implement", tier="normal", model="m", brief=str(self.brief),
                               host="worker", test_host=None, of=None, cwd=str(self.d), allow_main=True, item=None,
                               report=None, resume_of=None, budget=None, probes=self.hs)
        def preflight(*args):
            with self.cfg.f("write.lock").open("a") as competing:
                fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            w.units.append({"id": "id", "name": "work", "kind": "implement", "host": "here"})
            return "ok", [], []
        with self.cfg.writer(), mock.patch.object(janus, "brief_plan", side_effect=preflight):
            with self.assertRaisesRegex(janus.Err, "already launched"): janus.cmd_launch(self.cfg, a)
        self.assertFalse(w.writes)

    def test_read_only_discovered_facts_are_used_without_persisting_them(self):
        self.cfg.run.ro = True
        self.cfg.f(janus.FACTS).unlink()
        self.brief.write_text("HOST-NEEDS: device=usb\n")
        with mock.patch.object(janus, "discover", side_effect=lambda n, h: facts("linux", "x86_64", devices=["usb"] if n == "worker" else [])), \
             mock.patch.object(janus, "probe", side_effect=lambda n, h, **kw: self.hs[n]):
            self.hs = janus.probe_all(self.cfg)
        self.assertEqual(self.choose()[1], "worker")
        self.assertFalse(self.cfg.f(janus.FACTS).exists())

    def test_default_project_root_uses_only_local_builds(self):
        self.brief.write_text("TEST-HOST: worker\n")
        with self.assertRaisesRegex(janus.PlacementError, "explicit worktree"):
            self.choose({"hosts": ["here"]}, split_build=False)
        self.brief.write_text("HOST-NEEDS: none\n")
        hn, b, why = self.choose({"hosts": ["here"]}, split_build=False)
        self.assertEqual((hn, b), ("here", "here"))
        h = janus.brief_header(self.cfg, "here", self.cfg.hosts["here"], "work", self.d, True, implicit_project_root=True)
        self.assertIn("JANUS_LOCAL_TREE_ONLY=1 janus run", h)

    def test_waiting_for_capacity_excludes_preference_or_capability_failures(self):
        for p in self.hs.values(): p["cap_pause"] = "pressure"
        self.brief.write_text("no preference")
        with self.assertRaises(janus.PlacementError) as err: self.choose()
        self.assertTrue(err.exception.waiting_capacity)
        self.a.host = "worker"
        with self.assertRaises(janus.PlacementError) as err: self.choose()
        self.assertFalse(err.exception.waiting_capacity)
        self.a.host = None
        self.brief.write_text("HOST-NEEDS: device=missing\n")
        with self.assertRaises(janus.PlacementError) as err: self.choose()
        self.assertFalse(err.exception.waiting_capacity)

    def test_generated_local_command_preserves_needs(self):
        for brief, want in (("HOST-NEEDS: device=usb,linux\n", "device=usb,linux"), ("", "none")):
            h = janus.brief_header(self.cfg, "here", self.cfg.hosts["here"], "work", self.d, True, build="worker", brief_text=brief)
            self.assertIn("--host worker", h)
            self.assertIn("--needs " + want, h)

    def test_manual_refusal_is_rechecked_and_never_launches_anything(self):
        self.w = World(); self.w.patch(self)
        self.a = argparse.Namespace(**{**vars(self.a), "model": "m", "tier": "normal", "brief": str(self.brief),
                                       "of": None, "item": "X1", "budget": None, "cwd": str(self.d), "allow_main": True,
                                       "report": None, "resume_of": None, "probes": self.hs})
        self.brief.write_text("TEST-HOST: worker\nHOST-NEEDS: device=usb\n")
        self.hs["worker"]["ok"] = False
        with self.assertRaises(janus.PlacementError): janus.cmd_launch(self.cfg, self.a)
        blocked = dict(janus.manual_placement_findings(self.cfg, self.hs, []))
        self.assertEqual(len(blocked), 1)
        self.assertIn("work", next(iter(blocked.values())))
        self.hs["worker"]["ok"] = True
        ready = dict(janus.manual_placement_findings(self.cfg, self.hs, []))
        self.assertEqual(ready.keys(), blocked.keys())
        for word in ("can now", "worker", "X1", str(self.brief), "retry"):
            self.assertIn(word, ready["placement:unit:work"])
        self.cfg.prov["api"]["enabled"] = False
        self.assertIn("disabled", dict(janus.manual_placement_findings(self.cfg, self.hs, []))["placement:unit:work"])
        self.brief.unlink()
        self.assertEqual(janus.manual_placement_findings(self.cfg, self.hs, []), [])
        self.assertEqual(self.cfg.jget(janus.MANUAL_PLACEMENTS), {})
        self.assertEqual(self.w.writes, [])
