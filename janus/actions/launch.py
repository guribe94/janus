"""janus launch and janus api-run: model routing, placement, the brief header and prompt, the three ways an agent starts
(API run as a pueue task, herdr pane, remote tmux), and briefs whose paths must reach a remote agent."""
import argparse, json, os, re, shlex, subprocess, sys, time
from pathlib import Path
from janus.actions.jobs import agent_res, ensure_lanes, fallback_reason, foreign_excludes, host_meets, in_container, job_script, parse_needs, runs_dir, task_rc, task_status, write_cap
from janus.backlog import holding_units, item_eligible, norm_item, unit_items, work_issues
from janus.beads import Beads, UNIT_V
from janus.board import board, board_dir, board_path, board_script, board_shipped
from janus.branch import landing_branch
from janus.budgets import budget_for, budget_note, finish_refusal, transcript_cost
from janus import lane
from janus.cap import FACTS, build_room, cap_call, cap_nums, capv, host_cap, record_history, tree_rss_mb
from janus.context import EXCL, Err, LockLost, JANUS_SELF, SSH, X, atomic_write, clean_env, findkey, hrun, now, pq, qp, say, sh, ts
from janus.ledger import committed, ledger_done, login_refusal, model_ok, model_tool, read_secret, reserve_budget, reserved, run_cost
from janus.memory import agent_memory, agent_memory_path, memory_text
from janus.platform import herdr, herdr_text
from janus.project import project_id, tag, tmux_name
from janus.rigor import DEFAULT, R, agent_text, check_level, level_of
from janus.probe import MARKS, mark_of, probe_all, pueue, room
from janus.templates import CLEAN_PUEUE
from janus.transcripts import transcript_of
from janus.switch import hooks_json
from janus.units import REPORT_SEED, TAB_SEP, agent_live, reopened, busy_mark, herdr_agents, main_checkout, report_path, unit_state, ws_id

def agent_args(mc):
    """The client arguments of an agent janus starts in a pane: the model's args, and for Claude janus's hooks for that session,
    whether or not its project is on (switch: the agent's worktree is a project of its own)."""
    return [*mc.get("args", []), *(["--settings", json.dumps(hooks_json())] if mc.get("kind") == "claude" else [])]

def tool_argv(mc, prompt, session=None):
    """The coding client's command line for a launch, or for continuing `session`. Each form was read from the installed client's
    --help (claude 2.1: --model, --resume <id>; codex 0.169: `resume <id>`, -m; opencode 2.2: `run`, --model, --session): nothing here
    is assumed. The model comes from [models.<m>] model, the rest from its args."""
    k, m, a = mc["kind"], mc.get("model"), mc.get("args", [])
    if k == "claude": return ["claude", *a, *(["--model", m] if m else []), *(["--resume", session] if session else []), prompt]
    if k == "codex": return ["codex", *(["resume", session] if session else []), *a, *(["-m", m] if m else []), prompt]
    if k == "opencode": return ["opencode", "run", *a, *(["--model", m] if m else []), *(["--session", session] if session else []), prompt]
    raise Err(f"no verified command line for tool {k!r} (claude, codex, opencode)")

def pick_model(cfg, tier, kind, host=None, note=None):
    """The model of [routing] (tier, or review for a review) that is allowed and usable. Allowed is decided by the one config
    (janus/ledger.model_ok: provider enabled, [routing] allow_tools / allow_auth, budget). Only the first entry is used: a later
    one (another provider, another login) replaces an unusable first only when the human wrote `fallback = true` in [routing];
    then note (a list) gets the reason of each skipped entry so the launch says it. Otherwise the refusal names why."""
    lst = cfg.route.get("review" if kind == "review" else tier, [])
    why = []
    for i, m in enumerate(lst):
        c = cfg.models.get(m, {})
        if i and cfg.route.get("fallback") is not True: break
        if host and host not in c.get("hosts", list(cfg.hosts)): why.append(f"{m}: not allowed on {host}"); continue
        ok, w = model_ok(cfg, m)
        if ok:
            if why and note is not None: note.append(f"routed to {m} ([routing] fallback = true); skipped " + "; ".join(why))
            return m
        why.append(f"{m}: {w}")
    raise Err("no model available for " + tier + "/" + kind + " (" + ("; ".join(why) or "none configured") + ")" + ("" if cfg.route.get("fallback") is True or len(lst) < 2 else "; no fallback to the later entries unless [routing] fallback = true"))

def brief_model(cfg, brief):
    """The model a brief's MODEL: line names (in its first 12 lines, as fill reads its other header lines), checked as --model is:
    None when it names none. An unknown or disallowed model is refused, never replaced by a routed one (a brief's MODEL: ernie
    started fable-sub, 2026-11-24)."""
    try:
        with open(brief, errors="replace") as fh: head = "".join(next(fh, "") for _ in range(12))
    except OSError: return None
    m = re.search(r"^MODEL:\s*(\S+)", head, re.M)
    if not m: return None
    n = m.group(1).rstrip(".,;")
    if n not in cfg.models: raise Err(f"MODEL: {n} in {Path(brief).name} is not a model in janus.toml ([models.{n}])")
    ok, w = model_ok(cfg, n)
    if not ok: raise Err(f"MODEL: {n} in {Path(brief).name}: {w}")
    return n

def agent_prompt(cfg, unit, brief, hn, report=None, budget=None, level=None):
    """The first prompt of a unit. It names the report path the unit must keep (row 26: a resumed unit continues its original
    report, which janus reads; the agent must not guess it from the brief) and the one instruction that matters (keep it
    current; the VERDICT line). The report.json contract lives in the brief header (quality_block) and is not repeated here
    (F11: the prompt keeps the report-current rule, the header keeps report.json). An API run is told its budget and the
    checkpoint rule (budget_note, budget-follow item 6)."""
    rc, o, e = board(cfg, "rule", unit, *([] if cfg.hosts[hn].get("local") else [hn]))
    rp = report or "REPORT.md (the path in the brief)"
    board_rule = f" {o.strip()}".replace(str(board_script(cfg)), board_path(cfg, cfg.hosts[hn])) if o.strip() else ""   # the path that outlives the release
    return (f"Read {brief} (absolute path) and carry out its instructions. Report in {rp}, updated at checkpoints (a result, a decision, a "
            f"blocker): line 1 'VERDICT: PENDING' until done, then 'VERDICT: DONE', 'VERDICT: BLOCKED' or 'VERDICT: FAILED' with the real exit codes.{board_rule}"
            + (f" Rigor: {level} (the brief header says what to test and run)." if level else "")
            + (f" {budget_note(cfg, budget)}" if budget else ""))

def wait_shell(pane, unit):
    for _ in range(30):
        herdr("pane", "run", pane, f"echo ready-'{unit}'")
        rc, *_ = sh(["herdr", "pane", "wait-output", pane, "--match", f"ready-{unit}", "--timeout", "2000"], timeout=10)
        if rc == 0: return

def new_tab(cfg, label, cwd):
    ws = ws_id(cfg, create=True)   # the project's workspace is its panes' project id: never a tab outside it
    if not ws: raise Err(f"herdr workspace {cfg.c.get('herdr', {}).get('workspace', cfg.name)!r} not found and not created: no tab opened")
    r = herdr("tab", "create", "--workspace", ws, "--label", label, "--cwd", str(cwd))
    if not r: raise Err("herdr tab create failed")
    return r["root_pane"]["pane_id"], r["tab"].get("tab_id")

def close_tab(cfg, u):
    """Close the tab janus opened for unit u (the one on its record: new_tab made it) and forget it there, so tabs do not pile
    up after a unit parks, stops or closes (issue 267). True when the record named one; the caller saves the record."""
    t, p = u.pop("tab", None), u.pop("pane", None)
    if not (t or p): return False
    if cfg.run.dry: say(f"+ herdr {'tab' if t else 'pane'} close {t or p}")
    elif t: herdr("tab", "close", t)
    else: herdr("pane", "close", p)
    return True

def deliver_key(h, fifo, key):
    """Send the key into the task's fifo from a detached ssh with no time limit, so a full agents group queues the task instead
    of failing the launch (M13). The key goes over the pipe only: never a file or argv."""
    p = subprocess.Popen([*SSH, h["ssh"], f"cat > {qp(fifo)}"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=clean_env())
    p.stdin.write(key.encode() + b"\n"); p.stdin.close()

API_CMD = ["claude", "--bare", "-p", "--model", "{api_id}", "--max-budget-usd", "{budget}", "--output-format", "json",
           "--dangerously-skip-permissions", "{prompt}"]   # [providers.<p>] cmd overrides; --bare: the key only, never a login

def api_argv(pv, mc, budget, prompt, session=None):
    """The agent's command line ([providers.<p>] cmd, default API_CMD). session: continue that session ([providers.<p>]
    resume_cmd, e.g. ["codex", "exec", "resume", "{session}", "{prompt}"]; default: API_CMD with --resume {session})."""
    t = pv.get("cmd", API_CMD)
    if session:
        if pv.get("resume_cmd"): t = pv["resume_cmd"]
        elif "cmd" in pv: raise Err("the provider has its own cmd and no resume_cmd: set [providers.<p>] resume_cmd to resume a session")
        else: t = [*API_CMD[:3], "--resume", "{session}", *API_CMD[3:]]
    return [x.format(api_id=mc.get("api_id", mc.get("model", "")), model=mc.get("model", ""), budget=budget, prompt=prompt, session=session or "") for x in t]

def confirm_started(cfg, h, tid, secs=8):
    """Watch a just-queued agent task for a few seconds: (state, detail). "running" or "queued" (waiting for an agents slot) is
    fine, and "finished" a run that already ended with exit 0; "died" is a run that failed at once (a broken command line, a
    missing tool): its exit code and the end of its log."""
    t0 = now(); t = None
    while now() - t0 < secs:
        t = task_status(h, tid)
        if t is not None and task_rc(t) == 0: return "finished", "exit 0"
        if t is not None and task_rc(t) is not None:
            log = hrun(h, f"{pueue(h)} log {int(tid)} --lines 12", timeout=30)[1].strip()
            return "died", f"exit {task_rc(t)}: " + " | ".join(l.strip() for l in log.splitlines()[-8:] if l.strip())[-400:]
        time.sleep(1)
    k = (t or {}).get("status"); k = k if isinstance(k, str) else next(iter(k or {}), "unknown")
    return {"Running": "running", "Queued": "queued"}.get(k, str(k).lower()), ""

def put_script(cfg, h, path, text, mode="755"):
    """Write a script on host h by write-then-rename: a script that is running keeps reading its old file (janus-fixes7: a shell
    rereads its script at the old byte offset when the file is edited in place)."""
    if h.get("local"): atomic_write(Path(path), text, int(mode, 8)); return 0, "", ""
    f, d, m = qp(path), qp(os.path.dirname(str(path)) or "."), "%o" % int(mode, 8)
    return X(cfg, h, f"mkdir -p {d} && cat > {f}.tmp.$$ && chmod {m} {f}.tmp.$$ && mv -f {f}.tmp.$$ {f}", inp=text)

def api_remote(cfg, h, name, mc, rbrief, rcwd, budget, prompt, env, session=None, run=None):
    """Headless agent as a pueue task on host h. The key goes over ssh stdin into a fifo that only that task reads: never a file,
    argv or pueue's environment."""
    pv = cfg.prov[mc["provider"]]; var, key = read_secret(pv)
    q = shlex.quote; R = h["root"]; root = qp(R); kf = f"{R}/run/{name}.key"; fifo = qp(kf); od = qp(f"{R}/out/{name}"); sp = f"{R}/run/{name}.sh"
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var): raise Err(f"provider key variable {var!r} is not a variable name")
    sd = agent_scope(cfg, h, mc)
    ex = "".join(f"export {k}={q(v)}\n" for k, v in env.items())
    rd = qp(h["_rd"]); amb = int(cap_nums(cfg, h)["agmb"])
    # the agent's reservation (runs/agent-<unit>.res, its pid: exec keeps it) and a sampler that records the agent class's peak
    res = (f"RD={rd}; if [ -f $RD/cap.sh ]; then . $RD/cap.sh; echo \"$$ 0 $(cap_mb agent {amb} 0) $(date +%s) agent\" > $RD/agent-{name}.res\n"
           f"  ( t0=$(date +%s); pk=0; while kill -0 $$ 2>/dev/null; do v=$(tree_mb $$); [ \"${{v:-0}}\" -gt $pk ] && pk=$v; sleep 10; done\n"
           f"    cap_record agent $pk $(( $(date +%s) - t0 )) 0; rm -f $RD/agent-{name}.res ) </dev/null >/dev/null 2>&1 &\nfi\n")
    script = (f"{h.get('agent_env', 'export PATH=$HOME/.local/bin:$PATH')}\nexport PATH={root}/run/bin:$PATH\n{ex}read -r K < {fifo}; rm -f {fifo}; export {var}=$K; unset K\n"
              f"cd {qp(rcwd)} || exit 1\n{res}{sd}{shlex.join(api_argv(pv, mc, budget, prompt, session))} < /dev/null > {od}/api.json 2> {od}/api.err; rc=$?\n"
              + (f"cp {od}/api.json {od}/{q(f'api-{run}.json')} 2>/dev/null\n" if run else "") + "exit $rc\n")
    if cfg.run.dry: return X(cfg, h, f"mkfifo {fifo}; write {qp(sp)}; {pueue(h)} add -g agents -l {tag(cfg, name)} -w {qp(rcwd)} --print-task-id -- {pq('sh ' + qp(sp))}; key | ssh cat > {fifo}")
    rc, o, e = hrun(h, f"mkdir -p {root}/run/bin {od} && rm -f {fifo} && mkfifo -m 600 {fifo}")
    if rc: return rc, o, e
    rc, o, e = put_script(cfg, h, sp, script)
    if rc: return rc, o, e
    rc, o, e = put_script(cfg, h, f"{R}/run/bin/pueue", clean_pueue_script(h))
    if rc: return rc, o, e
    rc, o, e = hrun(h, f"{pueue(h)} add -g agents -l {tag(cfg, name)} -w {qp(rcwd)} --print-task-id -- {pq('sh ' + qp(sp))}")
    if rc: return rc, o, e
    deliver_key(h, kf, key)
    return 0, o, ""

