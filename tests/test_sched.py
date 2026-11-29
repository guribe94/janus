"""imp-sched: host discovery, late-binding placement, CPU scheduling, install-host. Standard library only; no network."""
import argparse, contextlib, io, json, os, subprocess, sys, tempfile, textwrap, time, unittest
from pathlib import Path
from unittest import mock

from janusload import conf, load

janus = load()
FIX = Path(tempfile.mkdtemp(prefix=janus.FIXTURE_MARK + "-sched-", dir="/tmp"))

def project(extra=""):
    d = Path(tempfile.mkdtemp(prefix="janus-sched-", dir=FIX))
    conf(d).write_text(textwrap.dedent('[project]\nname = "t"\n[hosts.here]\nlocal = true\n') + textwrap.dedent(extra))
    return d, janus.Cfg(d)

class Discovery(unittest.TestCase):
    def test_this_machine_is_discovered_and_sizes_the_host(self):
        """Catches: a host's cores and memory taken from a default (4 cores, 4 GB) instead of the machine, and macOS reporting
        arm64 where Linux says aarch64 (one --needs arch= would match only one of them)."""
        d, cfg = project()
        self.assertEqual(janus.capv(cfg, cfg.hosts["here"], "cores"), 4)   # nothing discovered yet: the default
        f = janus.host_facts(cfg)["here"]
        self.assertEqual(f["os"], "mac" if os.uname().sysname == "Darwin" else "linux")
        self.assertEqual(f["cores"], os.cpu_count()); self.assertGreater(f["mem_mb"], 256)
        self.assertNotEqual(f["arch"], "arm64"); self.assertIn(f["arch"], f["features"]); self.assertIn("python3", f["tools"])
        self.assertEqual(janus.capv(cfg, cfg.hosts["here"], "cores"), os.cpu_count())   # discovered, not assumed
        cfg.hosts["here"]["cores"] = 3; self.assertEqual(janus.capv(cfg, cfg.hosts["here"], "cores"), 3)   # janus.toml still wins

    def test_check_sees_a_new_login_within_the_hour(self):
        """Catches: a login made on a host (owner 2026-11-18: claude on a build host) unseen for a day, until someone said so."""
        from unittest import mock
        d, cfg = project(); seen = []
        stub = lambda n, h: seen.append(n) or {"tools": ["claude"], "logins": ["claude"], "at": int(time.time())}
        with mock.patch.object(janus, "discover", stub):
            cfg.jput(janus.FACTS, {"here": {"tools": ["claude"], "logins": [], "at": time.time() - 1800}}); janus.host_facts(cfg, "stale")
            self.assertEqual(seen, [])                                           # half an hour old: kept
            cfg.jput(janus.FACTS, {"here": {"tools": ["claude"], "logins": [], "at": time.time() - 7200}})
            self.assertEqual(janus.host_facts(cfg, "stale")["here"]["logins"], ["claude"]); self.assertEqual(seen, ["here"])

def facts(os_, arch, cores=8, mem_mb=8192, tools=(), devices=()):
    return {"os": os_, "arch": arch, "cores": cores, "mem_mb": mem_mb, "disk_gb": 100, "tools": list(tools), "logins": [], "devices": list(devices),
            "features": sorted({os_, arch, *tools}), "at": 2**40}

def probe_of(**k):
    return {"ok": True, "res": [], "hist": [], "sched": [], "direct": [], "pueue": {"tasks": {}}, "cap_pause": "", "cap_admit": "yes", **k}

