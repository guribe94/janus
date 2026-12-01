"""Client sign-in is read from the current probe, independently of the hardware inventory."""
from argparse import Namespace
import json
import shlex
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from test_dispatch import CHECK, CONF, World, out
from test_janus import host_probe, janus, project
from test_monitor import M


class ClientLogins(TestCase):
    def setUp(self):
        self.d, self.cfg = project(CONF)
        self.cfg.run.dry = self.cfg.run.ro = True
        self.cfg.prov["sub"] = {"enabled": True, "auth": "subscription"}
        self.cfg.prov["free"] = {"enabled": True, "auth": "openrouter_free"}
        stub = mock.patch.object(janus, "pueue", return_value="false"); stub.start(); self.addCleanup(stub.stop)
        self.w = World(); self.w.patch(self); self.w.issue("X1")
        (self.d / "S.md").write_text(CHECK)
        self.brief = self.d / ".janus/briefs/work.md"
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.home / "bin"; self.bin.mkdir()
        self.registry = self.home / ".local/share/opencode/auth.json"
        self.registry.parent.mkdir(parents=True)
        for client in ("claude", "codex", "opencode"):
            output = " >&2" if client == "codex" else ""
            exe = self.bin / client
            exe.write_text(f'#!/bin/sh\ncat "$HOME/{client}.status"{output}\nexit "$(cat "$HOME/{client}.rc")"\n')
            exe.chmod(0o755)
        self.cfg.hosts["here"]["agent_env"] = f'export HOME={shlex.quote(str(self.home))} PATH={shlex.quote(str(self.bin))}:$PATH; unset XDG_DATA_HOME'

    def status(self, client, message, rc):
        (self.home / (client + ".status")).write_text(message)
        (self.home / (client + ".rc")).write_text(str(rc))

    def test_monitor_hosts_and_fill_follow_each_login_and_logout(self):
        old = {"here": {"tools": ["claude", "codex", "opencode"], "logins": ["codex"], "at": 2**40}}
        self.cfg.f(janus.FACTS).write_text(json.dumps(old))
        for logged in (False, True, False):
            self.status("claude", json.dumps({"loggedIn": logged, "authMethod": "claude.ai"}), int(not logged))
            self.status("codex", "Logged in using ChatGPT" if logged else "Not logged in", int(not logged))
            self.registry.write_text(json.dumps({"openrouter": {"type": "api", "key": "fixture-only"}} if logged else {}))
            p = janus.probe("here", self.cfg.hosts["here"], cfg=self.cfg, clients=True)
            self.assertIn("clients", p.keys())
            hs = {"here": dict(host_probe(), clients=p["clients"])}
            row = M.machine_row("here", M.Source(data=p, ok_at=100), 101, 30, None)
            for client in ("claude", "codex", "opencode"):
                with self.subTest(client=client, logged=logged):
                    mc = {"kind": client, "provider": "free" if client == "opencode" else "sub", "model": "openrouter/test"}
                    self.cfg.models["selected"] = mc
                    self.brief.write_text("ITEM: X1\nMODEL: selected\n")
                    self.assertEqual(client + "+" in row.cells[7], logged)
                    self.assertEqual("usable via selected" in janus.clients_line(self.cfg, "here", p["clients"]), logged)
                    plan, why = janus.fill_plan(self.cfg, hs, [], launch=True)
                    self.assertEqual(bool(plan), logged, why)
            with mock.patch.object(janus, "probe", return_value=p):
                _, lines = janus.cmd_hosts(self.cfg, Namespace(json=True, refresh=False))
                self.assertEqual(set(json.loads(lines[0])["here"]["logins"]), set(janus.CLIENTS) if logged else set())
            self.cfg.models["selected"] = {"kind": "codex", "provider": "sub"}
            launch = Namespace(unit="work", kind="review", tier="normal", model="selected", host=None, cwd=str(self.d),
                               of=None, brief=str(self.brief), test_host=None, probes=hs, allow_main=True, item=None,
                               budget=None, report=None, resume_of=None)
            if logged:
                with mock.patch.object(janus, "herdr", return_value=None):
                    _, output = out(janus.cmd_launch, self.cfg, launch)
                self.assertIn("model=selected host=here", output)
            else:
                with self.assertRaisesRegex(janus.PlacementError, "signed out"):
                    janus.cmd_launch(self.cfg, launch)
            self.assertEqual(json.loads(self.cfg.f(janus.FACTS).read_text()), old)

    def test_wrong_auth_unknown_and_restricted_hosts_only_affect_agent_placement(self):
        a = Namespace(unit="work", host=None, test_host="worker", kind="implement")
        self.cfg.hosts["worker"] = dict(self.cfg.hosts["here"], local=False, ssh="worker", root="/worker")
        self.brief.write_text("use a separate build host")
        mc = {"kind": "codex", "provider": "sub"}
        hs = {"here": dict(host_probe(), clients={"codex": ["subscription"]}),
              "worker": dict(host_probe(), clients={"codex": ["api_key"], "opencode": ["other"]})}
        self.assertEqual(janus.choose(self.cfg, a, self.brief, mc, [], hs)[:2], ("here", "worker"))
        for model in (mc, {"kind": "opencode", "provider": "free", "model": "openrouter/test"}):
            with self.subTest(model=model), self.assertRaisesRegex(janus.PlacementError, "worker"):
                janus.choose(self.cfg, a, self.brief, dict(model, hosts=["worker"]), [], hs)
        hs["here"]["clients"] = {}
        with self.assertRaisesRegex(janus.PlacementError, "unknown"):
            janus.choose(self.cfg, a, self.brief, mc, [], hs)

    def test_status_timeout_and_malformed_registry_leave_other_clients_observable(self):
        self.status("codex", "Logged in using API key: fixture-only", 0)
        self.registry.write_text("{bad")
        (self.bin / "claude").write_text("#!/bin/sh\nexec sleep 8\n")
        p = janus.probe("here", self.cfg.hosts["here"], cfg=self.cfg, clients=True)
        self.assertTrue(p["ok"])
        self.assertEqual(p.get("clients"), {"codex": ["api_key"], "claude": "unknown", "opencode": "unknown"})
        self.assertNotIn("fixture-only", str(p.get("clients")))