def cmd_api_run(cfg, a):
    """One API agent run on this machine, as a pueue task that `janus launch` queued (janus-fixes7: janus runs API agents itself,
    no project launcher). The key is read here from the secret store and given only to the agent's process: never to pueue,
    a file or argv. Ledger: the run's running row (reserved at launch; written here when missing) and exactly one done row,
    both idempotent; a malformed ledger or a finished run id refuses the run."""
    mc = cfg.models.get(a.model) or {}
    if mc.get("kind") != "api": raise Err(f"model {a.model} is not an api model")
    pv = cfg.prov[mc["provider"]]; name = a.unit; od = cfg.p("out", "out") / name; od.mkdir(parents=True, exist_ok=True)
    run = reserve_budget(cfg, mc, name, a.budget, a.run)
    hn = next((n for n, h in cfg.hosts.items() if h.get("local")), "local")
    try: var, key = read_secret(pv)
    except Err as e: ledger_done(cfg, pv, run, name, 0, "no-key"); raise
    shim = cfg.f("bin"); put_script(cfg, {"local": True}, str(shim / "pueue"), clean_pueue_script({"local": True}))
    env = clean_env({"JANUS_ROLE": "agent", "JANUS_UNIT": name, "JANUS_PROJECT": project_id(cfg), "JANUS_ROOT": str(cfg.root), "JANUS_REPORT": a.report or str(od / "REPORT.md"), "BOARD_DIR": str(board_dir(cfg)), "JANUS_BOARD": board_path(cfg, {"local": True}), var: key})
    env["PATH"] = f"{shim}:{env['PATH']}"   # the agent's own `pueue add` never stores the key in pueue's state file
    prompt = Path(a.prompt_file).read_text() if a.prompt_file else agent_prompt(cfg, name, a.brief, hn, a.report or str(od / "REPORT.md"), budget=a.budget)
    argv = api_argv(pv, mc, a.budget, prompt, a.resume_session)
    say(f"janus api-run {name}: run {run}, model {mc.get('api_id', a.model)}, budget ${a.budget}, cwd {a.cwd}" + (f", resuming session {a.resume_session}" if a.resume_session else ""))
    import signal
    with open(od / "api.json", "w") as fo, open(od / "api.err", "w") as fe:
        p = subprocess.Popen(argv, cwd=a.cwd, env=env, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe)
    del key, env
    fwd = lambda s, _f: p.send_signal(s)   # pueue kill / janus stop: the agent stops too, and its done row is still written
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP): signal.signal(s, fwd)
    # the agent's reservation on this host (runs/agent-<unit>.res) while it runs; its peak memory goes to the history (class agent)
    h = cfg.hosts.get(hn, {"_rd": str(cfg.f("runs"))}); rd = Path(h["_rd"]); rd.mkdir(parents=True, exist_ok=True); t0 = now(); peak = 0
    n = cap_nums(cfg, h); resf = rd / f"agent-{name}.res"
    mb = cap_call({**h, "local": True, "_rd": str(rd)}, f"cap_mb agent {n['agmb']} 0") if (rd / "cap.sh").exists() else ""   # the host's own rule (cap.sh)
    atomic_write(resf, f"{p.pid} 0 {mb or n['agmb']} {int(t0)} agent\n")
    while True:
        try: rc = p.wait(timeout=10); break
        except subprocess.TimeoutExpired: peak = max(peak, tree_rss_mb(p.pid))
        except InterruptedError: continue
    resf.unlink(missing_ok=True)
    if peak: record_history(rd, "agent", peak, int(now() - t0), rc)
    cost, reported = run_cost(od / "api.json", a.budget, run); how = ""   # its own cost: a resumed session reports its whole total
    if reported:
        try: atomic_write(od / f"api-{run}.json", (od / "api.json").read_text())   # every run's own json (janus report, resumes)
        except OSError: pass
    else:   # stopped before it wrote its cost (janus park, stop): its transcript since this run started, + 25 %, at most the budget
        f = transcript_of(cfg, {"rcwd": a.cwd, "started": t0 - 5, "brief": a.brief}) if not a.resume_session else \
            next(iter(sorted((Path.home() / ".claude/projects").glob(f"*/{a.resume_session}.jsonl"))), None)
        est = transcript_cost(cfg, f, since=t0 - 5)[0] if f else None
        if est is not None: cost, how = min(float(a.budget), round(est * 1.25, 4)), " (no cost reported: transcript estimate + 25 %)"
        else: how = " (no cost reported: charged the whole budget)"
    ledger_done(cfg, pv, run, name, cost, rc)
    say(f"janus api-run {name}: exit {rc}, cost ${cost:.4f}{how}")
    return rc

# A pueue that never stores the caller's environment: an agent holds ANTHROPIC_API_KEY in its own environment (claude passes
# it to every tool command), and pueue stores a task's whole environment in its state file. The lane runner uses it, and
# remote API agents get it first on PATH as `pueue` (janus-fixes6: found when a remote agent's lane job stored the key).
def clean_pueue_script(h):
    if h.get("local"):
        import shutil
        real = shutil.which("pueue", path=clean_env()["PATH"]) or "pueue"
    else: real = f"{h['bin']}/pueue" if h.get("bin") else "$HOME/.local/bin/pueue"
    return CLEAN_PUEUE % {"real": real}

def seed_repo(cfg, h, name, cwd, rcwd):
    """Give a remote unit's copy (rsynced without .git) its repository identity, so it can commit, merge and publish on its own host
    (janus land there): a git bundle of the landing branch and the unit's HEAD goes over rsync, the host fetches it into a new
    .git in the copy, points HEAD at the unit's branch and resets the index to it (the copy's files, uncommitted changes included,
    stay as sent). The origin url, user name and email are copied from the source repository so a plain push can work. Returns
    {"branch", "landing", "base"} for the unit record, or (None, why) when cwd is no git tree: the copy then stays a snapshot."""
    g = lambda *a: sh(["git", "-C", str(cwd), *a], timeout=120)
    if g("rev-parse", "--git-dir")[0]: return None, f"{cwd} is not a git tree"
    br = landing_branch(cfg, cwd)
    if g("rev-parse", "-q", "--verify", f"refs/heads/{br}")[0]: return None, f"no branch {br} in {cwd} (set [landing] branch)"
    head = g("symbolic-ref", "--short", "-q", "HEAD")[1].strip(); base = g("rev-parse", "HEAD")[1].strip()
    ub = head if head and head != br else f"janus/{name}"
    root = h["root"]; bf = f"{root}/run/{name}.bundle"
    if cfg.run.dry: say(f"+ git bundle {br} HEAD -> {h['ssh']}:{bf}; fetch into {rcwd}/.git as {ub}"); return {"branch": ub, "landing": br, "base": base}, ""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        rc, o, e = g("bundle", "create", f"{td}/b", f"refs/heads/{br}", "HEAD")
        if rc: return None, f"git bundle failed: {(e or o).strip()[-120:]}"
        rc, o, e = sh(["rsync", "-a", "-e", " ".join(SSH), f"{td}/b", f"{h['ssh']}:{bf.replace('$HOME/', '')}"], timeout=900)
        if rc: return None, f"sending the bundle failed: {(e or o).strip()[-120:]}"
    cf = lambda k: g("config", "--get", k)[1].strip()
    conf = "".join(f"git config {k} {shlex.quote(v)}; " for k, v in (("user.name", cf("user.name")), ("user.email", cf("user.email"))) if v)
    rem = cfg.c.get("git", {}).get("remote") or "origin"; url = g("remote", "get-url", rem)[1].strip()
    rc, o, e = hrun(h, f"set -e; cd {qp(rcwd)}; rm -rf .git; git init -q; git symbolic-ref HEAD refs/heads/janus-seed; "
                       f"git fetch -q {qp(bf)} +refs/heads/{shlex.quote(br)}:refs/heads/{shlex.quote(br)} +HEAD:refs/heads/{shlex.quote(ub)}; "
                       f"git symbolic-ref HEAD refs/heads/{shlex.quote(ub)}; git reset -q; {conf}"
                       + (f"git remote add {shlex.quote(rem)} {shlex.quote(url)}; " if url else "") + f"rm -f {qp(bf)}", timeout=300)
    if rc: return None, f"preparing the repository on the host failed: {(e or o).strip()[-160:]}"
    return {"branch": ub, "landing": br, "base": base}, ""

def lane_runner(cfg, hn, h, name, rcwd, level=DEFAULT):
    """The unit's `lane` command on host h (<root>/run/<unit>.lane) and its settings (<unit>.lane.json): `lane [--detach] [--broad
    REASON] <command>` is janus/lane.py (shipped to <root>/bin) run there. It applies the guard `janus run` applies and queues through
    the same queue_job, with the job script this module generates (job_script: admission by the host's own cap.sh, history,
    MemoryMax); it waits for the exit code unless --detach (agents never wait: janus-fixes9). Returns (shell text, json text)."""
    a = argparse.Namespace(lane="jobs", subdir=None, usb=False, wt=rcwd)
    crd = in_container(h, runs_dir(cfg, h))   # the runs dir as the job sees it
    mk = lambda **k: job_script(cfg, hn, h, argparse.Namespace(**{**vars(a), **k}), name, f"bash {qp(crd + '/__JID__.cmd')}", "__JID__", wd=rcwd, clsrc='"$(cat "$R.cmd")"')
    conf = {"host": hn, "unit": name, "wt": rcwd, "label": tag(cfg, "unit:" + name), "rd": h["_rd"], "pueue": pueue(h), "ensure": ensure_lanes(h, cfg),
            "script": mk(), "script_broad": mk(broad="lane --broad"), "script_usb": mk(usb=True), "script_usb_broad": mk(usb=True, broad="lane --broad"), "patterns": cfg.capc.get("broad_patterns", lane.BROAD_PATTERNS), "broad_min": capv(cfg, h, "broad_min"), "broad_policy": R[level]["broad"], "rigor": level}
    return (f"#!/bin/sh\nexec python3 {qp(h['root'] + '/bin/lane.py')} {qp(h['root'] + f'/run/{name}.lane.json')} \"$@\"\n", json.dumps(conf))