class Placement(unittest.TestCase):
    """--needs: placed on a host that meets the requirements and has room by its admission; none with room: a placement waits."""
    def setUp(self):
        self.d, self.cfg = project("""
            [hosts.lx]
            ssh = "lx"
            cores = 4
            ram_gb = 8
            [hosts.big]
            ssh = "big"
            cores = 8
            ram_gb = 16
            """)
        (self.d / ".janus/hosts-facts.json").write_text(__import__("json").dumps({
            "here": facts("mac", "aarch64"), "lx": facts("linux", "x86_64", tools=["podman"], devices=["usb"]),
            "big": facts("linux", "x86_64", tools=["podman"])}))
        self.probes = {}; self.real = janus.probe
        janus.probe = lambda n, h, ro=True, cfg=None: self.probes.get(n) or probe_of()
    def tearDown(self): janus.probe = self.real
    def test_needs_filter_and_room_decide_the_host(self):
        """Catches: a job placed on a host without its device or OS, or on a full host while another that meets the needs has room."""
        n = janus.parse_needs(["linux,device=usb"])
        best, lines = janus.place_job(self.cfg, "jobs", n)
        self.assertEqual(best, "lx"); self.assertIn("here: does not meet the needs (no linux, no device usb)", lines)
        self.assertTrue(any(l.startswith("big: does not meet") and "no device usb" in l for l in lines))
        n = janus.parse_needs(["os=linux", "feature=podman"])
        self.probes["big"] = probe_of(cap_admit="cores", cap_rj="4", cap_rc="8")          # big is full by its own admission
        self.assertEqual(janus.place_job(self.cfg, "jobs", n)[0], "lx")
        self.probes["lx"] = probe_of(cap_admit="yes", wait_jobs="4")                     # lx admits, but 4 jobs already wait there
        best, lines = janus.place_job(self.cfg, "jobs", n)
        self.assertIsNone(best, lines)                                                   # no room anywhere: the placement waits
        self.assertEqual(janus.parse_needs(["arm64"])["features"], {"aarch64"})          # macOS's name for the arch matches
        self.probes.clear(); self.assertEqual(janus.place_job(self.cfg, "jobs", janus.parse_needs(["linux", "mem=12G"]))[0], "big")   # lx has 8 GB
        with self.assertRaises(janus.Err): janus.place_job(self.cfg, "jobs", janus.parse_needs(["linux", "mem=20G"]))   # none has 20 GB
        # skill-fix53: a unit whose brief says what it needs goes to a host whose profile has it (no host name in the brief);
        # catches: such a unit placed by room alone on a host without the tool
        brief = self.d / "b.md"; brief.write_text("HOST-NEEDS: podman, device=usb\n")
        a = type("A", (), {"host": None, "test_host": None, "unit": "u", "kind": "implement"})()
        self.assertEqual(janus.choose(self.cfg, a, brief, {}, [], {n: probe_of() for n in self.cfg.hosts})[1], "lx")
    def test_pinned_job_stays_and_needs_are_kept_on_requeue(self):
        """Catches: a thrash stop moving a job pinned with --host, or re-queueing a --needs job on a host that lacks them."""
        hs = {"here": probe_of(), "lx": probe_of(), "big": probe_of()}
        self.assertEqual(janus.requeue_host(self.cfg, hs, [], "lx", {"pinned": True, "lane": "jobs"}), "lx")
        self.assertEqual(janus.requeue_host(self.cfg, hs, [], "lx", {"needs": ["linux"], "lane": "jobs"}), "big")
        self.assertEqual(janus.requeue_host(self.cfg, hs, [], "big", {"needs": ["device=usb"], "lane": "jobs"}), "lx")