PARK_RULE = ("**Builds and tests (janus):** submit with `{submit}`; it prints the job id (`<host>:<task>`) at once. Then write "
             "`WAITING <job ids>` in your report ({report}) and end your turn: janus resumes this session with each result. Do not poll or sleep.\n\n")

def swarm_header(cfg, hn, h, name, rcwd, local, brief_text=None, pred=None):
    """What every agent gets at start besides its brief: the project memory's instructions and pitfalls IN FULL (binding, never
    cut) and where its decisions and facts are (memory.agent_memory), then
    pointers (never content) to the project's agent instructions, the reports index and the board's addressed messages."""
    es = agent_memory(cfg, h); L = []
    if es: L += ["## Project memory (binding: your brief wins only where it is more specific)", *es, ""]
    bdir = str(board_dir(cfg)) if local else f"{h['root']}/board"; B = board_path(cfg, h)   # the full path: board.sh is on no PATH
    docs = cfg.c.get("memory", {}).get("agent_docs", ["AGENTS.md"]); docs = [docs] if isinstance(docs, str) else docs
    L += ["## Shared knowledge (janus)",
          f"- Project instructions: read the root {' / '.join(docs)} of your tree ({rcwd}) and the one in each folder you touch, where present.",
          f"- Reports index: {bdir}/index.md (one line per unit: verdict, result, report path).",
          f"- Messages are addressed: `{B} send <unit|orchestrator> <text>` reaches one recipient; `{B} read {name}` shows what was sent to you. "
          "Memory changes arrive there as `[memory]` lines: apply them, no reply needed.",
          "- Another agent's transcript: `janus transcript <unit> --grep '<regex>'` (condensed, never whole)." if local else
          "- Another agent's transcript: ask with a board question; the orchestrator reads it for you.", ""]
    return "\n".join(L)

def report_block(report=None, level=DEFAULT):
    """The level's tests to write and to run (rigor.R), and the structured report janus reads before the prose."""
    return (agent_text(level) + " Builds and tests are submitted as this header says, never run directly. "
            f"Also write `report.json` beside {report or 'REPORT.md'} (verdict, files_changed, jobs with exit codes, left): janus reads it first.\n")

def brief_header(cfg, hn, h, name, rcwd, local, build=None, report=None, brief_text=None, pred=None, repo=None, level=DEFAULT, implicit_project_root=False):
    """The header every unit's brief gets: the absolute report path once, prominently (the one thing janus reads; a runtime that
    wrote it elsewhere lost its report), where it runs and how it submits builds and tests (detached, then WAITING), its report,
    the test rule, then the project memory and the shared-knowledge pointers (swarm_header)."""
    rep = report or "REPORT.md"
    head = (f"<!-- janus: unit {name} runs on {hn} -->\n"
            f"**Assigned hosts:** agent on `{hn}`, builds and tests on `{build or hn}`. Use this assignment and the job command below if the original brief names a different host.\n"
            f"**Report:** `{rep}` is the only report janus reads. Line 1 `VERDICT: PENDING`; update it at checkpoints; "
            f"end with `VERDICT: DONE`, `VERDICT: BLOCKED` or `VERDICT: FAILED` and the real exit codes. Keep your plan in it as a checklist "
            f"(`- [ ] step`, ticked `- [x]` as each step is done): the monitor shows it as your progress.\n")
    if local:
        b = build or hn
        scope = "JANUS_LOCAL_TREE_ONLY=1 " if implicit_project_root else ""
        _, _, words = placement_inputs(cfg, name, brief_text or "")
        # a local agent was told nothing about git: it ended DONE with its work uncommitted, and janus land refuses such a tree
        git = (f"**Git (janus):** `{rcwd}` is a git checkout: commit your work on its current branch before you report DONE. `janus land {name}` "
               f"merges the landing branch, squashes and publishes (it refuses a tree with uncommitted changes); you do not push or merge to "
               f"the landing branch yourself.\n" if (Path(str(rcwd)) / ".git").exists() else "")
        return (head + git + "Do not run builds, tests or other heavy commands directly (add `--usb` to `janus run` for a command that uses "
                "the host's USB devices: such jobs run one at a time).\n" + PARK_RULE.format(
            submit=f"{scope}janus run --detach --host {shlex.quote(b)} --needs {shlex.quote(words or 'none')} --wt {shlex.quote(str(rcwd))} -- '<command>'", report=rep)
            + report_block(report, level) + swarm_header(cfg, hn, h, name, rcwd, True, brief_text, pred))
    lane = qp(f"{h['root']}/run/{name}.lane")
    git = (f"**Git (janus):** `{rcwd}` is a git checkout on branch `{repo['branch']}`, cut from `{repo['landing']}` at {repo['base'][:9]}; commit your work "
           f"there. `janus land {name}` merges the landing branch, squashes and publishes from this host (a plain, never forced push); "
           f"you do not push or merge to `{repo['landing']}` yourself.\n" if repo else
           "**No git here (janus):** your copy has no `.git`, so do not run git commands; list every file you changed in your report "
           "(janus collects a patch of your changes).\n")
    return (head + f"**Where you run (janus):** you are on host `{hn}`, in `{rcwd}` (a copy of the worktree; `janus collect` "
            f"brings back a patch of your changes, your REPORT and logs). {git}Run every build and test through this host's pueue lane: "
            f"`{lane} --detach '<command>'` (for example `{lane} --detach 'cargo test -p <crate>'`); it waits for admission and runs there "
            f"(add `--usb` for a command that uses the host's USB devices: such jobs run one at a time). "
            f"Do not run builds, tests or other heavy commands directly.\n" + PARK_RULE.format(submit=f"{lane} --detach '<command>'", report=rep)
            + report_block(report, level) + swarm_header(cfg, hn, h, name, rcwd, False, brief_text, pred))

def placement_inputs(cfg, name, text):
    """Build host preference, its source, and mandatory build requirements. A named preference never cancels HOST-NEEDS."""
    pref = re.search(r"^TEST-HOST:[ \t]*(\S+)", text, re.M)
    want, source = (pref.group(1).rstrip(".,;"), "TEST-HOST") if pref else (None, "")
    req = re.search(r"^HOST-NEEDS:[ \t]*(.+)$", text, re.M)
    words = req.group(1).strip() if req else None
    for rx, value in cfg.c.get("placement", {}).items():
        if not re.search(rx, name + "\n" + text): continue
        if value in cfg.hosts:
            if not want: want, source = value, "[placement]"
        elif not words: words = value
        break
    if not want:
        sticky = cfg.p("out", "out") / "linux-host" / name
        if sticky.is_file(): want, source = sticky.read_text().strip(), "sticky host"
    return want, source, words


class PlacementError(Err):
    """No feasible agent/build pair. Dispatch findings retain the preferences and rejection reasons."""
    def __init__(self, preferences, reasons, waiting_capacity=False):
        self.waiting_capacity = waiting_capacity
        self.preferences = preferences
        self.reasons = list(dict.fromkeys(reasons))
        prefs = ", ".join(f"preferred {role} {host}" for role, host in preferences.items() if host)
        super().__init__("refused, no feasible placement" + (f" ({prefs})" if prefs else "") + ": " +
                         ("; ".join(self.reasons) or "no hosts configured"))


def choose(cfg, a, brief, mc, units, hs, *, exclude=None, feasibility=None, brief_text=None, split_build=True):
    """Choose a live agent and build lane. Only a coordinator agent can dispatch to a separate build host.
    exclude holds plan limits per agent host. feasibility checks the highest-ranked agent's tree and brief before effects."""
    if brief_text is None: brief_text = brief.read_text() if brief.is_file() else ""
    want, source, words = placement_inputs(cfg, a.unit, brief_text)
    if a.test_host: want, source = a.test_host, "--test-host"
    required_host = source in ("TEST-HOST", "--test-host")
    prefs = {"agent": a.host, "build": want}
    notes = [f"{n}: unknown host" for n in prefs.values() if n and n not in cfg.hosts]
    cached = cfg.jget(FACTS); fs = {n: (hs.get(n) or {}).get("facts", cached.get(n)) for n in cfg.hosts}
    marks = cfg.jget(MARKS); outages = cfg.jget("hosts.json"); git = needs_git(brief_text)
    need = parse_needs([words]) if words else {}
    allowed = mc.get("hosts", list(cfg.hosts))
    agents, builds = {}, {}
    live_agents, capable_builds = set(), set()
    for n in cfg.hosts:
        p = hs.get(n) or {}
        mark = mark_of(marks, n)
        if mark: notes.append(f"{n}: marked {mark}"); continue
        outage = outages.get(n)
        if not p.get("ok") or (isinstance(outage, (float, int)) and outage >= p.get("observed_at", 0)):
            notes.append(f"{n}: unreachable or unknown"); continue
        queue = p.get("pueue")
        if not isinstance(queue, dict) or not isinstance(queue.get("tasks"), dict): notes.append(f"{n}: queue status unknown"); continue
        refusal = login_refusal(cfg, mc, p.get("clients", {})) if n in allowed else "model not allowed on this agent host"
        if not refusal: live_agents.add(n)
        if refusal: notes.append(f"{n}: {refusal}")
        elif n in (exclude or {}): notes.append(f"{n}: {exclude[n]}")
        else:
            slots, reason = room(cfg, n, p, units, a.kind == "cleanup")
            if slots > 0: agents[n] = slots
            else: notes.append(f"{n}: no agent room ({reason})")
        ok, reason = host_meets(cfg, n, fs.get(n), need)
        if not ok:
            notes.append(f"{n}: requires {words} ({reason})")
            if required_host and n == want: raise PlacementError(prefs, notes)
            continue
        if n != want:
            reason = fallback_reason(cfg, n, p, bool(want))
            if reason: notes.append(f"{n}: {reason}"); continue
        capable_builds.add(n)
        ok, reason = build_room(cfg, n, host_cap(cfg, n, p, units), a.kind)
        if ok: builds[n] = reason
        else: notes.append(reason)

    assigned_live = required_host and want in capable_builds
    if assigned_live:
        capable_builds = {want}
        builds = {n: info for n, info in builds.items() if n == want}
    has_git = lambda n: cfg.hosts[n].get("local") or "git" in (fs.get(n) or {}).get("features", [])
    def possible(n, b):
        return n == b or (split_build and cfg.hosts[n].get("local"))
    if not split_build and any(n != b and cfg.hosts[n].get("local") for n in live_agents for b in capable_builds):
        notes.append("a remote build needs an explicit worktree; the project root was selected by default")
    pairs = [(n, b) for n in agents for b in builds if possible(n, b)]
    # Preserve both named assignments when feasible, then co-locate when capacity and capabilities permit.
    pairs.sort(key=lambda pair: (pair[0] == a.host, pair[1] == want, pair[0] == want, bool(git and has_git(pair[0])),
                                 agents[pair[0]], pair[0] == pair[1]), reverse=True)
    refused = set()
    for n, b in pairs:
        if n in refused: continue
        if feasibility:
            try: reason = feasibility(n)
            except LockLost: raise
            except (Err, OSError) as e: reason = str(e)
            if reason:
                notes.append(f"{n}: {reason}"); refused.add(n); continue
        why = [f"{source} {want}: builds on {b}"] if want else []
        if a.host: why.append(f"--host {a.host}: agent on {n}")
        if words: why.append(f"{b} meets {words}")
        why.append(builds[b])
        if (want and want != b) or (a.host and a.host != n) or (want and want != n and not a.host):
            why.append(f"selected agent {n}, builds on {b}" + ("; " + "; ".join(dict.fromkeys(notes)) if notes else ""))
        if git and not has_git(n):
            loc = next((h for h in cfg.hosts if cfg.hosts[h].get("local")), "<host>")
            why.append(f"WARNING: the brief's DONE-WHEN names '{git}' but git is unconfirmed on {n}: place it with --host {loc}, or collect and land its patch")
        return n, b, "; ".join(why)
    if agents and builds and not pairs: notes.append("remote agents require a build lane on their own host")
    waiting_capacity = (not any(prefs.values()) or (assigned_live and want not in builds)) and not refused and any(
        possible(n, b) for n in live_agents for b in capable_builds)
    raise PlacementError(prefs, notes, waiting_capacity)

def needs_git(text):
    """What a brief's DONE-WHEN asks that needs the repository on the agent's host (a push, a landing gate), or None. A unit on
    another host works in a copy without git (row 236: such a unit found out at turn 1 and asked)."""
    m = re.search(r"DONE[- ]WHEN.*", text, re.S)
    k = re.search(r"\bpush\w*|\blanding gate", m.group(0), re.I) if m else None
    return k.group(0).lower() if k else None

def resume_report(cfg, a, brief):
    """The report file --report names: the unit writes that file (the orchestrator chose it). None otherwise: the unit writes
    out/<unit>/REPORT.md. Never parsed from the brief's prose (a path cut out of prose broke a launch, janus-fixes9); the path
    must be a REPORT file whose folder exists. --resume-of X is not this (soak 43b): see seed_report."""
    if a.resume_of and not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", a.resume_of): raise Err(f"--resume-of {a.resume_of!r} is not a unit name")
    if not a.report: return None
    p = Path(os.path.expanduser(a.report)); p = (p if p.is_absolute() else cfg.root / p).resolve()
    if not p.parent.is_dir(): raise Err(f"report {p}: its folder does not exist")
    return None if p == (cfg.p("out", "out") / a.unit / "REPORT.md").resolve() else p

def carry_patch(cfg, old, cwd, fresh):
    """Apply out/<old>/backup.patch (the stranded unit's changes as last synced) to the relaunch's tree cwd. Returns the line its
    seeded report gets: applied, or why not and where the patch is (the launch goes on either way). fresh: cwd was made by this
    launch, so a failed 3-way merge is undone with a hard reset and clean of that tree only; otherwise only a clean apply is tried."""
    p = cfg.p("out", "out") / old / "backup.patch"
    collected = p.with_name("changes.patch")
    if collected.is_file() and collected.stat().st_size:
        import filecmp
        if not p.is_file() or not p.stat().st_size:
            return f"RELAUNCH: collected changes in {collected} were NOT applied; verify their ownership and published state."
        if not filecmp.cmp(p, collected, shallow=False):
            return f"RELAUNCH: {p} and {collected} differ; neither was applied. Reconcile both before continuing."
    if not p.is_file() or not p.stat().st_size: return f"RELAUNCH: no synced changes of {old} to carry (no {p.name}); start from this report."
    g = lambda *x: sh(["git", "-C", str(cwd), *x], timeout=300)
    if g("rev-parse", "--git-dir")[0]: return f"RELAUNCH: {old}'s changes were NOT applied ({cwd} is no git tree); they are in {p}."
    if g("apply", "--check", str(p))[0] == 0:
        rc, o, e = g("apply", str(p))
        if rc == 0: return f"RELAUNCH: {old}'s changes as last synced ({p}) are applied to this tree, uncommitted."
    elif fresh:
        rc, o, e = g("apply", "--3way", str(p))
        if rc == 0: return f"RELAUNCH: {old}'s changes as last synced ({p}) are applied to this tree with a 3-way merge, uncommitted."
        g("reset", "-q", "--hard"); g("clean", "-qfd")   # the tree this launch made: back to its start, nothing half-applied
    else: rc, e = 1, "it does not apply cleanly"
    return f"RELAUNCH: {old}'s changes were NOT applied ({clean_line(e)}); they are in {p}: apply what still fits by hand."

def clean_line(s): return " ".join(str(s or "").split())[:160] or "git gave no reason"

def seed_report(cfg, a):
    """The report a unit continues FROM: out/<--resume-of>/REPORT.md, or the report of the unit the autopilot relaunches
    (a.seed_report). Launch copies it into the unit's own out/<unit>/REPORT.md (write_seed) and the unit writes only that copy
    (soak 43, 43b: the new unit used to record the original's file as its report, so the two units and `janus collect` wrote
    over each other in the original's folder). None when there is none or it is the unit's own report."""
    p = getattr(a, "seed_report", None) or (str(cfg.p("out", "out") / a.resume_of / "REPORT.md") if a.resume_of else None)
    if not p: return None
    p = Path(p).resolve()
    return p if p.is_file() and p != (cfg.p("out", "out") / a.unit / "REPORT.md").resolve() else None

def write_seed(src, dst):
    """Copy the report a unit continues into its own folder: line 1 is PENDING, and the copy keeps the original's age, so its
    old VERDICT and WAITING lines count for nothing until the unit writes the report itself (units.verdict, waiting_line_jobs)."""
    t = src.read_text().split("\n", 1); mt = src.stat().st_mtime
    dst.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(dst, "VERDICT: PENDING\n" + (t[1] if len(t) > 1 and t[0].startswith("VERDICT:") else "\n".join(t)))
    os.utime(dst, (mt, mt))

DIALOGS = [   # startup dialogs janus gets past (fixes5 item 10): (text in the pane, keys to send)
    (r"Yes, I trust this folder", ["Down", "Enter"]),   # Claude Code 2.1 ("Quick safety check"): the cursor starts on "No, exit"
    (r"trust the (files|contents) (in|of) this (folder|directory)|Do you trust", ["Enter"]),
    (r"(?m)^\s*[›❯]?\s*(?:\d+\.\s*)?Skip until next version\s*$", ["Down", "Enter"]),
    (r"Press Enter to continue", ["Enter"])]

BLOCKERS = [   # startup screens janus never answers (trust is the owner's): the start fails at once, naming them
    (r"\d+\s+hooks?\s+needs?\s+review", "Codex asks to review its hooks (a hook file was rewritten: their event:index moved): the owner trusts them once with /hooks in an interactive codex"),
]

def past_dialogs(read, send, status=None, tries=10, *, codex_folder=None, fresh=False):
    """Get a coding client past its startup dialogs (DIALOGS): None once its screen shows none, else why not. read(): the screen
    text (None: nothing to read, the caller's own check decides); send(*keys); status(): the agent's status where the pane tool
    reports one (herdr). Without a status (tmux on another host) the screen must settle, non-empty and the same on two reads, so
    a dialog drawn a moment after the start is still seen."""
    last = hit = None
    trust_seen = False
    for _ in range(tries):
        txt = read()
        if txt is None: break
        stop = next((w for rx, w in BLOCKERS if re.search(rx, txt, re.I)), None)
        if stop: return stop
        if codex_folder and re.search(r"Trust this folder\?|Do you trust|trust the (files|contents)", txt, re.I):
            host, folder = codex_folder
            shown = re.search(r"(?m)^\s*Folder access[ \t]*\n[ \t]*([^\n]+)", txt)
            if (not fresh or not shown or shown[1].strip() != folder
                    or not re.search(r"(?m)^\s*›\s*1\. Trust and continue\s*$", txt)):
                return f"Codex folder trust requires owner approval on {host} for {folder}"
            if not trust_seen: send("Enter")
            trust_seen = True; last = None; time.sleep(2); continue
        if trust_seen:
            if not txt.strip(): time.sleep(2); continue
            if "esc to interrupt" in txt.lower(): return None
        hit = next((k for rx, k in DIALOGS if re.search(rx, txt, re.I)), None)
        if hit: send(*hit); last = None; time.sleep(2); continue
        if status is not None:
            st = status()
            return None if st in ("idle", "working", "done", None) else f"agent {st} at start: {txt[-200:]}"
        if txt.strip() and txt == last: return None
        last = txt; time.sleep(2)
    if trust_seen: return f"Codex folder trust did not clear on {codex_folder[0]} for {codex_folder[1]}"
    return f"startup dialog still shown after {tries} tries" if hit else None

def herdr_screen(name, pane):
    """past_dialogs' (read, send, status) for an agent in a herdr pane."""
    return (lambda: herdr_text("pane", "read", pane, "--source", "visible", "--lines", "40") or "",
            lambda *k: herdr("pane", "send-keys", pane, *k),
            lambda: ((herdr("agent", "get", name) or {}).get("agent") or {}).get("agent_status"))

def start_tmux(cfg, h, tm, inner, **dialogs):
    """Start an agent in tmux session tm on host h, get it past its startup dialogs and confirm the session is alive: its pane pid.
    Err when the session cannot start, ends at once (a broken command line) or still shows a dialog."""
    pre = f'PATH="$HOME/.local/bin:{h.get("bin", "")}:$PATH"; '; q = shlex.quote(tm)
    # 200x50, not tmux's 80x24: Claude Code's trust dialog refuses a short window ("first make the window taller")
    rc, o, er = X(cfg, h, pre + f"tmux new -d -s {q} -x 200 -y 50 {shlex.quote(inner)} && tmux display -p -t {q} '#{{pane_pid}}'")
    if rc in (124, 255): raise StartUnconfirmed(f"{tm}: tmux start outcome unknown")
    if rc: raise Err("tmux start failed: " + er.strip()[:100])
    pid = int(o.strip() or 0)
    if cfg.run.dry: return pid
    def read():
        r = hrun(h, pre + f"tmux capture-pane -p -t {q}"); return r[1] if r[0] == 0 else None
    d = past_dialogs(read, lambda *k: hrun(h, pre + f"tmux send-keys -t {q} " + " ".join(k)), **dialogs)
    rc = hrun(h, pre + f"tmux has-session -t {q}")[0]
    if rc in (124, 255): raise StartUnconfirmed(f"{tm}: tmux startup could not be confirmed")
    if rc or not pid: raise Err(f"the agent's tmux session {tm} ended at once; nothing is running")
    if d: raise Err(f"{tm}: {d}")
    return pid

BUSY = "esc to interrupt"   # Claude Code's footer while a turn runs or a prompt waits in its queue (2.1.328); the probe reads it too
RULE = lambda l: bool(l.strip()) and set(l.strip()) == {"─"}   # a full-width rule: Claude Code draws its input box between two

def input_box(screen):
    """The text in Claude Code's input box (between the last two rules of the screen), "" when it is empty, None when the screen
    shows no box."""
    L = screen.splitlines(); rules = [i for i, l in enumerate(L) if RULE(l)]
    if len(rules) < 2: return None
    t = " ".join(L[rules[-2] + 1:rules[-1]]).strip().lstrip("❯").strip()
    return "" if t.startswith('Try "') else t   # its placeholder in an empty box

def busy(screen):
    """The agent works (or holds a queued prompt): its footer, below the input box, says so. Only the footer: the agent's own
    output may quote the words."""
    L = screen.splitlines(); rules = [i for i, l in enumerate(L) if RULE(l)]
    return BUSY in "\n".join(L[rules[-1] + 1:] if rules else L[-3:]).lower()

def sent_lines(screen, first):
    """How many prompts starting with first stand in the history above the input box (`❯ <line>`; the box itself shows a draft
    the same way)."""
    L = screen.splitlines(); rules = [i for i, l in enumerate(L) if RULE(l)]
    return sum(l.strip().startswith(first) for l in L[:rules[-2]]) if len(rules) > 1 else 0   # no box drawn: no proof