class StandaloneFailover(unittest.TestCase):
    tearDown = Placement.tearDown
    def setUp(self):
        Placement.setUp(self)
        self.wt = self.d / "worktree"
        self.wt.mkdir()
        self.cfg.run.dry = True
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        from janus.actions import jobs
        for k, result in (("broad_why", None), ("tree_guard", None), ("sync_wt", None), ("write_cap", (0, "", ""))):
            self.stack.enter_context(mock.patch.object(jobs, k, return_value=result))
        from janus import lane
        self.add = self.stack.enter_context(mock.patch.object(lane, "queue_job", return_value=(0, "17")))

    def run_job(self, host=None, needs=None, **kw):
        opts = dict(host=host, needs=needs, lane="jobs", unit=None, wt=str(self.wt), usb=False,
                    priority=0, no_wait=True, subdir=None, allow_unmerged=True, command=["make thing"], broad=None)
        a = argparse.Namespace(**(opts | kw))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            janus.cmd_run(self.cfg, a)
        return buf.getvalue()

    def test_unit_queues_on_its_assigned_host_and_defers_fallback_during_usb(self):
        self.cfg.c["project"]["fallback_hosts"] = ["big"]
        self.cfg.hosts["big"]["defer_fallback_during_usb"] = True
        self.probes["lx"] = probe_of(cap_admit="busy")
        with mock.patch.object(janus, "Beads") as beads:
            beads.return_value.units.return_value = [{"name": "av63", "build": "lx", "host": "here"}]
            beads.return_value.units.return_value[0].update(build="big", preferred_build="lx")
            self.assertIn("host lx,", self.run_job(needs=["linux"], unit="av63"))
            self.assertIn("host lx,", self.run_job("lx", ["linux"], unit="av63"))
            with mock.patch.dict(os.environ, {"JANUS_UNIT": "av63", "JANUS_ROLE": "agent"}):
                beads.return_value.units.return_value[0]["build_needs"] = "linux,device=usb"
                self.assertIn("host lx,", self.run_job("big", ["none"]))
                self.probes["lx"] = {"ok": False}
                self.assertIn("pueue add -g place", self.run_job("big", ["none"]))
                self.cfg.run.dry = False; self.cfg.run.ro = False
                with mock.patch.object(janus, "hrun", return_value=(0, "12", "")) as wrapper:
                    self.assertEqual(self.run_job("big", ["none"]), "here:12\n")
                self.assertIn("--unit av63", wrapper.call_args.args[1])
                self.assertNotIn("--host big", wrapper.call_args.args[1])
                self.assertIn("device=usb", wrapper.call_args.args[1])
                pending, = (self.cfg.f("runs") / "jobs").glob("*.pending")
                self.probes["lx"] = probe_of()
                with mock.patch.dict(os.environ, {"JANUS_WRAP": pending.stem, "JANUS_ROLE": "", "JANUS_UNIT": ""}):
                    self.assertEqual(self.run_job(needs=["linux", "device=usb"], unit="av63", place_wait=True), "lx:17\n")
                self.assertFalse(pending.exists())
                self.cfg.run.dry = True
                beads.return_value.units.return_value[0].pop("build_needs")
            self.probes["lx"] = {"ok": False}
            self.assertIn("host big,", self.run_job(needs=["linux"], unit="av63"))
            self.cfg.c["project"]["fallback_hosts"] = []
            self.assertNotIn("host big,", self.run_job("lx", ["linux"], unit="av63"))
            self.cfg.c["project"]["fallback_hosts"] = ["big"]
            usb = {"command": "bash /r/runs/sweep.sh", "group": "jobs", "label": janus.tag(self.cfg, "unit:sweep")}
            self.cfg.run.ro = False
            self.cfg.jput("runs/jobs/sweep.json", {"host": "big", "task": "8", "usb": True})
            for state in ("Queued", {"Running": {}}):
                self.probes["big"] = probe_of(pueue={"tasks": {"8": dict(usb, status=state)}})
                self.assertIn("pueue add -g place", self.run_job(needs=["linux"], unit="av63"))
            self.probes["big"]["pueue"]["tasks"]["8"]["status"] = {"Done": {"result": "Success"}}
            self.assertIn("host big,", self.run_job(needs=["linux"], unit="av63"))

    def test_preference_and_usb_on_replacement(self):
        self.assertIn("host lx,", self.run_job("lx", ["linux"]))
        self.probes["lx"] = probe_of(cap_admit="cores")
        self.assertIn("host big,", self.run_job("lx", ["linux"]))
        self.probes.clear()
        self.probes["big"] = {"ok": False, "err": "offline"}
        for host in ("missing", "big"):
            self.assertIn("host lx,", self.run_job(host, ["linux"], usb=True))
        self.cfg.run.dry = False
        self.cfg.run.ro = False
        self.run_job("missing", ["linux"], usb=True)
        rec, = (self.cfg.f("runs") / "jobs").glob("*.json")
        spec = json.loads(rec.read_text())
        self.assertEqual(spec["host"], "lx")
        self.assertTrue(spec["usb"])
        self.assertEqual(janus.requeue_host(self.cfg, {n: probe_of() for n in self.cfg.hosts}, [], "lx", spec), "lx")

    def test_explicit_none_and_unavailable_marks(self):
        self.assertEqual(janus.parse_needs(["none"]), {})
        self.assertFalse(janus.host_meets(self.cfg, "here", {"os": "linux"}, janus.parse_needs(["device=usb"]))[0])
        self.cfg.run.dry = False
        self.cfg.jput(janus.MARKS, {"lx": {"mark": "gone"}, "big": {"mark": "returning"}})
        self.cfg.run.dry = True
        self.assertIn("host here,", self.run_job("lx", ["none"]))
        self.assertIn("host here,", self.run_job(None, ["none"]))
        self.assertFalse((self.cfg.f("runs") / "jobs").exists())
        self.add.assert_not_called()

    def test_remote_only_refusal_has_a_recurring_withdrawable_request(self):
        self.cfg.run.dry = False
        self.probes["lx"] = {"ok": False, "err": "offline"}
        with mock.patch.object(janus, "Beads") as beads:
            beads.return_value.units.return_value = []
            with self.assertRaisesRegex(janus.Err, "lx:/tmp/unit") as why:
                self.run_job("lx", wt="lx:/tmp/unit")
        first = janus.job_placement_findings(self.cfg, self.probes)
        self.assertEqual(first, janus.job_placement_findings(self.cfg, self.probes))
        key, text = first[0]
        self.assertTrue(key.startswith("placement:job:"))
        self.assertIn("lx:/tmp/unit", text)
        request = key.split(":")[-1]
        self.assertIn("janus cancel " + request, str(why.exception))
        janus.cancel_job(self.cfg, request)
        self.assertEqual(janus.job_placement_findings(self.cfg, self.probes), [])
        self.add.assert_not_called()

    def test_remote_only_requirements_are_validated_here(self):
        with mock.patch.object(janus, "Beads") as beads:
            beads.return_value.units.return_value = []
            self.assertIn("host lx,", self.run_job("lx", ["device=usb"], wt="lx:/tmp/unit"))
            self.cfg.run.dry = False; self.cfg.run.ro = False
            with self.assertRaisesRegex(janus.Err, "no device gpu"):
                self.run_job("lx", ["device=gpu"], wt="lx:/tmp/unit")
        key, text = janus.job_placement_findings(self.cfg, self.probes)[0]
        self.assertIn("lx:/tmp/unit", text)
        self.assertTrue(key.startswith("placement:job:"))
        self.add.assert_not_called()

    def test_portable_wait_and_uncertain_add(self):
        self.cfg.run.dry = False
        self.probes["lx"] = probe_of(cap_admit="full")
        with mock.patch.object(janus, "hrun", return_value=(0, "9", "")) as cmd:
            self.assertEqual(self.run_job("missing", ["linux"], usb=True), "here:9\n")
        self.assertIn("--usb", cmd.call_args.args[1])
        self.assertIn("--needs linux", cmd.call_args.args[1])
        queued = {"here": probe_of(pueue={"tasks": {"9": {"status": "Queued", "command": cmd.call_args.args[1]}}})}
        self.assertTrue(janus.job_placement_findings(self.cfg, queued))
        self.probes.clear()
        self.add.return_value = (255, "pueue add failed: connection lost")
        with self.assertRaisesRegex(janus.Err, "submission"):
            self.run_job("here")
        with self.assertRaisesRegex(janus.Err, "submission"):
            self.run_job("here")
        self.add.assert_called_once()
        self.assertTrue(any("submission" in txt for _, txt in janus.job_placement_findings(self.cfg, queued)))

    def test_queue_wrapper_resolves_after_dispatch_and_refusal_resolves_after_retry(self):
        self.cfg.run.dry = False
        self.cfg.jput(janus.MARKS, {n: {"mark": "gone"} for n in self.cfg.hosts})
        with self.assertRaisesRegex(janus.Err, "no available coordinator"):
            self.run_job("big")
        self.assertEqual(len(janus.job_placement_findings(self.cfg, {})), 1)
        self.cfg.jput(janus.MARKS, {})
        self.probes.update({n: probe_of(cap_admit="full") for n in self.cfg.hosts})
        with mock.patch.object(janus, "hrun", return_value=(0, "9", "")):
            self.assertEqual(self.run_job("big"), "here:9\n")
        waiting, = (self.cfg.f("runs") / "jobs").glob("*.pending")
        self.assertTrue(waiting.stem.startswith("place-"))
        self.probes.clear()
        with mock.patch.dict(os.environ, {"JANUS_WRAP": waiting.stem}):
            self.assertEqual(self.run_job("big", ["none"], place_wait=True), "big:17\n")
        self.assertFalse(waiting.exists())
        self.assertEqual(list((self.cfg.f("runs") / "jobs").glob("*.pending")), [])

    def test_project_root_is_copied_only_to_an_explicit_destination(self):
        self.assertIn("host here,", self.run_job("removed", wt=str(self.cfg.root)))
        self.assertIn("host lx,", self.run_job("lx", wt=str(self.cfg.root)))
        with mock.patch.dict(os.environ, {"JANUS_LOCAL_TREE_ONLY": "1"}):
            self.assertIn("host here,", self.run_job("lx", wt=str(self.cfg.root)))
            self.cfg.run.dry = False; self.cfg.run.ro = False
            self.probes["here"] = probe_of(cap_admit="full")
            with mock.patch.object(janus, "hrun", return_value=(0, "9", "")) as cmd:
                self.run_job("lx", wt=str(self.cfg.root))
            self.assertIn("JANUS_LOCAL_TREE_ONLY=1", cmd.call_args.args[1])

    def test_preparation_failure_tries_next_host_before_adding_any_task(self):
        from janus.actions import jobs
        self.cfg.run.dry = False
        with mock.patch.object(jobs, "write_cap", side_effect=[(255, "", ""), (0, "", "")]):
            self.assertEqual(self.run_job("big", ["linux"]), "lx:17\n")
        self.add.assert_called_once()
        self.assertEqual(list((self.cfg.f("runs") / "jobs").glob("*.pending")), [])

    def test_uncertain_add_recovered_by_its_own_task(self):
        self.cfg.run.dry = False
        self.add.return_value = (0, "")
        with self.assertRaisesRegex(janus.Err, "submission"):
            self.run_job("lx")
        pending, = (self.cfg.f("runs") / "jobs").glob("*.pending")
        task = {"status": "Running", "command": f"bash /runs/{pending.stem}.sh", "label": janus.tag(self.cfg, "run:worktree")}
        visible = {"lx": probe_of(pueue={"tasks": {"8": task}})}
        self.assertEqual(janus.job_placement_findings(self.cfg, visible), [])
        self.assertFalse(pending.exists())
        self.assertEqual(json.loads(pending.with_suffix(".json").read_text())["task"], "8")
        self.assertEqual(len(janus.job_placement_findings(self.cfg, {})), 1)
        self.add.assert_called_once()

    def test_completed_history_does_not_turn_into_a_finding(self):
        self.cfg.run.dry = False
        self.run_job("here")
        rec, = (self.cfg.f("runs") / "jobs").glob("*.json")
        down = {"here": {"ok": False}}
        stale = probe_of(observed_at=0, pueue={"tasks": {"17": {"command": "bash /runs/old.sh", "status": {"Done": {"result": "Success"}}}}})
        janus.job_placement_findings(self.cfg, {"here": stale})
        self.assertEqual(len(janus.job_placement_findings(self.cfg, down)), 1)
        tasks = {"17": {"status": {"Done": {"result": "Success"}}, "command": f"bash /runs/{rec.stem}.sh"}}
        self.assertEqual(janus.job_placement_findings(self.cfg, {"here": probe_of(pueue={"tasks": tasks})}), [])
        self.assertTrue(rec.exists())
        self.assertTrue((self.cfg.f("runs") / "busy" / rec.stem).exists(), "tidy locates the job history through this record")
        self.assertEqual(janus.job_placement_findings(self.cfg, down), [])