class StartUnconfirmed(Err):
    """An agent start may have reached its host; preserve its work and reservation."""


class PromptUnconfirmed(Err):
    """Input was attempted and the agent's acceptance could not be verified."""


def tmux_submit(cfg, h, tm, text):
    """Submit text as one prompt to the agent in tmux session tm on host h, and confirm it was taken. The text is pasted from a
    tmux buffer: `send-keys -l` refuses a command over about 16 KB ("command too long"), and a resume carries the project memory,
    so every interactive resume was lost while janus logged it as sent. A prompt pasted while the agent works is queued until its
    turn ends. Taken (read on its screen and scrollback, Claude Code 2.1.328): the prompt's first line stands in the history once more
    than before (`❯ <line>`, sent or queued; a short turn can be over within a second), or an agent idle before it now works.
    An existing draft is preserved. After the paste, its own draft gets one more Enter.
    A caller which cannot confirm acceptance must preserve the attempt before retrying."""
    pre = f'PATH="$HOME/.local/bin:{h.get("bin", "")}:$PATH"; '; q = tmux_target(tm); b = shlex.quote(f"janus-{tm}")
    read = lambda: hrun(h, pre + f"tmux capture-pane -p -S -500 -t {q}")   # with scrollback: the line may scroll off the screen
    first = "❯ " + text.strip().splitlines()[0].strip()[:60]
    if not cfg.run.dry:
        rc, scr, er = read()
        if rc: raise Err(f"{tm}: its screen cannot be read: {er.strip()[:120]}")
        n0, b0 = sent_lines(scr, first), busy(scr)
        box = input_box(scr)
        if box and not (b0 and "queued messages" in box):
            raise Err(f"{tm}: an existing draft is in the input box. Inspect it before resuming.")
    rc, o, er = X(cfg, h, pre + f"tmux load-buffer -b {b} - && tmux paste-buffer -p -d -b {b} -t {q} && tmux send-keys -t {q} Enter", inp=text)
    if rc: raise PromptUnconfirmed(f"{tm}: prompt delivery could not be verified (exit {rc})")
    if cfg.run.dry: return
    box = None
    for i in range(10):
        time.sleep(1); rc, scr, er = read()
        if rc: raise PromptUnconfirmed(f"{tm}: its screen cannot be read after the prompt (exit {rc})")
        box = input_box(scr)
        history = sent_lines(scr, first) > n0
        if box == "" and (history or (busy(scr) and not b0)): return
        if history and box and "queued messages" in box: return
        our_draft = box and (box.startswith("[Pasted text") or box.startswith(first[2:]))
        if i == 4 and our_draft and not history: hrun(h, pre + f"tmux send-keys -t {q} Enter")
    raise PromptUnconfirmed(f"{tm}: prompt acceptance unconfirmed. Inspect its input box and transcript before retrying.")

def per_turn(mc):
    """A client janus runs once per turn in tmux (opencode run: it exits when its turn ends). Its message goes on its command line,
    never pasted (a pasted brief sat unsent: '[Pasted ~1 lines]'), its state is whether its process lives, never its screen
    (opencode has no 'esc to interrupt' footer, so a working agent read idle), and a resume is a new turn on the same session."""
    return mc.get("kind") == "opencode"

def turn_session(name):
    """The session id janus gives a per-turn client, so a resume can continue it: opencode 2.4 takes an id of its caller's choosing
    when it starts with 'ses' (read on rigpc 2026-11-25: `--session janus-x` refused, `--session ses_janus_x` created, then continued)."""
    return "ses_janus_" + re.sub(r"[^A-Za-z0-9]", "_", name) + "_" + str(int(time.time()))

def agent_scope(cfg, h, mc):
    """The systemd scope an agent starts in on a host with memory_max ([models.<m>] memory_max first): OOMPolicy=continue, so the
    kernel killing a build the agent ran itself (rustc + ld over a 3 GB scope, rigpc 2026-11-24) fails that build, not the agent with
    its uncommitted work (systemd's default stops the whole scope)."""
    mm = mc.get("memory_max") or h.get("memory_max")
    return f"systemd-run --user --scope -q -p {shlex.quote(f'MemoryMax={mm}')} -p OOMPolicy=continue -- " if mm else ""

def remote_env(cfg, h, name, level=None):
    """The environment of an agent janus starts on a remote host (launch, and a resume that starts its client again: JANUS_REPORT
    there too, or the Stop hook never checks the report of a restarted session)."""
    return {"JANUS_ROLE": "agent", "JANUS_REPORT": f"{h['root']}/out/{name}/REPORT.md", "JANUS_UNIT": name, "JANUS_PROJECT": project_id(cfg),
            "JANUS_ROOT": str(cfg.root), "JANUS_BOARD": board_path(cfg, h), **({"JANUS_RIGOR": level} if level else {})}

def turn_command(cfg, h, mc, rcwd, env, session, msgf):
    """The pane command of one turn: the message is read from msgf by the shell that runs it, so the tmux command line stays short
    whatever the message (a resume carries the project memory)."""
    e = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    return f"cd {qp(rcwd)} && exec env {e} {agent_scope(cfg, h, mc)}{shlex.join(tool_argv(mc, '', session)[:-1])} \"$(cat {qp(msgf)})\""

def tmux_target(tm, window=True):
    """An exact tmux target for session tm, always single-quoted: shlex leaves '=name' bare, and a zsh login shell (a Mac host over
    ssh) expands a word starting with '=' as a command path. window: '=name:' (its window and pane; a bare '=name' is neither)."""
    return "'" + (f"={tm}:" if window else f"={tm}").replace("'", "'\\''") + "'"

def start_turn(cfg, h, tm, inner, text, msgf):
    """Run one turn of a per-turn client in tmux session tm on host h: the message is written to msgf, the session is made if it
    is not there, kept after its process ends (remain-on-exit: the pane, its last screen and the session stay, so the turn's end is
    seen as such, not as a lost agent), and its pane runs inner. Its pane pid; Err when it cannot start or exits at once with an error."""
    pre = f'PATH="$HOME/.local/bin:{h.get("bin", "")}:$PATH"; '; q = tmux_target(tm)
    if not cfg.run.dry:
        rc, o, e = put_script(cfg, h, msgf, text, "600")
        if rc: raise Err(f"the message for {tm} was not written: {(e or o).strip()[:120]}")
    rc, o, er = X(cfg, h, pre + f"{{ tmux has-session -t {tmux_target(tm, False)} 2>/dev/null || tmux new -d -s {shlex.quote(tm)} -x 200 -y 50; }} && tmux set-option -w -t {q} remain-on-exit on"
                  f" && tmux respawn-pane -k -t {q} {shlex.quote(inner)} && tmux display -p -t {q} '#{{pane_pid}}'")
    if rc in (124, 255): raise StartUnconfirmed(f"{tm}: tmux start outcome unknown")
    if rc: raise Err("tmux start failed: " + (er or o).strip()[:100])
    pid = int((o.strip().splitlines() or ["0"])[-1] or 0)
    if cfg.run.dry: return pid
    time.sleep(2)
    rc, o, _ = hrun(h, pre + f"tmux display -p -t {q} '#{{pane_dead}} #{{pane_dead_status}}'")
    dead, _, st = o.strip().partition(" ")
    if rc in (124, 255): raise StartUnconfirmed(f"{tm}: tmux startup could not be confirmed")
    if rc or not pid: raise Err(f"the agent's tmux session {tm} ended at once; nothing is running")
    if dead == "1" and st not in ("", "0"):
        scr = hrun(h, pre + f"tmux capture-pane -p -t {q}")[1].strip()
        raise Err(f"{tm}: the client exited at once (status {st}): {scr[-200:]}")
    return pid

def turn_running(cfg, h, tm):
    """A per-turn client's turn is still running in tmux session tm (its pane's process lives)."""
    pre = f'PATH="$HOME/.local/bin:{h.get("bin", "")}:$PATH"; '
    rc, o, _ = hrun(h, pre + f"tmux display -p -t {tmux_target(tm)} '#{{pane_dead}}'")
    return rc == 0 and o.strip() == "0"

def unit_tab(cfg, u, mname, hn, h):
    """One labelled tab per running unit (<unit> · <model> · <host>) that follows its pueue log (fixes5 item 3)."""
    if u.get("via") != "pueue" or cfg.run.dry: return
    try: pane, tab = new_tab(cfg, TAB_SEP.join((u['name'], mname, hn)), cfg.root)
    except Err: return
    f = f"{pueue(h)} follow {int(u['task'])}"
    herdr("pane", "run", pane, f if h.get("local") else f"ssh -t {shlex.quote(h['ssh'])} {shlex.quote(f)}"); u.update(pane=pane, tab=tab)

def cwd_taken(cfg, units, cwd, name, resume_of=None, share_with=None):
    """(open units whose cwd is cwd, the unit whose tree this launch takes over). Item 13: `janus launch --resume-of X --cwd X's
    tree` may take X's own cwd, handing its dirty tree to the successor; X is closed once the successor has started. `share_with`
    is janus land's merge unit, which shares the conflicted unit's tree on purpose."""
    shared = [u["name"] for u in units if u.get("cwd") and Path(u["cwd"]).resolve() == cwd and u["name"] != name and cwd != cfg.root.resolve()]
    if share_with: shared = [x for x in shared if x != share_with]
    handover = resume_of if resume_of in shared else None
    return [x for x in shared if x != handover], handover

def launch_cwd(cfg, a, name):
    """(the unit's cwd, a note when launch makes no worktree). --new-worktree: <worktrees>/<unit>, made after every refusal
    check (finding 12); --cwd; else <worktrees>/<unit> when it exists; else the project root, and then launch says so (soak 44:
    a brief that expected "the worktree made at launch" got the project root in silence)."""
    cwd = cfg.p("worktrees", "worktrees") / name
    if getattr(a, "new_worktree", None) or (cwd.is_dir() and not a.cwd): return cwd.resolve(), None
    if a.cwd: return Path(a.cwd).resolve(), None
    return cfg.root.resolve(), (f"note: no worktree made for {name}: it runs in the project root {cfg.root.resolve()}. For a tree of its own "
                                "launch with --new-worktree <repo> (or --cwd <its worktree>)")

def prepare_remote_tree(cfg, hn, h, name, rcwd):
    """Only a successful exclusive mkdir identifies a remote unit directory this launch created."""
    root = h["root"]
    dirs = (f"{root}/worktrees", f"{root}/briefs", f"{root}/out/{name}", f"{root}/run", f"{root}/base")
    rc, out, _ = X(cfg, h, "mkdir -p " + " ".join(qp(x) for x in dirs)
                   + f" && {{ if mkdir {qp(rcwd)} 2>/dev/null; then echo created; else test -d {qp(rcwd)}; fi; }}"
                   + f" && cd {qp(rcwd)} && pwd -P")
    if rc: raise Err(f"cannot prepare {hn}:{rcwd}")
    lines = out.strip().splitlines()
    folder = lines[-1] if lines and lines[-1].startswith("/") else None
    return folder, bool(folder and lines == ["created", folder])

def new_worktree(repo, cwd, name, ref="main"):
    """Item 16b: make a fresh worktree of repo at cwd on a new branch name, started from ref. A unit that gets a tree of its own
    (janus launch had no way to; without --cwd it defaulted to the project state root)."""
    cwd.parent.mkdir(parents=True, exist_ok=True)
    rc, o, e = sh(["git", "-C", str(repo), "worktree", "add", "-b", name, str(cwd), ref], timeout=300)
    if rc: raise Err(f"git worktree add -b {name} {cwd} {ref} in {repo} failed: {(e or o).strip()[-160:]}")
    return cwd.resolve()

def settle_launch(bd, u, snap):
    """The unit's record as it is now (the lock was let go during the launch's remote part) with what the launch set on it since
    it was recorded starting: another command's change to it is kept, never written over."""
    cur = next((x for x in bd.units() if x["id"] == u["id"]), None)
    if cur is None: raise Err(f"{u['name']}: its record was closed while it started; inspect its runtime on {u['host']} before retrying")
    return {**cur, **{k: v for k, v in u.items() if snap.get(k) != v}}

def release_unqueued(cfg, mc, u):
    """A failed launch's budget reservation, released (done row, cost 0) when its run was never queued: nothing can spend it, and
    the record that would name it is closed or left starting. A queued run may be running: it is left for collect or reconcile."""
    if u.get("run") and u.get("task") is None: ledger_done(cfg, cfg.prov[mc["provider"]], u["run"], u["name"], 0, "launch-failed")

def already_launched(cfg, prev):
    from janus.actions.backlog import relaunch_cmd
    return f"{prev['name']} already launched on {prev.get('host')} (an open unit); to start it again: {relaunch_cmd(cfg, prev)}"

def shared_tree_refusal(a, local, cwd, shared):
    if shared and not (local and a.kind in ("review", "audit")):
        return f"refused: {cwd} is the cwd of open unit(s) {', '.join(shared)}; give the unit its own worktree (H9)"


def unit_preflight(cfg, a, text, cwd, no_tree, shared, n):
    """Validate a candidate before any reservation, record or copy. Keep the checked remote brief for the chosen host."""
    h = cfg.hosts[n]
    reason = shared_tree_refusal(a, h.get("local"), cwd, shared)
    if reason: raise Err(reason)
    if h.get("local"): return text, [], []
    if not h.get("root"): raise Err(f"{n} has no remote root configured")
    plan = brief_plan(cfg, h, a.unit, cwd, text)
    if no_tree:
        raise Err(f"refused: {a.unit} would run on {n} in a copy of the whole project root {cwd}; "
                  "launch with --new-worktree <repo> or --cwd <its worktree>")
    return plan


MANUAL_PLACEMENTS = "pending-launch-placement.json"

def remember_placement(cfg, name, request):
    """Remember only the inputs needed to re-evaluate a refused manual launch. A completed launch removes its request."""
    if cfg.run.dry or cfg.run.ro: return
    pending = cfg.jget(MANUAL_PLACEMENTS)
    if request is None:
        if name not in pending: return
        del pending[name]
    else: pending[name] = request
    cfg.jput(MANUAL_PLACEMENTS, pending)


def manual_placement_findings(cfg, hs, units):
    """A refused request remains actionable until its unit launches or its brief is withdrawn."""
    out = []
    for name, req in cfg.jget(MANUAL_PLACEMENTS).items():
        a = argparse.Namespace(unit=name, **req); brief = Path(a.brief)
        if not brief.is_file() or any(u["name"] == name for u in units):
            remember_placement(cfg, name, None); continue
        item = a.item
        try:
            txt = brief.read_text()
            if not item:
                match = re.search(r"^ITEM:[ \t]*(\S+)", txt, re.M)
                item = match.group(1) if match else None
            model = a.model or brief_model(cfg, brief) or pick_model(cfg, a.tier, a.kind)
            ok, why = model_ok(cfg, model)
            if not ok: raise Err(f"model {model}: {why}")
            mc = cfg.models[model]
            if mc.get("kind") == "api":
                budget = a.budget if a.budget is not None else budget_for(cfg, mc, a.kind, a.tier)[0]
                why = finish_refusal(cfg, mc, name, budget, units, but=[a.resume_of] if a.resume_of else [])
                if why: raise Err(why)
                pv = cfg.prov[mc["provider"]]
                if "cap_usd" in pv and committed(cfg, pv) + reserved(cfg, budget) > pv["cap_usd"]: raise Err("provider budget exhausted")
            cwd, no_tree = launch_cwd(cfg, a, name)
            shared, _ = cwd_taken(cfg, units, cwd, name, a.resume_of, a.share_with)
            def preflight(n):
                unit_preflight(cfg, a, txt, cwd, no_tree, shared, n)
            with cfg.unlocked():
                hn, build, why = choose(cfg, a, brief, mc, units, hs, feasibility=preflight, brief_text=txt, split_build=not no_tree)
            msg = f"can now use {hn} for its agent and {build} for builds; retry the original launch"
        except LockLost: raise
        except (Err, OSError, UnicodeError) as e: msg = f"cannot be placed: {e}"
        # The remote path check may release the writer lock while another launch clears or replaces this request.
        if req == cfg.jget(MANUAL_PLACEMENTS).get(name):
            out.append((f"placement:unit:{name}", f"manual launch {name}" + (f" [{item}]" if item else "") + f" ({brief}) {msg}"))
    return out

def launch_claim(cfg, a, brief, bd):
    """Read the live claim under the writer lock after each unlocked host operation."""
    name = a.unit; units = bd.units()
    prev = next((u for u in units if u["name"] == name), None)
    if prev: raise Err(already_launched(cfg, prev))
    if getattr(a, "auto", False) and a.item:   # fill: the item may have been launched meanwhile (a manual launch while the hosts answered)
        from janus.actions.backlog import auto_name_spent
        try: iss = work_issues(cfg)
        except Err as e: raise Err(f"refused: beads cannot be read to recheck item {a.item} ({e}): not launched")
        if auto_name_spent(cfg, name): raise Err(f"refused: unit name {name} is already spent: not launched again")
        linked = unit_items(cfg, [{"brief": str(brief)}], iss)
        if norm_item(a.item) not in linked and (linked or not getattr(a, "relaunch_of", None)):
            raise Err(f"refused: brief {brief} no longer links to ITEM {a.item}: not launched")
        cov = [u["name"] for u in holding_units(cfg, units) if norm_item(a.item) in unit_items(cfg, [u], iss)]   # read under the writer lock, which is held until the record below; a stranded host's unit covers it only when finished or relaunched
        if cov: raise Err(f"refused: item {a.item} is covered by open unit(s) {', '.join(cov)} now (launched while fill planned): not launched twice")
        why = item_eligible(cfg, a.item, units)   # and still ready, an agent's and not held, in beads now: an error refuses (fail closed)
        if why: raise Err(f"refused: item {a.item} is no longer eligible ({why}): not launched")
    return units


def unit_name_error(name, brief):
    if len(name) > 32:
        return f"brief {Path(brief).name}: unit name {name!r} has {len(name)} characters (limit 32)"
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        return f"brief {Path(brief).name}: unit name {name!r} must match [a-z][a-z0-9_-]{{0,31}}"