class CpuScheduling(unittest.TestCase):
    """Owner rule after two broad runs held 7 cores for 3 h while short jobs waited 4 h: learned CPU per class and a cap at it,
    short jobs first with aging, --broad for whole-suite runs, queue wait and CPU recorded, overruns flagged."""
    def setUp(self):
        self.d, self.cfg = project("""
            [hosts.b]
            ssh = "b"
            cores = 4
            cores_per_job = 2
            ram_gb = 8
            job_gb = 1
            min_disk_gb = 0
            """)
        self.rd = self.d / "rd"; self.rd.mkdir()
        self.h = dict(self.cfg.hosts["b"], local=True, _rd=str(self.rd)); (self.rd / "cap.sh").write_text(janus.cap_lib(self.cfg, "b", self.h))
    def sh(self, script):
        fake = 'cap_measure() { PSI=0; LOAD=0; DF=50; }\n'
        return subprocess.run(["bash", "-c", f"RD={self.rd}; . $RD/cap.sh\n{fake}{script}"], capture_output=True, text=True).stdout.strip()
    def test_learned_cores(self):
        """Catches: every job reserving cores_per_job although its class used one core (idle reserved cores), or the shell
        admission and janus's view disagreeing on a class's cores."""
        hist = ["1\tlint\t300\t100\t0\t95\t3", "2\tsuite\t900\t100\t0\t190\t40", "3\told\t900\t100\t0", "4\tpod\t900\t100\t0\t0\t5"]
        (self.rd / "history.tsv").write_text("\n".join(hist) + "\n")
        for cls, want in (("lint", 1), ("suite", 2), ("old", 2), ("pod", 2), ("none", 2)):   # pod: CPU not measured
            self.assertEqual(int(self.sh(f"cap_cores {cls}")), want, cls)
        self.assertEqual(self.sh("cap_secs suite"), "100"); self.assertEqual(self.sh("cap_secs none"), "")
    def test_short_job_goes_first_and_a_waiting_job_ages(self):
        """Catches: a long job taking the last cores while a short one waits (FIFO by poll order), and a long job starved forever."""
        sleeper = subprocess.Popen(["sh", "-c", "sleep 60; :", "short.sh"]); me = self.rd / "long.wait"; t = int(time.time())   # its command names the job, as bash <jid>.sh does
        try:
            (self.rd / "short.wait").write_text(f"{sleeper.pid} 60 {t} 500 2\n")
            me.write_text(f"{os.getpid()} 3600 {t} 500 2\n")
            self.assertEqual(self.sh(f"ahead {me}; echo $NB $BCC $BMB"), "1 2 500")                  # the short job is ahead
            (self.rd / "h.res").write_text(f"{sleeper.pid} 2 500 {t} other\n")                       # 2 of 4 cores taken
            out = self.sh(f"admit_ok long && {{ ahead {me}; [ $((RC + CC + BCC)) -le $CORES ] && echo GO || echo YIELD; }}")
            self.assertEqual(out, "YIELD")                                                           # it would take the short job's cores
            me.write_text(f"{os.getpid()} 3600 {t - 4000} 500 2\n")                                  # waited over an hour: aged past it
            self.assertEqual(self.sh(f"ahead {me}; echo $NB"), "0")
            (self.rd / "g.gwait").write_text(f"{sleeper.pid} 1 {t} 500 2\n")                         # a gate waits in its own order
            self.assertEqual(self.sh(f"ahead {me}; echo $NB"), "0")
        finally: sleeper.kill(); sleeper.wait()
    def test_job_records_cpu_and_wait_and_is_capped(self):
        """Catches: no CPU figure to learn from (only memory was recorded), no queue wait for the report, and a job left free to
        use every core (its parallelism and its Linux scope or container not set to its reservation)."""
        a = type("A", (), {"lane": "jobs", "subdir": None, "wt": str(self.d), "usb": False, "broad": None})()
        cmd = sys.executable + " -c 'import os, time; t = time.time()\nwhile time.time() - t < 2.5: pass\nprint(os.environ[\"CARGO_BUILD_JOBS\"])'"
        os.environ["JANUS_TQ"] = str(int(time.time()) - 30)
        try: js = janus.job_script(self.cfg, "b", self.h, a, "t", cmd, "t-1")
        finally: del os.environ["JANUS_TQ"]
        (self.rd / "t-1.sh").write_text(js)
        env = {**os.environ, "JANUS_POLL_S": "1"}
        for k in ("JANUS_CORES", "MAKEFLAGS", "CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "NEXTEST_TEST_THREADS", "PYTEST_XDIST_AUTO_NUM_WORKERS", "OMP_NUM_THREADS"):
            env.pop(k, None)   # the suite itself may run inside a janus lane, which exports the cap: the test is about the default
        r = subprocess.run(["bash", str(self.rd / "t-1.sh")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr); self.assertIn("\n2\n", r.stdout)       # capped at its 2 cores
        f = (self.rd / "history.tsv").read_text().split("\t")
        self.assertGreaterEqual(int(f[5]), 2); self.assertGreaterEqual(int(f[6]), 29)                 # CPU seconds, queue wait
        remote = dict(self.cfg.hosts["b"]); js = janus.job_script(self.cfg, "b", remote, a, "t", "make", "t-2")
        self.assertIn('-p "CPUQuota=$((CC * 100))%"', js)
        pod = dict(remote, runner="podman", container={"image": "i"}); self.assertIn("--cpus=$CC", janus.job_script(self.cfg, "b", pod, a, "t", "make", "t-3"))
    def test_broad_run_needs_a_reason_and_runs_low(self):
        """Catches: a whole-suite run queued like a short job (by pattern, or by its class's learned run time)."""
        (self.d / "wt").mkdir()
        a = lambda cmd, broad=None: type("A", (), {"host": "here", "needs": None, "lane": "jobs", "unit": None, "wt": str(self.d / "wt"), "subdir": None,
                                                 "usb": False, "priority": 0, "no_wait": True, "allow_unmerged": True, "broad": broad, "command": [cmd]})()
        self.cfg.run.dry = True
        self.enterContext(mock.patch.object(janus, "probe", return_value=probe_of()))
        with self.assertRaises(janus.Err) as e: janus.cmd_run(self.cfg, a("cargo test --workspace"))
        self.assertIn("--broad", str(e.exception))
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): janus.cmd_run(self.cfg, a("cargo test --workspace", "release check"))
        self.assertIn("nice -n 19", buf.getvalue())
        Path(self.cfg.hosts["here"]["_rd"]).mkdir(parents=True, exist_ok=True)
        (Path(self.cfg.hosts["here"]["_rd"]) / "history.tsv").write_text("".join(f"{i}\tmake_check\t500\t{40 * 60}\t0\n" for i in range(3)))
        with self.assertRaises(janus.Err): janus.cmd_run(self.cfg, a("make check"))                   # its class runs 40 min
        with contextlib.redirect_stdout(io.StringIO()): janus.cmd_run(self.cfg, a("make lint"))
    def test_fresh_host_without_runs_dir_is_not_full(self):
        """Catches: a host whose runs dir does not exist yet reading disk 0 GB, so its admission (and --needs placement) says full."""
        self.h["_rd"] = str(self.rd / "not" / "yet"); (self.rd / "fresh.sh").write_text(janus.cap_lib(self.cfg, "b", self.h))
        out = subprocess.run(["bash", "-c", f"RD={self.rd}/not/yet; . {self.rd}/fresh.sh; cap_measure; echo $DF"], capture_output=True, text=True).stdout
        self.assertGreater(int(out.strip()), 0)
    def test_job_setup_belongs_to_the_projects_trees_only(self):
        """Catches (soak item 34): the host's job_setup (`cd processing && ...`) ran before the command in ANY tree, so every job in
        a checkout of another repository exited 1 ('processing: No such file or directory') and the unit could run nothing."""
        bin_ = self.d / "bin"; bin_.mkdir(); fake = bin_ / "systemd-run"   # no systemd on a Mac: run what follows `--`
        fake.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n'); fake.chmod(0o755)
        a = type("A", (), {"lane": "jobs", "subdir": None, "wt": str(self.d), "usb": False, "broad": None})()
        env = {k: v for k, v in os.environ.items() if k not in ("JANUS_CORES", "MAKEFLAGS", "CARGO_BUILD_JOBS", "RUST_TEST_THREADS")}
        env.update(JANUS_POLL_S="1", PATH=f"{bin_}:{os.environ['PATH']}")
        remote = dict(self.h, local=False, job_setup="cd processing && echo SETUP-RAN > ../setup.ran")
        for i, (tree, has) in enumerate((("other", False), ("proj", True))):
            wd = self.d / tree; (wd / "processing" if has else wd).mkdir(parents=True)
            (self.rd / f"s-{i}.sh").write_text(janus.job_script(self.cfg, "b", remote, a, tree, "echo JOB-RAN", f"s-{i}", wd=str(wd)))
            r = subprocess.run(["bash", str(self.rd / f"s-{i}.sh")], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, f"{tree}: {r.stdout}{r.stderr}"); self.assertIn("JOB-RAN", r.stdout)
            self.assertEqual((wd / "setup.ran").exists(), has, f"{tree}: the setup must run in the project's tree only")
    def test_shared_caches_reach_a_job_only_when_configured_and_found(self):
        """Catches (skill-fix53): every job compiling from cold beside a compiler cache its host has (no RUSTC_WRAPPER, no cache
        folder shared per host), a wrapper set for a tool that is not there (every cargo build of the job would fail), a
        variable the host already set being replaced, one target/ shared by the jobs of two worktrees, and a project without
        [caches] getting any of it."""
        bin_ = self.d / "bin"; bin_.mkdir()
        for tool, body in (("systemd-run", 'while [ "$1" != -- ]; do shift; done; shift; exec "$@"'), ("sccache", "exit 0")):
            (bin_ / tool).write_text(f"#!/bin/sh\n{body}\n"); (bin_ / tool).chmod(0o755)
        a = type("A", (), {"lane": "jobs", "subdir": None, "wt": str(self.d), "usb": False, "broad": None})()
        drop = ("JANUS_CORES", "MAKEFLAGS", "CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "RUSTC_WRAPPER", "SCCACHE_DIR", "CARGO_TARGET_DIR", "npm_config_store_dir")
        env = {k: v for k, v in os.environ.items() if k not in drop}
        env.update(JANUS_POLL_S="1", PATH=f"{bin_}:{os.environ['PATH']}", UV_CACHE_DIR="/kept")
        remote = dict(self.h, local=False, job_setup="echo SETUP-$RUSTC_WRAPPER"); wd = self.d / "wt"; wd.mkdir()
        self.assertNotIn("JC=", janus.job_script(self.cfg, "b", remote, a, "wt", "env", "c-0", wd=str(wd)))   # no [caches]: as before
        self.cfg.c["caches"] = {"dir": str(self.d / "cache")}
        js = janus.job_script(self.cfg, "b", remote, a, "wt", "env", "c-1", wd=str(wd)); (self.rd / "c-1.sh").write_text(js)
        r = subprocess.run(["bash", str(self.rd / "c-1.sh")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr); out = r.stdout.splitlines()
        self.assertIn("SETUP-sccache", out)                                # the host's job_setup builds with the cache too
        self.assertIn("RUSTC_WRAPPER=sccache", out); self.assertIn(f"SCCACHE_DIR={self.d}/cache/sccache", out)
        self.assertIn("UV_CACHE_DIR=/kept", out)                           # what the environment already set is kept
        has_pnpm = any(os.access(Path(x) / "pnpm", os.X_OK) for x in env["PATH"].split(":") if x)
        self.assertEqual(any(l.startswith("npm_config_store_dir=") for l in out), has_pnpm)   # a tool that is absent changes nothing
        self.assertNotIn("CARGO_TARGET_DIR", js + r.stdout)                # every worktree keeps its own target/
    def test_a_job_records_the_shape_of_its_command(self):
        """Catches (item 32) the recording half: history carried only the class and the probe's reservation line nothing about
        the command, so a running job could only be compared with every job of its class (a 3-crate `cargo test` with a
        20-minute test binary was flagged 121x against a `cargo_test` median of 1 min)."""
        import shlex
        a = type("A", (), {"lane": "jobs", "subdir": None, "wt": str(self.d), "usb": False, "broad": None})()
        cmd = "true cargo test -p a -p b --no-fail-fast"   # `true` keeps it harmless; cap_class and cap_shape read the whole text
        (self.rd / "t-9.sh").write_text(janus.job_script(self.cfg, "b", self.h, a, "t", cmd, "t-9"))
        env = {k: v for k, v in os.environ.items() if k not in ("JANUS_CORES", "MAKEFLAGS", "CARGO_BUILD_JOBS", "RUST_TEST_THREADS",
                                                               "NEXTEST_TEST_THREADS", "PYTEST_XDIST_AUTO_NUM_WORKERS", "OMP_NUM_THREADS")}
        env["JANUS_POLL_S"] = "1"
        r = subprocess.run(["bash", str(self.rd / "t-9.sh")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.rd / "t-9.cmd").read_text().strip(), cmd, "the job did not write its command to <jid>.cmd")
        want = self.sh(f"cap_shape {shlex.quote(cmd)}")
        f = (self.rd / "history.tsv").read_text().splitlines()[0].split("\t")
        self.assertEqual(len(f), 8, f"the history line has no shape column: {f}")
        self.assertEqual(f[7], want, "the recorded shape is not the command's signature")
        (self.rd / "w-9.res").write_text(f"{os.getpid()} 2 500 {int(time.time())} cargo_test\n"); (self.rd / "w-9.cmd").write_text(cmd)
        self.assertIn(want, self.sh('res_sum; echo "$RL"'), "the reservation line the probe reports carries no shape")
class InstallHost(unittest.TestCase):
    def test_steps_follow_the_discovered_host(self):
        """Catches: a pueue build for the wrong arch (macOS calls it arm64), a download over a pueue that is there, a shared
        server's pueue files written into its home, and a host set up without a root folder."""
        d, cfg = project("""
            [hosts.arm]
            ssh = "arm"
            root = "$HOME/janus"
            [hosts.srv]
            ssh = "srv"
            root = "/srv/x/janus"
            pueue_dir = "/srv/x/tools"
            pueue_config = "/srv/x/tools/pueue.yml"
            bin = "/srv/x/tools"
            [hosts.bare]
            ssh = "bare"
            [heartbeat]
            watchdog = "arm"
            """)
        lx = lambda arch, tools=(): {**facts("linux", arch, tools=tools), "features": ["linux", arch, "systemd-user", *tools]}
        steps = dict(janus.install_steps(cfg, "arm", cfg.hosts["arm"], lx(janus.parse_facts("arch=arm64\nos=linux")["arch"])))
        self.assertIn("pueued-aarch64-unknown-linux-musl", steps["pueue"].replace("$x", "pueued"))
        self.assertIn('mkdir -p "$HOME"/janus/runs', steps["folders"]); self.assertIn("enable --now pueued.service", steps["pueued service"])
        steps = dict(janus.install_steps(cfg, "srv", cfg.hosts["srv"], lx("x86_64", ["pueued"])))
        self.assertNotIn("pueue", steps); self.assertNotIn("~/.config", steps["pueued service"])
        self.assertIn("systemctl --user link /srv/x/tools/pueued.service", steps["pueued service"])
        with self.assertRaises(janus.Err): janus.install_steps(cfg, "bare", cfg.hosts["bare"], lx("x86_64"))
        self.assertEqual(janus.heartbeat_env(cfg)["file"], "$HOME/janus/heartbeat")
        if janus.heartbeat_files() is None: janus.heartbeat_beat(cfg)                  # inert until heartbeat/ ships: no ssh, no error

if __name__ == "__main__": unittest.main()