def cmd_launch(cfg, a):
    if cfg.run.dry: cfg.run.ro = True
    name = a.unit
    bad = unit_name_error(name, getattr(a, "brief", None) or f"{name}.md")
    if bad: raise Err(bad)
    bd = Beads(cfg); units = bd.units(); prev = next((u for u in units if u["name"] == name), None)
    if prev: raise Err(already_launched(cfg, prev) + (f"; a review takes a name of its own: janus launch <name> --kind review --of {name}" if a.kind == "review" else ""))   # a review under an open unit's name made a second row for it (2026-11-24)
    brief = Path(a.brief) if a.brief else cfg.p("briefs", "briefs") / f"{name}.md"
    if not brief.is_file(): raise Err(f"brief {brief} not found")
    original = brief.read_text()
    requested_model = a.model
    if not a.model: a.model = brief_model(cfg, brief)   # the brief's MODEL: line, checked like --model below
    if a.model:   # an explicit model passes the same enabled and budget checks as a routed one (M1)
        if a.model not in cfg.models: raise Err(f"unknown model {a.model}")
        ok, w = model_ok(cfg, a.model)
        if not ok: raise Err(f"model {a.model}: {w}")
    route_note = []
    mname = a.model or pick_model(cfg, a.tier, a.kind, note=route_note)
    for n_ in route_note: say(f"note: {n_}")
    mc = cfg.models[mname]
    hs = getattr(a, "probes", None)
    if hs is None:
        with cfg.unlocked(): hs = probe_all(cfg); ag = herdr_agents(cfg)
    else: ag = {}
    requested_cwd, new_tree = a.cwd, getattr(a, "new_worktree", None)
    if new_tree and requested_cwd: raise Err("--cwd with --new-worktree: --new-worktree makes its own worktree (drop --cwd)")
    checked, rejected = {}, {}
    while True:
        units = launch_claim(cfg, a, brief, bd)
        try: current_brief = brief.read_text()
        except (OSError, UnicodeError) as e: raise Err(f"refused: brief {brief} became unreadable: {e}")
        if current_brief != original: raise Err(f"refused: brief {brief} changed while checking the hosts; retry the launch")
        ok, why = model_ok(cfg, mname)
        if not ok: raise Err(f"model {mname}: {why}")
        for x in units: x.setdefault("state", unit_state(x, hs, ag))
        a.cwd, a.new_worktree = requested_cwd, new_tree
        if a.kind == "review" and a.of and not (a.cwd or a.new_worktree):
            a.cwd = next((x.get("cwd") for x in units if x["name"] == a.of), None)
        if not (a.cwd or a.new_worktree or getattr(a, "allow_main", False)):
            from janus.actions.backlog import fill_repo
            a.new_worktree = fill_repo(cfg, name, brief)
        cwd, no_tree = launch_cwd(cfg, a, name)
        shared, handover = cwd_taken(cfg, units, cwd, name, getattr(a, "resume_of", None), getattr(a, "share_with", None))
        def preflight(n):
            return shared_tree_refusal(a, cfg.hosts[n].get("local"), cwd, shared) or rejected.get((n, cwd, no_tree))
        try:
            hn, build, why_place = choose(cfg, a, brief, mc, units, hs, exclude=getattr(a, "exclude_hosts", None),
                                          feasibility=preflight, brief_text=original, split_build=not no_tree)
        except PlacementError:
            if not getattr(a, "auto", False):
                request = {k: getattr(a, k, None) for k in ("kind", "tier", "budget", "item", "host", "test_host", "cwd", "new_worktree", "resume_of", "share_with")}
                remember_placement(cfg, name, {**request, "brief": str(brief.resolve()), "model": requested_model})
            raise
        key = (hn, cwd, no_tree)
        if cfg.hosts[hn].get("local") or key in checked: break
        # The path check may use ssh. A competing launch can claim this item, tree, name or capacity in the meantime.
        try:
            with cfg.unlocked(): checked[key] = unit_preflight(cfg, a, original, cwd, no_tree, [], hn)
        except LockLost: raise
        except (Err, OSError) as exc: rejected[key] = str(exc)
    if handover:   # finding 5: the handover is refused BEFORE the successor starts, never after it launched
        from janus.actions.lifecycle import uncollected
        hand = next((x for x in units if x["name"] == handover), None)
        why = None if cfg.run.dry else uncollected(cfg, hand)
        if why: raise Err(f"refused: --resume-of {handover}: {why}")
        hst = (hand or {}).get("state") or (unit_state(hand, hs, ag) if hand else "unknown")
        what = f"still {hst}" if hst != "unknown" else "in an unknown state (its host could not say whether it runs)"
        if agent_live(hand or {}, hst):
            raise Err(f"{handover}: cannot hand over its tree: its agent is {what}; stop it first (janus stop {handover}), then hand its tree over")
    if main_checkout(cwd) and not a.allow_main: raise Err(f"refused: {cwd} is a main checkout with linked worktrees; use a worktree (or --allow-main)")
    h = cfg.hosts[hn]; local = h.get("local", False)
    outd = cfg.p("out", "out") / name   # made only once every refusal is behind (brief_plan below): a refused launch leaves nothing
    rbrief, rcwd = str(brief), str(cwd)
    budget = None
    if mc["kind"] == "api":
        budget, bwhy = (a.budget, "--budget") if a.budget is not None else budget_for(cfg, mc, a.kind, a.tier)
        why_place += f"; budget ${budget:g} ({bwhy})"
        why = finish_refusal(cfg, mc, name, budget, units, but=[x for x in (getattr(a, "resume_of", None),) if x])   # item 4: the open units' money stays theirs
        if why: raise Err(why)
    say(f"launch {name}: model={mname} host={hn} builds on {build} ({why_place}) cwd={cwd}")
    if no_tree: say(no_tree)
    btext, bcopy, bnotes = checked.get(key, (original, [], []))
    for note in bnotes: say(f"note: {note}")
    if not local and (bcopy or btext != original):
        say(f"brief for {hn}: {len(bcopy)} file(s) copied to {h['root']}/ctx/{name}, paths rewritten")
    if mc["kind"] == "api":
        read_secret(cfg.prov[mc["provider"]])   # the secret store answers before anything is reserved or recorded
        ok, w = model_ok(cfg, mname)
        if not ok and "ledger" in w: raise Err(f"refused: {w}")
    # A resumed unit continues its original report (--report or --resume-of only, never a path from the brief's prose); the
    # unit records it, so check and the Stop hook read that report.
    report = resume_report(cfg, a, brief); seed = None if report else seed_report(cfg, a)
    if report and report.exists():
        r = reopened(report.read_text())
        if r is not None and not cfg.run.dry: atomic_write(report, r)
    if getattr(a, "new_worktree", None):   # item 16b (finding 12): make the tree only now, after every refusal check
        ref = getattr(a, "from_ref", None) or cfg.c.get("landing", {}).get("branch") or "main"
        if cfg.run.dry: say(f"+ git -C {a.new_worktree} worktree add -b {name} {cwd} {ref}")
        else: cwd = new_worktree(Path(a.new_worktree).resolve(), cwd, name, ref)
        rcwd = str(cwd)
    # a relaunch carries its stranded original's changes as last synced, applied before the tree is copied anywhere (they travel as
    # uncommitted changes); a 3-way merge only in the tree made just now, which is rolled back whole if it does not apply
    carried = carry_patch(cfg, a.relaunch_of, cwd, fresh=bool(getattr(a, "new_worktree", None))) if getattr(a, "relaunch_of", None) and not cfg.run.dry else None
    if not cfg.run.dry: outd.mkdir(parents=True, exist_ok=True)
    # Record the unit before anything starts (fixes5 item 10), claimed in_progress so bd ready never lists it (H7).
    pred = None
    u = {"v": UNIT_V, "host": hn, "build": build, "model": mname, "vendor": mc.get("vendor"), "kind": a.kind, "tier": a.tier, "brief": str(brief),
         "cwd": str(cwd), "rcwd": rcwd, "started": int(now()), "via": "starting", "budget": budget}
    preferred_build, source, build_needs = placement_inputs(cfg, name, original)
    if a.test_host or source == "TEST-HOST": u["preferred_build"] = a.test_host or preferred_build
    if build_needs: u["build_needs"] = build_needs
    if no_tree: u["implicit_project_root"] = True
    if not cfg.run.dry: u["busy"] = {**busy_mark("launch"), "phase": "preparing"}   # the remote part below runs without the writer lock: this says so (check: unit:<n>:interrupted)
    if a.of: u["of"] = a.of   # the unit a review checks (review:<unit> for a critical unit needs a later review of it)
    if getattr(a, "relaunch_of", None): u["relaunch_of"] = a.relaunch_of   # fill took over a stranded unit's item (close --duplicate-of reads it)
    if report: u["report"] = str(report); u["resume"] = True
    elif seed: u["resume"] = True   # its own out/<unit>/REPORT.md, seeded below
    item = a.item or (re.search(r"^ITEM:\s*(\S+)", brief.read_text(), re.M) or [None, None])[1]
    if item: u["item"] = item
    rig = getattr(a, "rigor", None) or (re.search(r"^RIGOR:\s*(\S+)", brief.read_text(), re.M) or [None, None])[1]   # --rigor, else the brief's RIGOR: line
    if rig: u["rigor"] = check_level(rig.lower(), "--rigor" if getattr(a, "rigor", None) else f"RIGOR: in {brief.name}")
    level = level_of(cfg, u)
    if cfg.run.dry: say(f"+ bd create unit:{name}; bd update --status in_progress")
    else:
        # the record is the description from the start (unit_record reads it until the notes are written): a status reading the
        # issue between create and save got a record without its host (KeyError 'host', 2026-11-24)
        u["id"] = bd.create(f"unit:{name}", "unit", json.dumps({k: v for k, v in u.items() if not k.startswith("_")})); u["name"] = name
        bd.run("update", u["id"], "--status", "in_progress"); bd.save(u)
        old = next((x for x in units if x["name"] == getattr(a, "relaunch_of", None)), None)
        if old: bd.save({**old, "relaunched": name})   # the stranded original names its relaunch: check and the monitor pair them when its host returns
    if seed and not cfg.run.dry: write_seed(seed, outd / "REPORT.md")
    if carried and not report:   # the relaunch's own report says what it carries (a fresh one when the original left none here)
        rep = outd / "REPORT.md"; mt = rep.stat().st_mtime if seed else None
        atomic_write(rep, (rep.read_text() if seed else "VERDICT: PENDING\n").rstrip("\n") + f"\n\n{carried}\n")
        if mt: os.utime(rep, (mt, mt))   # the seed keeps the original's age (write_seed): its old lines still count for nothing
    start = report if report and report.exists() else outd / "REPORT.md" if (seed or carried) and not cfg.run.dry else None   # the report it starts from
    env = {"JANUS_ROLE": "agent", "JANUS_REPORT": str(report or outd / "REPORT.md"), "JANUS_UNIT": name, "JANUS_PROJECT": project_id(cfg), "JANUS_ROOT": str(cfg.root), "JANUS_RIGOR": level, "JANUS_BOARD": board_path(cfg, h),
           **({"BOARD_DIR": str(board_dir(cfg))} if local else {})}   # remote: <root>/bin/board.sh finds <root>/board itself
    if not cfg.run.dry:
        # Once this write succeeds, a lost launcher may already have touched the host.
        u["busy"]["phase"] = "starting"
        bd.save(u)
    snap = dict(u)
    def record_start_target(route):
        if cfg.run.dry: return
        # Capture the target and its run/session before the host can accept a start, so a crash
        # after acceptance can be reconciled using independent host observations.
        with cfg.writer():
            u["busy"] = {**u["busy"], "phase": "submitting", "route": route}
            bd.save(settle_launch(bd, u, snap))
    try:
        with cfg.unlocked():   # the copy, the queueing and the start take minutes on a slow host: an ack must not wait for them (the unit is recorded starting, busy)
            if not local:
                root = h["root"]; rcwd = f"{root}/worktrees/{name}"; rbrief = f"{root}/briefs/{name}.md"
                env["JANUS_REPORT"] = f"{root}/out/{name}/REPORT.md"
                folder, remote_fresh = prepare_remote_tree(cfg, hn, h, name, rcwd)
                if folder: u["rcwd_abs"] = folder
                cmd = ["rsync", "-a", "--delete", "-e", " ".join(SSH), *EXCL, *foreign_excludes(cfg, hn, h, str(cwd)), f"{cwd}/", f"{h['ssh']}:{rcwd}/"]
                if cfg.run.dry: say("+ " + shlex.join(cmd))
                else:
                    rc, o, e = sh(cmd, timeout=900)
                    if rc: raise Err(f"rsync to {hn} failed (exit {rc}): {(e or o).strip()[-160:]}")
                # base/<unit>: the tree as sent, so collect can bring back only the agent's changes as a patch (H9)
                X(cfg, h, f"rm -rf {qp(f'{root}/base/{name}')} && cp -a {qp(rcwd)} {qp(f'{root}/base/{name}')}", timeout=300)
                repo, why_repo = seed_repo(cfg, h, name, cwd, rcwd)   # the repository there: the unit commits, merges and lands on its own host
                if repo: u.update(repo=repo)
                else: say(f"note: {name}'s copy on {hn} is a snapshot without git ({why_repo}); its changes come back with janus collect")
                if not cfg.run.dry: write_cap(cfg, hn, h)   # the lane's admission and the agent's reservation use it
                lsh, lcf = lane_runner(cfg, hn, h, name, rcwd, level)
                put_script(cfg, h, f"{root}/run/{name}.lane", lsh); put_script(cfg, h, f"{root}/run/{name}.lane.json", lcf, "644")
                put_script(cfg, h, f"{root}/bin/lane.py", (Path(lane.__file__)).read_text(), "644")   # the shared queueing core, run there
                if not cfg.paths.get("board"):
                    for n, t in board_shipped(cfg): put_script(cfg, h, f"{root}/bin/{n}", t)   # the shipped board there (outbox)
                ship_context(cfg, h, name, bcopy)
                if memory_text(cfg): put_script(cfg, h, agent_memory_path(cfg, h), memory_text(cfg) + "\n", "644")   # the header names it: decisions and facts, read on need
                put_script(cfg, h, rbrief, brief_header(cfg, hn, h, name, rcwd, local, build, env["JANUS_REPORT"], brief_text=btext, pred=pred, repo=u.get("repo"), level=level) + btext, "644")
                if start:   # a resumed unit starts from the report it continues; there it writes <root>/out/<unit>/REPORT.md, its own
                    put_script(cfg, h, f"{root}/out/{name}/REPORT.md", start.read_text(), "644")
                else: X(cfg, h, f"[ -s {qp(env['JANUS_REPORT'])} ] || echo {shlex.quote(REPORT_SEED)} > {qp(env['JANUS_REPORT'])}")
            rep = outd / "REPORT.md"
            if not report and not rep.exists() and not cfg.run.dry: rep.write_text(REPORT_SEED + "\n")
            if local:   # the brief with janus's header (the park rule) as the agent reads it: out/<unit>/<brief name>
                rbrief = str(outd / (brief.name if (outd / brief.name).resolve() != brief.resolve() else "janus-" + brief.name))
                if not cfg.run.dry: atomic_write(Path(rbrief), brief_header(cfg, hn, h, name, rcwd, True, build, env["JANUS_REPORT"], brief_text=btext, pred=pred, level=level, implicit_project_root=bool(no_tree)) + btext)
            u["rbrief"] = rbrief
            prompt = agent_prompt(cfg, name, rbrief, hn, env["JANUS_REPORT"], budget=budget, level=level)
            u["rcwd"] = rcwd
            if mc["kind"] == "api":
                X(cfg, h, ensure_lanes(h, cfg))
                if local and not cfg.run.dry: write_cap(cfg, hn, h)
                # the budget is reserved (cap check and the run's running row, under the ledger's lock) before anything is queued
                run = reserve_budget(cfg, mc, name, budget); u.update(run=run, runs=[run])
                record_start_target("pueue")
                if local:
                    cmd = shlex.join([sys.executable, str(JANUS_SELF), "api-run", name, "--run", run, "--model", mname, "--budget", str(budget),
                                      "--brief", rbrief, "--cwd", rcwd, "--report", env["JANUS_REPORT"]])
                    rc, o, e = X(cfg, h, f"{pueue(h)} add -g agents -l {tag(cfg, name)} -w {shlex.quote(rcwd)} --print-task-id -- {pq(cmd)}", env=env)
                else:
                    rc, o, e = api_remote(cfg, h, name, mc, rbrief, rcwd, budget, prompt, env, run=run)
                if not cfg.run.dry and (rc in (124, 255) or (not rc and not o.strip().isdigit())):
                    raise StartUnconfirmed(f"{name}: pueue submission outcome unknown on {hn}; janus status names its recovery")
                if rc and not cfg.run.dry: ledger_done(cfg, cfg.prov[mc["provider"]], run, name, 0, "launch-failed")
                if rc: raise Err("pueue add failed: " + (e or o).strip()[:100])
                u.update(via="pueue", task=int(o.strip() or 0))
                if not cfg.run.dry:   # launched means started (or queued for a slot, or already done), never a run that died at once
                    st, why = confirm_started(cfg, h, u["task"])
                    if st == "died":
                        ledger_done(cfg, cfg.prov[mc["provider"]], run, name, 0, "died-at-start")
                        raise Err(f"the run died at once ({why}); nothing is running")
                    u["start_state"] = st
                    say(f"{name}: run {st}" + (" (waiting for an agents slot)" if st == "queued" else " (exit 0)" if st == "finished" else
                                                "" if st == "running" else f": not confirmed running (pueue {hn}:{u['task']} is {st})"))
                unit_tab(cfg, u, mname, hn, h)
            elif local:
                pane, tab = new_tab(cfg, TAB_SEP.join((name, mname, hn)), cwd) if not cfg.run.dry else ("pane", "tab")
                u.update(pane=pane, tab=tab)
                if not cfg.run.dry:
                    wait_shell(pane, name)
                    envs = {**env, **({"OPENCODE_CONFIG_CONTENT": json.dumps({"model": mc["model"]})} if mc["kind"] == "opencode" else {})}
                    # the pane's shell inherited herdr's environment: drop what must not reach an agent, then set the unit's own
                    herdr("pane", "run", pane, "unset ANTHROPIC_API_KEY CLAUDE_CODE_MESSAGING_TOKEN HERDR_PANE_ID CLAUDE_CODE_SESSION_ID; "
                          + "; ".join(f"export {k}={shlex.quote(v)}" for k, v in envs.items()) + f"; echo env-'{name}'")
                    sh(["herdr", "pane", "wait-output", pane, "--match", f"env-{name}", "--timeout", "10000"], timeout=15)
                    record_start_target("herdr")
                    r = sh(["herdr", "agent", "start", name, "--kind", mc["kind"], "--pane", pane, "--timeout", "90000", "--", *agent_args(mc)], timeout=100)
                    if r[0] == 124: raise StartUnconfirmed(f"{name}: Herdr start timed out; janus status names its recovery")
                    d = past_dialogs(*herdr_screen(name, pane), tries=6, codex_folder=(hn, str(cwd)) if mc["kind"] == "codex" else None,
                                     fresh=bool(getattr(a, "new_worktree", None)))
                    if d: raise Err(f"{name}: {d}")
                    herdr("agent", "prompt", name, prompt)
                    u.update(via="herdr", pid=findkey(herdr("pane", "process-info", "--pane", pane), "pid"))
                    agent_res(cfg, hn, h, name, u.get("pid"))
                else: say(f"+ herdr tab create / agent start {name} --kind {mc['kind']} / agent prompt")
            else:
                tm = tmux_name(cfg, name); u.update(tmux=tm, _tm=tm)   # a failed start stops this session (it kept running beside a relaunch: two rows)
                if per_turn(mc):   # one process per turn: the brief goes on its command line, the session id is janus's own
                    sid = turn_session(name); msgf = f"{h['root']}/run/{name}.msg"
                    u.update(turns=True, session=sid); record_start_target("tmux")
                    u.update(via="tmux", tmux=tm, turns=True, session=sid, pid=start_turn(cfg, h, tm, turn_command(cfg, h, mc, rcwd, env, sid, msgf), prompt, msgf))
                else:
                    e = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
                    inner = f"cd {qp(rcwd)} && exec env {e} {agent_scope(cfg, h, mc)}{shlex.join(tool_argv(mc, prompt))}"   # fixes5 item 7
                    record_start_target("tmux")
                    dialogs = {"codex_folder": (hn, u.get("rcwd_abs", rcwd)), "fresh": remote_fresh and not a.cwd} if mc["kind"] == "codex" else {}
                    u.update(via="tmux", tmux=tm, pid=start_tmux(cfg, h, tm, inner, **dialogs))
                if not cfg.run.dry: u["start_state"] = "running"
                if not cfg.run.dry: agent_res(cfg, hn, h, name, u["pid"])
                if not cfg.run.dry:
                    pane, tab = new_tab(cfg, TAB_SEP.join((name, mname, hn)), cwd)
                    herdr("pane", "run", pane, f"ssh -t {shlex.quote(h['ssh'])} tmux attach -t {shlex.quote(tm)}"); u.update(pane=pane, tab=tab)
    except Err as ex:
        if isinstance(ex, LockLost): raise
        if isinstance(ex, StartUnconfirmed):
            u["busy"] = {**u["busy"], "unconfirmed": True}
            bd.save({**settle_launch(bd, u, snap), "via": "starting"})
            raise
        if not cfg.run.dry:
            release_unqueued(cfg, mc, u)
            u = settle_launch(bd, u, snap); u["via"] = "failed"; u.pop("busy", None); bd.save(u); bd.comment(u["id"], f"{ts()} launch failed: {ex}")
            bd.run("close", u["id"], "--reason", "launch failed")
            if u.get("tab"): herdr("tab", "close", u["tab"])
            if u.get("_tm"): hrun(h, f'PATH="$HOME/.local/bin:{h.get("bin", "")}:$PATH"; tmux kill-session -t {tmux_target(u["_tm"], False)} 2>/dev/null; true')
        raise
    except Exception:   # a crash: the record stays starting + busy (check names it interrupted); a budget never queued is released
        if not cfg.run.dry and (u.get("busy") or {}).get("phase") != "submitting": release_unqueued(cfg, mc, u)
        raise
    a.placed_host = hn
    if cfg.run.dry: return
    remember_placement(cfg, name, None)
    u = settle_launch(bd, u, snap); u.pop("busy", None)
    bd.save(u); bd.comment(u["id"], f"{ts()} launched {a.kind} on {hn} model {mname} via {u['via']}")
    chk = f"herdr {name}" if u["via"] == "herdr" else f"pueue {hn}:{u['task']}" if u["via"] == "pueue" else f"tmux {hn}:janus-{name}"
    board(cfg, "post", name, "status", f"launched ({mname}, {hn})",
       env={"BOARD_MACHINE": hn, "BOARD_BRIEF": str(brief), "BOARD_CHECK": chk, "BOARD_REPORT": str(report_path(cfg, u)), "BOARD_TOOL": model_tool(mc), "BOARD_MODEL": mname})   # row 26: a resumed unit's own report
    st = u.get("start_state", "running" if u["via"] == "herdr" else "unknown")
    say((f"launched {name} on {hn} via {u['via']}" if st in ("running", "queued", "finished") else f"queued {name} on {hn} via {u['via']}, NOT confirmed running ({st})")
        + (f" (task {u['task']}{', waiting for an agents slot' if st == 'queued' else ''})" if u.get("task") is not None else ""))
    if handover:   # item 13: the successor has the predecessor's tree; close the predecessor now (its dirty tree stays)
        from janus.actions.lifecycle import cmd_close
        try: cmd_close(cfg, argparse.Namespace(unit=handover, force=True, handover=True, reason=f"handed its worktree to {name} (janus launch --resume-of)"))
        except Err as ex: say(f"note: {handover} not closed: {ex}")

# Item 30: a `/`-word must not be read as a path when it is only the separator of a KEY= list in prose (`FMT=/CLIPPY=`
# was read as the absolute path `/CLIPPY`, and a remote launch was refused for a path the brief never named): the trailing
# lookahead rejects a candidate whose next character is still a path character (a maximal word) or `=` (a KEY= boundary).
PATH_RX = re.compile(r"(?<![\w.:/~$>)\]}*-])(/[A-Za-z0-9._@+-][A-Za-z0-9._@+/-]*)(?![A-Za-z0-9._@+/=-])")

def brief_paths(text):
    """Every absolute path the brief names (trailing dots stripped), in order, once."""
    return list(dict.fromkeys(m.group(1).rstrip(".") for m in PATH_RX.finditer(text) if len(m.group(1)) > 1))

def brief_plan(cfg, h, name, cwd, text):
    """(text for the remote agent, [(local path, path relative to the project root)] to copy, notes). A path in the unit's tree
    becomes the same path in its copy there; a path under the project's root (reports, logs, briefs) that exists here is copied
    to <root>/ctx/<unit>/ and rewritten to the copy (the root itself: that folder); a missing one under out/<unit> becomes the
    host's out/<unit>; other existing local paths must be accessible there. Prose may also name routes or files yet to be created."""
    root = h["root"]; ctx = f"{root}/ctx/{name}"; pr = cfg.root.resolve(); cw = Path(cwd).resolve()
    rep, copy, ask, notes = {}, [], [], []
    for p in brief_paths(text):
        q = Path(p)
        try: rq = q.resolve()
        except OSError: rq = q
        if p.startswith(str(root).rstrip("/") + "/") or p == root: continue   # already a path there
        if rq == cw or cw in rq.parents: rep[p] = f"{root}/worktrees/{name}" + ("/" + str(rq.relative_to(cw)) if rq != cw else ""); continue
        if rq == pr: rep[p] = ctx; notes.append(f"{p} is the project root: named as {ctx} (only the files the brief names are copied)"); continue
        if pr in rq.parents:
            rel = rq.relative_to(pr)
            if q.exists(): rep[p] = f"{ctx}/{rel}"; copy.append((str(rq), str(rel))); continue
            od = cfg.p("out", "out").resolve()
            if od / name in (rq, *rq.parents): rep[p] = f"{root}/out/{rq.relative_to(od)}"; continue   # the host's own out/<unit>
            continue
        if q.exists(): ask.append(p)
    if pr in [Path(p).resolve() for p in rep if rep[p] == ctx]:   # the root is named (B = <root>): B/out/x.md and out/x.md files too
        have = {r for _, r in copy}
        for m in re.finditer(r"(?<![\w./~$-])([A-Za-z0-9._-]+(?:/[A-Za-z0-9._@+-]+)+)", text):
            t = m.group(1).rstrip("."); parts = t.split("/")
            for rel in ("/".join(parts), "/".join(parts[1:]), ".janus/" + "/".join(parts), ".janus/" + "/".join(parts[1:])):
                f = pr / rel
                if rel and rel not in have and f.is_file() and pr in f.resolve().parents and not f.resolve().is_relative_to(cw):
                    have.add(rel); copy.append((str(f.resolve()), rel)); break
    if ask:   # must exist on the host as named (a system path, a path of that host)
        rc, o, e = hrun(h, "for p in " + " ".join(shlex.quote(x) for x in ask) + '; do [ -e "$p" ] || echo "$p"; done', timeout=30)
        missing = [x for x in o.splitlines() if x.strip()] if rc == 0 else ask
        if missing: raise Err(f"refused: the brief names path(s) the agent on that host cannot reach (not in its tree, not under the project root here, "
                              f"not on the host): {', '.join(missing[:8])}{' ...' if len(missing) > 8 else ''}")
    for p in sorted(rep, key=len, reverse=True): text = re.sub(r"(?<![\w.:/~$>)\]}*-])" + re.escape(p) + r"(?![A-Za-z0-9_@+/-]|\.[A-Za-z0-9_@+/-])", lambda m, r=rep[p]: r, text)
    return text, copy, notes

def ship_context(cfg, h, name, copy):
    """Copy the brief's files under the project root to <root>/ctx/<unit>/ on the host (one rsync, relative paths kept)."""
    if not copy: return
    ctx = f"{h['root']}/ctx/{name}"
    if cfg.run.dry: say(f"+ copy to {h.get('ssh')}:{ctx}/: " + ", ".join(r for _, r in copy)); return
    X(cfg, h, f"mkdir -p {qp(ctx)}")
    lst = "".join(r + "\n" for _, r in copy)
    rc, o, e = sh(["rsync", "-a", "-r", "--files-from=-", "-e", " ".join(SSH), f"{cfg.root.resolve()}/", f"{h['ssh']}:{ctx}/"], inp=lst, timeout=600)
    if rc: raise Err(f"copying the brief's files to {h.get('ssh')} failed: {(e or o).strip()[-160:]}")
