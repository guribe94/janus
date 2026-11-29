"""Build and test jobs in each host's own pueue lanes: job scripts, admission, status, cancel, busy, orphans, thrash.

janus run / janus cancel / janus busy / janus thrash, and the job queries every layer above uses (task_status, task_rc,
job_state, unit_jobs, orphan_jobs)."""
import argparse, calendar, concurrent.futures as cf, hashlib, json, os, re, shlex, subprocess, sys, time
from pathlib import Path
from janus.rigor import LEVELS, R, project_level
from janus.beads import Beads
from janus.board import board
from janus.cache import cache_key, input_hashes, lookup as cache_lookup, record as cache_record, settle as cache_settle
from janus import lane
from janus.cap import cap_call, cap_lib, cap_nums, capv, class_rows, host_cap
from janus.context import Err, LockLost, JANUS_SELF, SSH, atomic_write, fl, hrun, now, pq, qp, say, sh, ts
from janus.platform import ARCH, CACHE_ENV, MAXRSS_PY, cache_env_sh
from janus.project import own_label, tag, untagged
from janus.probe import MARK_KINDS, MARKS, host_facts, host_liveness, mark_of, probe, probe_all, pueue, queue_snapshot
from janus.templates import ADMIT
from janus.units import agent_ended, unit_state

# A job belongs to the host's pueue daemon, never to the ssh connection that queued it: if the caller dies the job keeps running,
# and its log and exit code stay under <root>/runs/<jid>.{log,rc} on that host for `janus collect <host>:<task>`.

# Opt-in per host: [hosts.X] shared = true, thrash_psi (memory PSI avg10, default 40), thrash_min (default 5). When the host's
# memory pressure stays over thrash_psi for thrash_min, the newest admitted job of THIS project there (a job janus run recorded
# in .janus/runs/jobs, running past admission) is stopped (cancel_job: its files saved, pueue kill, its container or scope by
# name) and re-queued on another host where it may run, else on the same host (it waits for admission). Nothing else is touched.

def job_state(hs, ref):
    """(state, exit code) of job <host>:<task> from the probes: queued | admission (running, waiting in janus's admission) |
    running | done | gone (no such task any more) | unknown (host unreachable) | paused, stashed, locked."""
    hn, _, tid = ref.partition(":"); p = hs.get(hn) or {}
    if not p.get("ok") or (p.get("pueue") or {}).get("tasks") is None: return "unknown", None
    t = ((p.get("pueue") or {}).get("tasks") or {}).get(tid)
    if not t: return "gone", None
    rc = task_rc(t)
    if rc is not None: return "done", rc
    k = t["status"] if isinstance(t["status"], str) else next(iter(t["status"]), "")
    if k == "Running": return ("admission" if job_of(t) in p.get("waitjob", []) else "running"), None
    return k.lower(), None

def job_progress(hs, ref):
    """(state, exit code, since, usual) of job <host>:<task>: job_state's answer; since: when it started running, or was queued
    while it waits (pueue queue or admission), in epoch seconds, None when unknown; usual: the median seconds of its job class
    on that host (the host's own cap.sh history), None without one. The one reading the age finding and the monitor share."""
    st, rc = job_state(hs, ref); hn, _, tid = ref.partition(":"); p = hs.get(hn) or {}
    t = ((p.get("pueue") or {}).get("tasks") or {}).get(tid) or {}
    s = t.get("status"); info = next(iter(s.values()), {}) if isinstance(s, dict) else {}; waits = st in ("queued", "admission")
    try: since = time.mktime(time.strptime(((not waits and info.get("start")) or info.get("enqueued_at") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError: since = None
    res = next((f for f in (l.split() for l in p.get("res", [])) if len(f) > 5 and f[5] == f"{job_of(t)}.res"), None)   # pid cores mb start class file
    if since is None and res and not waits and res[3].isdigit(): since = int(res[3])
    usual = next((c["expect_s"] for c in class_rows(p) if res and c["class"] == res[4]), None)
    return st, rc, since, usual

def unit_jobs(cfg, hs, name):
    """The unit's own jobs that have not finished (pueue label unit:<name>@<project>, any host): ['<host>:<task>']."""
    return [f"{hn}:{tid}" for hn, p in hs.items() for tid, t in ((p.get("pueue") or {}).get("tasks") or {}).items()
            if own_label(cfg, t) == f"unit:{name}" and task_rc(t) is None]

def save_task_log(cfg, h, u, tid, remove=False):
    """Keep a pueue task's log under out/<unit>/task-<id>.log (the agent's stdout and stderr), then optionally remove the task."""
    rc, o, e = hrun(h, f"{pueue(h)} log {int(tid)} --full", timeout=60)
    if rc == 0 and not cfg.run.dry:
        od = cfg.p("out", "out") / u["name"]; od.mkdir(parents=True, exist_ok=True); atomic_write(od / f"task-{tid}.log", o)
        if remove: hrun(h, f"{pueue(h)} remove {int(tid)} 2>/dev/null; true")
    return rc == 0

LANES = ("jobs", "place")   # place: jobs waiting for a host (--needs)

# Class age limits: minutes a job has RUN (from its start, never from enqueue: row 214). A running job over its limit is stuck
# only after STALL_MIN minutes without progress (no output, no CPU); a job still waiting (queued, or held by admission) has the
# lane's wait limit instead. janus.toml [lanes.<lane>] age_min, stall_min and wait_min override them.
AGE_MIN = {"jobs": 120, "place": 240}
STALL_MIN = 30

LSSH = [*SSH, "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]

WAIT_STEP = 300   # item 21: the longest a caller waits on one pueue wait before reporting the host's admission reason

def lane_age(cfg, lane): return cfg.c.get("lanes", {}).get(lane, {}).get("age_min", AGE_MIN.get(lane, 120))

def lane_wait(cfg, lane): return cfg.c.get("lanes", {}).get(lane, {}).get("wait_min", AGE_MIN.get(lane, 120))

def lane_stall(cfg, lane): return cfg.c.get("lanes", {}).get(lane, {}).get("stall_min", STALL_MIN)

def slots(h, cfg=None):
    """pueue parallel limit of a host's jobs lane: the jobs its cores hold (cores // cores_per_job). Pueue only orders the
    work; each job still waits for admission by reservations (runs/cap.sh), which also counts memory."""
    n = cap_nums(cfg, h); return max(1, n["cores"] // n["cpj"])

def agent_res(cfg, hn, h, name, pid):
    """An interactive agent's reservation (runs/agent-<unit>.res, its pane's pid), as API agents write theirs: the shell admission
    (cap.sh) then counts it like the launcher does (review-fixes8 #3); it is dropped when the pid is gone."""
    if not pid: return
    write_cap(cfg, hn, h); mb = cap_call(h, f"cap_mb agent {cap_nums(cfg, h)['agmb']} 0") or cap_nums(cfg, h)["agmb"]   # the host's own rule
    hrun(h, f"mkdir -p {qp(h['_rd'])} && echo '{int(pid)} 0 {int(mb)} {int(now())} agent' > {qp(h['_rd'] + f'/agent-{name}.res')}")

def ensure_lanes(h, cfg=None):
    p = pueue(h); n = slots(h, cfg)
    g = {"agents": 1, "jobs": n} | ({"place": 16} if h.get("local") else {})
    return "; ".join(f"{p} group add -p {int(k)} {shlex.quote(g_)} >/dev/null 2>&1" for g_, k in g.items()) + "; true"

def runs_dir(cfg, h): return h["_rd"]

def write_cap(cfg, hn, h):
    """Write runs/cap.sh on host h (write-then-rename): waiting jobs pick up the current rule at their next poll."""
    rd = h["_rd"]
    if h.get("local"): Path(rd).mkdir(parents=True, exist_ok=True); atomic_write(Path(rd) / "cap.sh", cap_lib(cfg, hn, h)); return 0, "", ""
    d = qp(rd); return hrun(h, f"mkdir -p {d} && cat > {d}/.cap.sh.$$ && mv -f {d}/.cap.sh.$$ {d}/cap.sh", inp=cap_lib(cfg, hn, h))

def tend_cap(cfg, hs, log):
    """Rewrite each reachable host's runs/cap.sh when the rule janus renders for it differs from the one last written there (a
    new release, or a [capacity] or [hosts] change): jobs waiting for admission re-read it at their next poll. Without this a rule
    change reached a host only with its next launch or job, and a host paused by the old rule took none."""
    done = cfg.jget("cap-written.json"); new = dict(done)
    for hn, h in cfg.hosts.items():
        if not (hs.get(hn) or {}).get("ok"): continue
        digest = hashlib.sha1(cap_lib(cfg, hn, h).encode()).hexdigest()
        if done.get(hn) == digest: continue
        with cfg.unlocked(): rc, _, e = write_cap(cfg, hn, h)
        if rc == 0: new[hn] = digest; log(f"capacity rule rewritten on {hn}")
        else: log(f"capacity rule not written on {hn}: {e.strip()[:120]}")
    if new != done: cfg.jput("cap-written.json", new)

def ctr(h):
    """A podman host's container settings ([hosts.<h>.container]): image, mount (host dir, default the host's root), mount_at
    (default /f), args, usb_args, usb_lock, host_dirs, name_prefixes. Its --cpus is the job's admitted cores."""
    c = dict(h.get("container", {})); c.setdefault("mount", h.get("fleet", h.get("root", "/tmp"))); c.setdefault("mount_at", "/f")
    return c

def in_container(h, path):
    """A host path as a podman job sees it (under the mount), or the path itself."""
    if h.get("runner") != "podman": return path
    c = ctr(h); m = c["mount"].rstrip("/")
    return c["mount_at"] + path[len(m):] if path.startswith(m + "/") else path

def remote_wt(h, name):
    """Where `janus run` syncs a worktree on a remote host."""
    if h.get("runner") == "podman": return f"{ctr(h)['mount']}/worktrees/{name}"
    return f"{h.get('worktrees', h.get('root', '$HOME/janus') + '/worktrees')}/{name}"

def guarded_setup(h):
    """The host's job_setup, run only in a tree it belongs to (soak item 34): a tree without the folder the setup works in (a job in
    another repository's checkout) skips it with a note, where it used to exit 1 for every job. The folder is job_setup_in, else
    the one a leading `cd <dir> &&` of the setup names; a setup that names none runs everywhere, as before."""
    setup = h.get("job_setup", "")
    m = re.match(r"\s*cd\s+([\w./-]+)\s*&&", setup)
    need = h.get("job_setup_in") or (m.group(1) if m else "")
    if not (setup and need): return setup
    note = shlex.quote("janus: job_setup skipped: no " + need + "/ in this tree (not the project's own)")
    return f"if [ -d {shlex.quote(need)} ]; then {setup}; else echo {note}; fi"

CACHE_AT = "/janus-cache"   # where a container job sees its host's cache folder

def cache_env(cfg, hn, h):
    """(the host's cache folder as a shell word, shell that points the cache tools found where it runs at $JC), or None: the
    shared build caches of janus.toml [caches] (dir, default $HOME/.cache/janus, expanded on each host; use, default every key of
    platform.CACHE_ENV), per host [hosts.<h>] cache_dir and caches (an empty list: none there). Inert without a [caches] block."""
    c = cfg.c.get("caches")
    if c is None: return None
    use = h.get("caches", c.get("use", list(CACHE_ENV)))
    bad = [x for x in use if x not in CACHE_ENV]
    if bad: raise Err(f"[caches] use / [hosts.{hn}] caches: unknown cache {', '.join(bad)} (known: {', '.join(CACHE_ENV)})")
    return (qp(h.get("cache_dir", c.get("dir", "$HOME/.cache/janus"))), cache_env_sh(use)) if use else None

def job_script(cfg, hn, h, a, name, cmd, jid, wd=None, clsrc=None):
    """The bash script pueue runs on the host. Output is tee'd to <runs>/<jid>.log, the exit code written to <jid>.rc.
    Every lane on every host (the Mac too, register item 5) waits for admission by reservations (ADMIT, runs/cap.sh), holds
    its reservation while it runs, and records its class's peak memory in runs/history.tsv. clsrc: shell text giving the
    command whose class it is (default the command itself). wd: the tree on the host (a remote agent's copy); default the
    synced worktree of that name. Per host (janus.toml): run_env (shell run first), job_setup (shell run in the worktree before
    the command), job_log (a line per job start/end), and for runner = "podman" the [hosts.<h>.container] settings."""
    q = shlex.quote; rd = h["_rd"]; sub = a.subdir or "."; sub_ = lambda x: str(x).replace("{name}", name).replace("{jid}", jid)
    tq = int(fl(os.environ.get("JANUS_TQ")) or now())   # when the job was asked for (a placement passes the original time): its queue wait
    head = (f"#!/bin/bash\n# janus run {jid}: host {hn}, lane {a.lane}, worktree {name}\nRD={qp(rd)}; R=\"$RD\"/{q(jid)}; TQ={tq}\n"
            + ("" if clsrc else f"printf '%s\\n' {q(cmd)} > \"$R.cmd\"\n")   # item 32: what the job's shape is computed from (the probe reads it too)
            # a local job runs in a worktree outside the project root: a janus command in it finds the project by this
            + (f"export JANUS_ROOT={q(str(cfg.root))}\n" if h.get("local") else f"export PATH={qp(h.get('bin', '$HOME/.local/bin'))}:\"$PATH\"   # the janus launcher install-host puts there (row 64)\n"))
    broad = bool(getattr(a, "broad", None)); nice = 19 if broad else 10   # a broad run (--broad) runs at the lowest CPU priority
    setup = guarded_setup(h); log = h.get("job_log", "/dev/null")
    ce = cache_env(cfg, hn, h); cdir = f'JC={ce[0]}; mkdir -p "$JC"\n' if ce else ""   # [caches]: before job_setup, so it uses them too
    # --usb: one job using the host's USB devices at a time, on every runner (only a podman host locked: rigpc's Pico jobs ran together)
    ul = h.get("usb_lock") or (ctr(h).get("usb_lock") if h.get("runner") == "podman" else None)
    usb = (f"exec 8>{qp(ul)}; flock 8\n" if ul else 'exec 8>"$RD/usb.lock"; flock 8\n') if getattr(a, "usb", False) else ""
    adm = usb + ADMIT % {"lane": q(a.lane), "clsrc": clsrc or q(cmd), "jid": q(jid), "maxrss": q(MAXRSS_PY), "broad": "1" if broad else "''",
                   "waitmax": int(lane_wait(cfg, a.lane) * 60)}   # item 21: give up after the lane's wait limit
    if h.get("local"):
        body = f"{h.get('run_env', '')}\n{cdir}{ce[1] if ce else ''}cd {q(str(Path(wd or a.wt).resolve()))} && cd {q(sub)} || exit $?\n{adm}run_sampled nice -n {nice} bash -c {q(cmd)}\n"
    else:
        cap = int(h.get("job_gb", 2) * 1024)
        scope = f"systemd-run --user --scope -q {q('--unit=janus-' + jid)} -p MemoryMax={cap}M -p \"CPUQuota=$((CC * 100))%\" --"   # CC: the admitted cores
        if h.get("runner") == "podman":   # the job runs in the host's container settings, capped at job_gb
            c = ctr(h)
            if not c.get("image"): raise Err(f"host {hn}: runner podman needs [hosts.{hn}.container] image")
            inner = (f"JC={CACHE_AT}\n{ce[1]}" if ce else "") + (f"({setup}) && " if setup else "") + f"cd {q(sub)} && {cmd}"
            hw = " ".join(map(q, map(sub_, c.get("usb_args", [])))) + " " if a.usb else ""
            hw_ = wd or remote_wt(h, name); cw = in_container(h, hw_)
            args = " ".join(q(sub_(x)) for x in c.get("args", []))
            body = (ACCOUNT_HOME + cdir + f"[ -d {qp(hw_)} ] || {{ echo {q(f'janus: no worktree {hw_} on {hn}')}; exit 2; }}\n"
                    + "".join(f"mkdir -p {q(sub_(d))}\n" for d in c.get("host_dirs", []))
                    + adm +
                    f"printf '%s janus-run start [%s] %s %s\\n' \"$(date '+%F %T')\" {q(name)} {q(jid)} {q(cmd)} >> {qp(log)}\n"
                    f"run_sampled {scope} nice -n {max(nice, 15)} ionice -c 3 podman run --rm --init --name {q('janus-run-' + jid)} {hw}"
                    f"--memory={cap}m --memory-swap={cap}m --cpus=$CC -v {qp(c['mount'])}:{q(c['mount_at'])} " + (f'-v "$JC":{CACHE_AT} ' if ce else "") + f"-w {qp(cw)} {args} "
                    f"{q(c['image'])} bash -c {q(inner)}; rc=$?\n"
                    f"printf '%s janus-run end [%s] %s exit %s\\n' \"$(date '+%F %T')\" {q(name)} {q(jid)} $rc >> {qp(log)}\nexit $rc\n")
        else:
            wd = wd or remote_wt(h, name)
            body = (f"{h.get('run_env', '')}\n{cdir}{ce[1] if ce else ''}cd {qp(wd)} && " + (f"({setup}) && " if setup else "") + f"cd {q(sub)} || exit $?\n" + adm +
                    f"printf '%s janus-run [%s] %s %s\\n' \"$(date '+%F %T')\" {q(name)} {q(jid)} {q(cmd)} >> {qp(log)}\n"
                    f"run_sampled {scope} nice -n {nice} bash -c {q(cmd)}\n")
    return head + "main() {\n" + body + "}\nmain 2>&1 | tee -a \"$R.log\"\nrc=${PIPESTATUS[0]}; echo $rc > \"$R.rc\"; exit $rc\n"

# Row 232: pueue hands a task its caller's environment, and rootless podman keeps its images and containers under $HOME: a job
# queued by an agent whose HOME is not the account's found no image (exit 125). A podman job uses the account's own home.
ACCOUNT_HOME = 'H=$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6); [ -n "$H" ] && export HOME="$H"\n'

NATIVE = {"mac": (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"), "linux": (b"\x7fELF",)}   # Mach-O 64/32, universal; ELF

def host_os(cfg, hn, h):
    """'mac' or 'linux' for host hn: here from this machine, else from its discovered facts (janus hosts); None when unknown."""
    if h.get("local"): return "mac" if sys.platform == "darwin" else "linux"
    return (cfg.jget("hosts-facts.json").get(hn) or {}).get("os")

def foreign_excludes(cfg, hn, h, src, skip=(".git", "target", ".venv", "node_modules")):
    """rsync --exclude pairs for each executable file under src built for another OS than host hn's (a Mac-built
    .firmware-tools/bin/elf2uf2-rs copied into a rigpc worktree, 2026-11-20). A worktree's ignored toolchains are per host: the
    host keeps its own (an excluded file is also safe from --delete). Paths are anchored at the tree's top; unknown OS: none."""
    want = host_os(cfg, hn, h)
    if not want: return []
    bad = tuple(m for o, ms in NATIVE.items() if o != want for m in ms)
    out = []
    for dp, dn, fn in os.walk(src):
        dn[:] = [d for d in dn if d not in skip and not os.path.islink(os.path.join(dp, d))]
        for f in fn:
            q = os.path.join(dp, f)
            try:
                if os.path.islink(q) or not os.access(q, os.X_OK): continue
                with open(q, "rb") as fh: head = fh.read(4)
            except OSError: continue
            if head.startswith(bad): out += ["--exclude", "/" + os.path.relpath(q, src)]
    return out

def sync_wt(cfg, hn, h, src, name):
    """Sync a worktree to the host: --checksum and no -t (a changed file gets the transfer time as its mtime, so cargo never
    reuses an artifact built from older content), without the host's sync_exclude list (default .git, target, .venv,
    node_modules; anchor an entry with a leading / so nested folders of that name are still synced). A podman host first clones
    its container.clone_base (cp --reflink) when the worktree is new. Every path in paths.sync_require that exists here must
    arrive (a missing one has broken gates before)."""
    ex = [y for x in h.get("sync_exclude", [".git", "target", ".venv", "node_modules"]) for y in ("--exclude", x)]
    dst = remote_wt(h, name)
    if h.get("runner") == "podman" and ctr(h).get("clone_base"):
        rc, o, e = hrun(h, f"[ -d {qp(dst)} ] || cp -a --reflink=always {qp(ctr(h)['clone_base'])} {qp(dst)}", timeout=300)
        if rc: raise Err(f"reflink clone on {hn} failed: {(e or o).strip()[-120:]}")
    rdst = dst.replace("$HOME/", "")   # rsync resolves a relative path under the remote home
    cmd = ["rsync", "-rlpgoD", "--checksum", "--delete", "-e", " ".join(SSH), *ex, *foreign_excludes(cfg, hn, h, src), f"{src}/", f"{h['ssh']}:{rdst}/"]
    # Row 233: one sync of a worktree to a host at a time (a gate's steps placed on one host each sync the same tree; parallel
    # rsync --delete runs removed each other's temp files, exit 23). A later one waits, then finds the tree there and sends little.
    import fcntl
    lk = cfg.state / "runs" / f"sync-{hn}-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}.lock"; lk.parent.mkdir(parents=True, exist_ok=True)
    with open(lk, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX); r = subprocess.run(cmd, stderr=subprocess.PIPE, text=True, errors="replace")
    if r.returncode: raise Err(f"rsync to {hn} failed (exit {r.returncode}): {(r.stderr or '').strip()[-160:]}")
    for x in cfg.paths.get("sync_require", []):
        if (Path(src) / x).exists() and hrun(h, f"test -e {qp(dst + '/' + x)}")[0]: raise Err(f"{x} did not arrive on {hn}")

def task_status(h, tid):
    """The task, {} for confirmed absence, or None when the queue could not be read."""
    rc, o, e = hrun(h, f"{pueue(h)} status --json", timeout=30)
    if rc: return None
    listing = queue_snapshot(o)
    return listing["tasks"].get(str(tid), {}) if listing is not None else None

def task_rc(t):
    s = (t or {}).get("status"); k = s if isinstance(s, str) else next(iter(s or {}), "")
    if k != "Done": return None
    r = s["Done"].get("result") if isinstance(s, dict) else None
    if r == "Success": return 0
    if isinstance(r, dict) and "Failed" in r: return int(r["Failed"])
    return 137 if r == "Killed" else 1

def admission_wait(cfg, h, jid):
    """True while this job is waiting in janus's admission on its host: its own runs/<jid>.wait (jobs/land) or <jid>.gwait
    (gates) file exists (templates.ADMIT writes it before the loop and removes it once admitted). Finding 2 (fix-install6): the
    caller reports only a task admission really holds -- a task that started and runs normally has no wait file and is neither
    probed nor reported."""
    rd = runs_dir(cfg, h)
    rc, o, e = hrun(h, f"ls {qp(f'{rd}/{jid}.wait')} {qp(f'{rd}/{jid}.gwait')} 2>/dev/null", timeout=30)
    return bool(o.strip())

def finish_job(cfg, hn, h, tid, jid, quiet=False):
    """Wait for the task, print its log, return its exit code. Each wait is bounded (WAIT_STEP s), so a task held by the host's
    admission is reported with the host's admission reason instead of waiting in silence (item 21). Finding 9: report only a task
    the host's admission is really holding (the same rule as the check, hosts.py). Finding 2 (fix-install6): the answer is this
    job's OWN admission-wait file, not the host's `cap_admit` (the answer for ONE MORE job): a task that started and runs normally
    is never probed or reported (the old condition reported it whenever a heavy job made admission say no)."""
    miss = 0; last = 0; unavailable = False
    while True:
        try:
            # Bounded where the wait runs: `exec` makes the local pueue the process subprocess kills on timeout (a plain sh -c left
            # pueue behind), and the remote pueue runs under the host's `timeout`, since killing the local ssh left the remote wait
            # running (26 orphans per task on a flapping link). The local limit is only a backstop for a hung ssh.
            if h.get("local"): rc = subprocess.run(["sh", "-c", f"exec {pueue(h)} wait -q {int(tid)}"], timeout=WAIT_STEP).returncode
            else: rc = subprocess.run([*LSSH, h["ssh"], f"{pueue(h, f'timeout {WAIT_STEP} ')} wait -q {int(tid)}"], stdin=subprocess.DEVNULL, timeout=WAIT_STEP + 30).returncode
        except subprocess.TimeoutExpired: rc = 124
        t = task_status(h, tid)
        if t is None:
            if not unavailable: print(f"janus: {hn} queue unavailable; still waiting for task {tid}", file=sys.stderr)
            unavailable = True; miss = 0
            time.sleep(30); continue
        if unavailable:
            print(f"janus: {hn} queue readable again; checking task {tid}", file=sys.stderr)
            unavailable = False
        if task_rc(t) is not None: break
        miss = 0 if t else miss + 1
        if rc == 124 and t:
            if now() - last >= WAIT_STEP:
                last = now()
                if admission_wait(cfg, h, jid):   # only a task this job's own admission is holding, never one merely queued/running
                    p = probe(hn, h, cfg=cfg)
                    adm = (p.get("cap_admit") or "").strip(); paused = (p.get("cap_pause") or "").strip()
                    # finding C: `cap_admit` is the answer for ONE MORE job; when it is "yes" (a yield to older jobs, or a
                    # class heavier than job) the notice read "held by admission (yes)". Say what it means instead.
                    why = paused or (adm if adm and adm != "yes" else "admission says room for one more, so it may start soon")
                    print(f"janus: {hn} task {tid} is held by admission after {WAIT_STEP}s ({why}): see janus queue {hn}", file=sys.stderr)
            continue
        if miss >= 5:   # the task is gone (removed or cleaned): its rc file, else give up (M16)
            r2, o2, _ = hrun(h, f"cat {qp(f'{runs_dir(cfg, h)}/{jid}.rc')} 2>/dev/null")
            if o2.strip().lstrip("-").isdigit(): return int(o2.strip())
            print(f"janus: {hn} task {tid} is gone and left no exit code", file=sys.stderr); return 255
        print(f"janus: {hn} task {tid} not done yet (wait exit {rc}); retrying", file=sys.stderr); time.sleep(30 if rc == 255 or not t else 5)
    rd = runs_dir(cfg, h)
    if not quiet:
        if h.get("local"): subprocess.run(["cat", f"{rd}/{jid}.log"])
        else: subprocess.run([*LSSH, h["ssh"], f"cat {qp(f'{rd}/{jid}.log')}"], stdin=subprocess.DEVNULL)
    rc, o, e = hrun(h, f"cat {qp(f'{rd}/{jid}.rc')} 2>/dev/null")
    try: return int(o.strip())
    except ValueError: return task_rc(t)

# Late-binding placement (imp-sched item 2): a job that declares --needs (os, arch, features, devices, memory) instead of --host is
# placed when it can start: on whichever host meets them and has room by its admission (the coordinator is a full worker). When none
# has room now, a placement task waits in the coordinator's own pueue ("place" group) and dispatches the job to the first host that
# has. A named host is preferred when it can run the job.

NEED_KEYS = {"os": "os", "arch": "arch", "feature": "features", "features": "features", "device": "devices", "devices": "devices", "mem": "mem_mb"}

def parse_needs(items):
    """--needs values ("linux,x86_64", "device=usb", "mem=4G", "feature=podman+cargo") as {os, arch, features, devices, mem_mb}.
    A bare word must be one of the host's features or devices (its os and arch are features too)."""
    if ",".join(items or []).strip().lower() == "none": return {}
    n = {"features": set(), "devices": set()}
    for it in ",".join(items or []).replace(" ", ",").split(","):
        if not it: continue
        k, eq, v = it.partition("=")
        if not eq: n["features"].add(ARCH.get(k, k)); continue
        if k not in NEED_KEYS: raise Err(f"--needs {it}: unknown key {k} (os, arch, feature, device, mem)")
        if k == "mem":
            m = re.fullmatch(r"(\d+(?:\.\d+)?)([GgMm]?)[Bb]?", v)
            if not m: raise Err(f"--needs {it}: memory as 4G or 512M")
            n["mem_mb"] = int(float(m.group(1)) * (1 if m.group(2) in "Mm" and m.group(2) else 1024))
        elif k in ("os", "arch"): n[k] = ARCH.get(v, v)
        else: n[NEED_KEYS[k]] |= set(v.split("+"))
    return n if any(n.values()) else {}

def host_meets(cfg, n, f, needs):
    """(ok, why not) of host n's discovered facts f against parsed needs."""
    if not needs: return True, ""
    if not isinstance(f, dict) or not f: return False, "never discovered (unreachable)"
    features = f.get("features"); devices = f.get("devices")
    have_devices = set(devices) if isinstance(devices, (list, set, tuple)) else set()
    have = (set(features) if isinstance(features, (list, set, tuple)) else set()) | have_devices
    miss = []
    for k in ("os", "arch"):
        if needs.get(k) and f.get(k) != needs[k]: miss.append(f"{k} {f.get(k)}, not {needs[k]}")
    miss += [f"no {x}" for x in sorted(needs["features"] - have)] + [f"no device {x}" for x in sorted(needs["devices"] - have_devices)]
    if needs.get("mem_mb") and cap_nums(cfg, cfg.hosts[n])["memcap"] < needs["mem_mb"]:
        miss.append(f"{cap_nums(cfg, cfg.hosts[n])['memcap']} MB for jobs, needs {needs['mem_mb']}")
    return not miss, ", ".join(miss)

def job_needs(items, usb):
    needs = parse_needs(items)
    if usb:
        needs.setdefault("features", set())
        needs.setdefault("devices", set()).add("usb")
    return needs

def placement_states(cfg):
    marks = cfg.jget(MARKS)
    return {n: mark_of(marks, n) or state for n, (state, _) in host_liveness(cfg, mk=marks).items()}

def fallback_reason(cfg, n, p, assigned):
    """Whether a substitute build lane is allowed to take this work now."""
    permitted = cfg.c.get("project", {}).get("fallback_hosts", [])
    if assigned and (not isinstance(permitted, list) or n not in permitted):
        return "not in project.fallback_hosts"
    if not cfg.hosts[n].get("defer_fallback_during_usb"): return None
    for tid, task in ((p.get("pueue") or {}).get("tasks") or {}).items():
        state = task.get("status")
        if isinstance(state, dict): state = next(iter(state), None)
        if task.get("group") != "jobs" or state not in ("Running", "Queued"): continue
        jid = job_of(task)
        if not jid or Path(jid).name != jid: continue
        if jid.endswith("-usb"): return f"USB job {n}:{tid} is unfinished"
        # Existing coordinator job records predate the USB marker in the pueue command.
        record = cfg.jget(f"runs/jobs/{jid}.json")
        if record.get("usb") and record.get("host") == n and str(record.get("task")) == str(tid):
            return f"USB job {n}:{tid} is unfinished"
    return None

def place_job(cfg, lane, needs, preferred=None, host_only=False, failed=None, assigned=False, substitute_for=None):
    """Prefer the requested host when it has room, then the capable, reachable host with most spare room."""
    fs = host_facts(cfg, refresh="stale") if needs else {}
    states = placement_states(cfg)
    lines, cands = [], []
    incompatible = None
    if preferred and preferred not in cfg.hosts: lines.append(f"{preferred}: not configured")
    for n in cfg.hosts:
        if host_only and n != preferred: continue
        if n in (failed or {}):
            lines.append(f"{n}: {failed[n]}"); continue
        ok, why = host_meets(cfg, n, fs.get(n), needs)
        if ok: cands.append(n)
        elif assigned and n == preferred:
            cands.append(n); incompatible = f"assigned host {n} does not meet --needs ({why})"
        else: lines.append(f"{n}: does not meet the needs ({why})")
    if not cands: raise Err("no host meets --needs: " + "; ".join(lines))
    available = []
    for n in cands:
        if states[n] not in MARK_KINDS: available.append(n)
        else: lines.append(f"{n}: {states[n]}")
    with cf.ThreadPoolExecutor(8) as ex:
        hs = dict(zip(available, ex.map(lambda n: probe(n, cfg.hosts[n], ro=True, cfg=cfg), available)))
    best, score = None, None
    for n, p in hs.items():
        if not p["ok"]: lines.append(f"{n}: unreachable"); continue
        if (p.get("pueue") or {}).get("tasks") is None: lines.append(f"{n}: queue unavailable"); continue
        if n == preferred and incompatible: raise Err(incompatible)
        if n != (substitute_for or preferred):
            reason = fallback_reason(cfg, n, p, assigned)
            if reason: lines.append(f"{n}: {reason}"); continue
        hc = host_cap(cfg, n, p, []); adm = p.get("cap_admit", "yes").strip()
        room = adm == "yes" and not hc["pause"] and hc["free"] > hc["queued"]
        lines.append(f"{n}: meets the needs; " + (f"room now ({hc['free']} free, {hc['queued']} waiting)" if room else
                     f"full (admission: {adm}; {hc['free']} free, {hc['queued']} waiting)"))
        rank = (n == preferred, hc["free"] - hc["queued"])
        if room and (score is None or rank > score): best, score = n, rank
        # A host-only worktree can safely wait in this host's normal admission.
        if host_only or (assigned and n == preferred): return n, lines
    return best, lines

def job_class(cfg, hn, h, cmd):
    """The job class runs/cap.sh will give cmd on host hn (cap_class, run here on the host's library)."""
    rc, o, e = sh(["sh", "-c", cap_lib(cfg, hn, h) + '\ncap_class "$1"', "sh", cmd])
    return o.strip() or "job"

def broad_why(cfg, hn, h, cmd):
    """Why cmd is a whole-suite run on host hn (lane.broad_why: [capacity] broad_patterns, or its class's median run time on that
    host from the host's own cap.sh), or None. `lane --broad` on a remote unit's host runs the very same check."""
    cls = job_class(cfg, hn, h, cmd); lim = capv(cfg, h, "broad_min")
    return lane.broad_why(cmd, cfg.capc.get("broad_patterns", lane.BROAD_PATTERNS), lim, cls, int(cap_call(h, f"cap_secs {shlex.quote(cls)}", cap_lib(cfg, hn, h)) or 0))

def record_job(cfg, ref, jid, src, spec):
    """The active tree record and the job history used for collection and re-queue."""
    if cfg.run.dry: return
    host, task = ref.split(":")
    runs = cfg.f("runs")
    atomic_write(runs / "busy" / jid, f"{ref}\t{src}\n")
    atomic_write(runs / "jobs" / f"{jid}.json", json.dumps({**spec, "host": host, "task": task, "at": now()}))

def retire_job(cfg, jid, spec=None):
    """Tidy still needs the busy pointer to find the history after pueue removes a terminal task."""
    if cfg.run.dry or cfg.run.ro: return
    path = f"runs/jobs/{jid}.json"
    spec = spec or cfg.jget(path)
    if spec and not spec.get("terminal"):
        cfg.jput(path, {**spec, "terminal": True})

def pending_path(cfg, jid):
    return cfg.f("runs") / "jobs" / f"{jid}.pending"

def pending_request(cfg, jid, host, reason, phase, spec):
    """A placement that still needs an owner decision or confirmation from pueue."""
    if phase == "refused":
        jid = "refused-" + spec["intent"]
        msg = f"{reason}. Retry after fixing placement or withdraw with janus cancel request-{jid}"
    else:
        msg = (f"{reason}. Inspect the queue on {host} for {jid} before retrying. "
               f"After verifying its outcome, clear the local request with janus cancel request-{jid} --force")
    if cfg.run.dry: return reason
    with cfg.writer():
        if phase == "submission": guard_resubmission(cfg, spec)
        atomic_write(pending_path(cfg, jid), json.dumps({"host": host, "reason": msg, "phase": phase, "spec": spec}))
    return msg

def dispatched(cfg, spec):
    """A wrapper can dispatch before the original caller receives its queue ID."""
    pending_path(cfg, "refused-" + spec["intent"]).unlink(missing_ok=True)
    if spec.get("wrapper"): pending_path(cfg, spec["wrapper"]).unlink(missing_ok=True)

def guard_resubmission(cfg, spec):
    """A retry after lost acknowledgement must reconcile the first submission before adding another."""
    wrapper = spec.get("wrapper")
    for f in (cfg.f("runs") / "jobs").glob("*.pending"):
        if f.stem == wrapper: continue
        try: request = json.loads(f.read_text())
        except (OSError, ValueError): continue
        if request["phase"] != "submission" or request["spec"].get("intent") != spec["intent"]: continue
        record = cfg.jget(f"runs/jobs/{f.stem}.json")
        if record: raise Err(f"Placement already queued as {record['host']}:{record['task']}")
        raise Err(request["reason"])

def job_placement_findings(cfg, hs):
    """Unplaced requests and active jobs with no usable host, using the check's existing queue snapshots."""
    runs = cfg.f("runs"); states = placement_states(cfg); out = []
    write = not cfg.run.dry and not cfg.run.ro
    for f in sorted((runs / "jobs").glob("*.pending")):
        try: request = json.loads(f.read_text())
        except (OSError, ValueError): continue
        jid = f.stem; hn = request["host"]; phase = request["phase"]; reason = request["reason"]
        if phase != "refused":
            wrapper = request["spec"]["lane"] == "place"
            record = cfg.jget(f"runs/jobs/{jid}.json")
            if record and not wrapper:
                if write: f.unlink(missing_ok=True)
                continue
            if record: phase = "waiting"
            p = hs.get(hn) or {}; tasks = (p.get("pueue") or {}).get("tasks") if p.get("ok") else None
            match = next(((tid, t) for tid, t in (tasks or {}).items() if own_label(cfg, t) is not None and
                          (job_of(t) == jid or (wrapper and f"JANUS_WRAP={jid} " in t.get("command", "")))), None)
            if match:
                tid, task = match
                if task_rc(task) is not None or not wrapper:
                    if write:
                        record_job(cfg, f"{hn}:{tid}", jid, request["spec"]["wt"], request["spec"])
                        f.unlink(missing_ok=True)
                        dispatched(cfg, request["spec"])
                    continue
                if write and not record: record_job(cfg, f"{hn}:{tid}", jid, request["spec"]["wt"], request["spec"])
                reason = f"{hn}:{tid} waits for a capable host with room; janus cancel {hn}:{tid} withdraws it"
            elif phase == "waiting":
                ref = f"{hn}:{record['task']}"
                if tasks is not None and record["at"] < p.get("observed_at", 0):
                    if write: f.unlink(missing_ok=True)
                    continue
                reason = f"{ref} waits for a capable host with room; janus cancel {ref} withdraws it"
        if phase == "waiting" and request["spec"].get("placement_reason"):
            reason += f" (at submission: {request['spec']['placement_reason']})"
        out.append((f"placement:job:request-{jid}", reason))
    for busy in sorted((runs / "busy").glob("*")):
        if busy.name.startswith("."): continue
        try: ref, src = busy.read_text().strip().split("\t", 1)
        except (OSError, ValueError): continue
        spec = cfg.jget(f"runs/jobs/{busy.name}.json")
        if spec.get("terminal"): continue
        hn, _, tid = ref.partition(":"); p = hs.get(hn) or {}
        tasks = (p.get("pueue") or {}).get("tasks") if p.get("ok") else None
        t = (tasks or {}).get(tid)
        finished_file = (runs / f"{busy.name}.rc").is_file()
        try: mtime = busy.stat().st_mtime
        except FileNotFoundError: continue
        snapshot_is_newer = mtime <= p.get("observed_at", 0)
        same_job = t and (job_of(t) == busy.name or f"JANUS_WRAP={busy.name} " in t.get("command", ""))
        ended = same_job and task_rc(t) is not None
        removed = tasks is not None and not same_job and snapshot_is_newer
        if ended or finished_file or removed:
            if write: retire_job(cfg, busy.name, spec or {"host": hn, "task": tid, "wt": src, "at": mtime})
            continue
        if hn in states and states[hn] not in MARK_KINDS and tasks is not None: continue
        reason = states.get(hn, "removed from configuration")
        if reason == "up": reason = "queue unavailable" if p.get("ok") else "unreachable"
        out.append((f"placement:job:{busy.name}", f"Job {ref} ({busy.name}) is on {hn} ({reason}); verify its outcome before retrying"))
    return out

def queue_placement(cfg, a, src, cmd, jid, label, spec):
    """No host meeting the needs has room now: a placement task in the coordinator's "place" group runs janus run --place-wait,
    which dispatches the job to the first host with room and waits for it (its exit code is the job's). JANUS_WRAP: janus cancel
    identifies the wrapper until the child dispatches."""
    ln = next((n for n, h in cfg.hosts.items() if h.get("local")), None)
    if not ln or placement_states(cfg)[ln] in MARK_KINDS:
        raise Err(pending_request(cfg, jid, a.host, "No capable host with room and no available coordinator for placement", "refused", spec))
    h = cfg.hosts[ln]; tok = f"place-{jid}"
    argv = [sys.executable, str(JANUS_SELF), "run", "--needs", ",".join(a.needs or ["none"]), "--lane", a.lane, "--wt", src, "--place-wait"]
    if a.host and not spec.get("use_assignment"): argv += ["--host", spec.get("substitute_for") or a.host]
    argv += [x for k, v in (("--unit", spec["unit"]), ("--subdir", a.subdir), ("--priority", a.priority or None), ("--broad", getattr(a, "broad", None))) if v for x in (k, str(v))]
    argv = ["env", f"JANUS_TQ={int(now())}", *(["JANUS_LOCAL_TREE_ONLY=1"] if spec.get("local_tree_only") else []), *argv]   # the job's queue wait counts from now
    argv += ["--usb"] * bool(a.usb) + ["--allow-unmerged"] * bool(a.allow_unmerged) + ["--no-cache"] * bool(getattr(a, "no_cache", False))
    argv += (["--inputs", *a.inputs] if getattr(a, "inputs", None) else []) + ["--", cmd]
    if cfg.run.dry: say(f"+ [{ln}] pueue add -g place -l {label} -- env JANUS_WRAP={tok} {shlex.join(argv[2:])}"); return
    spec = {**spec, "lane": "place"}
    uncertain = pending_request(cfg, tok, ln, f"Placement submission on {ln} has no confirmed task ID", "submission", spec)
    rc, o, e = hrun(h, f"{ensure_lanes(h, cfg)}; {pueue(h)} add -g place -l {shlex.quote(label)} -w {qp(str(cfg.root))} --print-task-id -- "
                       + pq(f"env JANUS_WRAP={tok} {shlex.join(argv)}"))
    tid = (o.strip().splitlines() or [""])[-1]
    if rc or not tid.isdigit(): raise Err(uncertain)
    record_job(cfg, f"{ln}:{tid}", tok, src, spec)
    dispatched(cfg, spec)
    print(f"janus: no host meeting the needs has room now: placement queued as {ln}:{tid}; it dispatches the job to the first host with room", file=sys.stderr)
    if a.no_wait: say(f"{ln}:{tid}"); return
    subprocess.run(["sh", "-c", f"{pueue(h)} wait -q {int(tid)}; {pueue(h)} log {int(tid)} --full"])
    rc = task_rc(task_status(h, tid))
    if rc is not None:
        retire_job(cfg, tok)
        pending_path(cfg, tok).unlink(missing_ok=True)
    return rc

def remote_tree(cfg, a, needs, unit):
    """--wt HOST:PATH (a path on that host, not here): the path, with a.host set to it; None for a local --wt. From the Mac a
    rigpc unit's copy could not be named (the path had to exist here, and was then synced over the host's own tree). Refused: a
    local host, a different --host, and another open unit's copy (its agent works there)."""
    m = re.fullmatch(r"([A-Za-z0-9][\w.-]*):((?:/|\$HOME/|~/).+)", a.wt or "")
    if not m: return None
    hn, p = m.groups(); h = cfg.hosts.get(hn, {})
    if h.get("local"): raise Err(f"--wt {a.wt}: {hn} is this machine: give the path alone")
    if a.host and a.host != hn: raise Err(f"--wt {a.wt} is on {hn}, not --host {a.host}")
    a.host = hn
    if hn not in cfg.hosts: return p
    try: units = Beads(cfg).units()
    except Err as e: raise Err(f"refused: beads cannot be read to check whose tree {a.wt} is ({e})")
    other = [u["name"] for u in units if u.get("host") == hn and u.get("rcwd") == p and u["name"] != unit]
    if other: raise Err(f"refused: {a.wt} is the copy open unit {other[0]} works in (run as that unit: --unit {other[0]})")
    return p

def assigned_job(cfg, unit, requested):
    """The open unit's build lane and the conjunction of its requirements and this job's."""
    owner = next((u for u in Beads(cfg).units() if u["name"] == unit), None)
    if not owner: raise Err(f"cannot find build assignment for unit {unit}")
    host = owner.get("preferred_build") or owner.get("build") or owner.get("host")
    if not host: raise Err(f"unit {unit} has no recorded build host")
    words = owner.get("build_needs")
    if not words and owner.get("brief") and Path(owner["brief"]).is_file():
        from janus.actions.launch import placement_inputs
        _, _, words = placement_inputs(cfg, unit, Path(owner["brief"]).read_text())
    base = parse_needs([words]) if words else {}
    if not base: return host, requested, owner.get("implicit_project_root")
    extra = parse_needs(requested)
    merged = sorted(base["features"] | extra.get("features", set()))
    merged += ["device=" + d for d in sorted(base["devices"] | extra.get("devices", set()))]
    for k in ("os", "arch"):
        if base.get(k) and extra.get(k) and base[k] != extra[k]:
            raise Err(f"--needs {k}={extra[k]} conflicts with unit {unit}'s {k}={base[k]}")
        value = base.get(k) or extra.get(k)
        if value: merged.append(f"{k}={value}")
    mb = max(base.get("mem_mb", 0), extra.get("mem_mb", 0))
    if mb: merged.append(f"mem={mb}M")
    return host, merged, owner.get("implicit_project_root")

def cmd_run(cfg, a):
    if cfg.run.dry: cfg.run.ro = True
    requested = getattr(a, "needs", None)
    actor = os.environ.get("JANUS_UNIT") if os.environ.get("JANUS_ROLE") == "agent" else None
    if actor and a.unit and a.unit != actor: raise Err(f"agent {actor} cannot submit a job for unit {a.unit}")
    unit = a.unit or os.environ.get("JANUS_UNIT")
    if actor: a.host = None   # the live assignment supersedes an agent's cached --host
    rwt = remote_tree(cfg, a, None, unit)
    inherit = bool(unit and (actor or not a.host))
    original_needs = requested
    if inherit:
        assigned, requested, scoped = assigned_job(cfg, unit, requested)
        if rwt and a.host != assigned: raise Err(f"worktree {a.wt} is on {a.host}; unit {unit} builds on {assigned}")
        a.host = assigned
        a.needs = requested
        if scoped and Path(a.wt).resolve() == cfg.root.resolve(): a.local_tree_only = True
    needs = job_needs(requested, a.usb)
    if not a.host and not requested: raise Err("give --host <preferred host> or --needs <requirements> (none for any host)")
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not cmd: raise Err("no command")
    cmd = cmd[0] if len(cmd) == 1 else shlex.join(cmd)   # one argument is shell text; several are quoted words
    src = rwt or str(Path(a.wt).resolve()); name = Path(src).name
    if not rwt and not Path(src).is_dir(): raise Err(f"worktree {src} not found")
    why = None if rwt else tree_guard(src)
    if why and not a.allow_unmerged: raise Err(f"refused: {src} {why} (--allow-unmerged to run anyway)")
    jid = f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)[:40]}-{time.strftime('%m%d-%H%M%S')}-{os.getpid()}-{time.time_ns() % 1000000000}"
    if a.usb: jid += "-usb"
    label = tag(cfg, f"unit:{unit}" if unit else f"run:{name}")
    spec = {"lane": a.lane, "unit": unit, "wt": a.wt if rwt else src, "cmd": cmd, "subdir": a.subdir,
            "usb": bool(a.usb), "priority": a.priority, "needs": requested, "pinned": bool(rwt),
            "broad": getattr(a, "broad", None), "inputs": getattr(a, "inputs", None), "no_cache": getattr(a, "no_cache", False),
            "requeued": getattr(a, "requeued", None)}
    if getattr(a, "substitute_for", None): spec["substitute_for"] = a.substitute_for
    if unit:
        spec["assigned_host"] = a.host
        spec["use_assignment"] = inherit
    if not rwt and (getattr(a, "local_tree_only", False) or os.environ.get("JANUS_LOCAL_TREE_ONLY") == "1"):
        spec["local_tree_only"] = True
    if not rwt and Path(src) == cfg.root.resolve():
        spec["root_destination"] = getattr(a, "root_destination", a.host)
    identity = {**spec, "needs": {k: sorted(v) if isinstance(v, set) else v for k, v in needs.items()}}
    identity.pop("assigned_host", None)
    identity.pop("use_assignment", None)
    identity.pop("substitute_for", None)
    spec["intent"] = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]
    placement = bool(getattr(a, "place_wait", False))
    token = os.environ.get("JANUS_WRAP", "")
    if placement and re.fullmatch(r"place-[\w-]+", token): spec["wrapper"] = token
    guard_resubmission(cfg, spec)
    # A new destination may receive a portable worktree. Transferring the entire project needs a named destination.
    excluded = {n: "whole-project copy requires an explicit, scoped worktree" for n, h in cfg.hosts.items()
                if not h.get("local") and (spec.get("local_tree_only") or
                   ("root_destination" in spec and spec["root_destination"] != n))}
    failed = {}
    while True:
        try: hn, lines = place_job(cfg, a.lane, needs, a.host, bool(rwt), excluded | failed, assigned=bool(unit), substitute_for=spec.get("substitute_for"))
        except Err as e:
            raise Err(pending_request(cfg, jid, a.host, f"Cannot place job for {spec['wt']}: {e}", "refused", spec))
        why = "; ".join(lines)
        if cfg.run.dry: say(f"placement: {why} -> {hn or 'waiting for a capable host'}")
        if hn is None:
            if rwt: raise Err(pending_request(cfg, jid, a.host, f"Worktree {a.wt} is available only on {a.host} ({why})", "refused", spec))
            if placement and not cfg.run.dry:
                time.sleep(int(os.environ.get("JANUS_PLACE_POLL_S", "30")))
                failed.clear()
                if inherit:
                    a.host, a.needs, scoped = assigned_job(cfg, unit, original_needs)
                    needs = job_needs(a.needs, a.usb)
                    spec.update(assigned_host=a.host, needs=a.needs)
                    if scoped and Path(src) == cfg.root.resolve():
                        for n, h in cfg.hosts.items():
                            if not h.get("local"): excluded[n] = "unit's implicit project root stays local"
                continue
            spec["placement_reason"] = why
            if not cfg.run.dry: print(f"janus: waiting for placement ({why})", file=sys.stderr)
            return queue_placement(cfg, a, src, cmd, jid, label, spec)
        if hn != a.host: print(f"janus: placed on {hn} ({why})", file=sys.stderr)
        try: return submit_job(cfg, a, hn, jid, label, src, rwt, spec)
        except JobPreparationError as e:
            if unit and hn == a.host:
                current = probe(hn, cfg.hosts[hn], ro=True, cfg=cfg)
                if current.get("ok") and (current.get("pueue") or {}).get("tasks") is not None:
                    raise Err(pending_request(cfg, jid, hn, str(e), "refused", spec))
            failed[hn] = str(e)

class JobPreparationError(Err):
    """The host failed before pueue add, so a portable job may try another host."""

def submit_job(cfg, a, hn, jid, label, src, rwt, spec):
    name = Path(src).name; cmd = spec["cmd"]
    h = cfg.hosts[hn]
    key = None
    if spec["inputs"] and not cfg.run.dry and not rwt:
        hh = input_hashes(Path(src), a.inputs)
        if hh is None: print(f"janus: --inputs ignored: {src} is not a git checkout (nothing is cached)", file=sys.stderr)
        else: key = cache_key(cfg, hn, host_facts(cfg, refresh="stale").get(hn), cmd, a.subdir, hh)
        if key and not spec["no_cache"]:
            r = cache_lookup(cfg, key)
            if r:
                dispatched(cfg, spec)
                say(f"CACHED PASS {key} from {r['host']}:{r['task']} {ts(r['t'])}")
                return 0
    broad = getattr(a, "broad", None)
    if a.lane == "jobs":   # the whole-suite guard, by the rigor level (rigor.R broad): an agent's own level, else the project's
        agent = os.environ.get("JANUS_ROLE") == "agent"; lv = os.environ.get("JANUS_RIGOR", "")
        lv = lv if agent and lv in LEVELS else project_level(cfg); pol = R[lv]["broad"]
        if pol == "refuse" and not agent: pol = "reason"   # below careful an agent never runs a whole suite; the orchestrator keeps --broad <reason>
        why = broad_why(cfg, hn, h, cmd) if pol == "refuse" or not broad else None
        broad, no = lane.broad_decision(why, pol, lv, broad); a.broad = broad
        if no: raise Err(f"refused: {no}")
    if broad: print(f"janus: broad run ({broad}): low priority", file=sys.stderr)
    if cfg.run.dry: say(job_script(cfg, hn, h, a, name, cmd, jid, wd=rwt)); return
    spec["broad"] = broad
    try:
        if rwt:
            if hrun(h, f"test -d {qp(rwt)}")[0]: raise Err(f"cannot access worktree {a.wt}")
        elif not h.get("local"): sync_wt(cfg, hn, h, src, name)
        rd = runs_dir(cfg, h)
        if h.get("local"): Path(rd).mkdir(parents=True, exist_ok=True)
        rc, o, e = write_cap(cfg, hn, h)
        if rc: raise Err(f"writing the job to {hn} failed")
    except (Err, OSError) as e:
        raise JobPreparationError(f"preparing the worktree or job files on {hn} failed") from e
    script = job_script(cfg, hn, h, a, name, cmd, jid, wd=rwt)
    run = lambda c, inp=None: hrun(h, c, inp=inp)
    uncertain = pending_request(cfg, jid, hn, f"Job submission on {hn} has no confirmed task ID", "submission", spec)
    rc, tid = lane.queue_job(run, pueue(h), ensure_lanes(h, cfg), rd, jid, script, a.lane, label, a.priority, bool(broad))
    if rc and tid.startswith("writing the job failed"):
        pending_path(cfg, jid).unlink(missing_ok=True)
        raise JobPreparationError(f"writing the job script on {hn} failed")
    if rc or not str(tid).isdigit(): raise Err(uncertain)
    record_job(cfg, f"{hn}:{tid}", jid, src, spec)
    pending_path(cfg, jid).unlink(missing_ok=True)
    dispatched(cfg, spec)
    print(f"janus: queued {hn}:{tid} ({a.lane}, {label}) job {jid}; collect with: janus collect {hn}:{tid}", file=sys.stderr)
    if key: cache_record(cfg, key, hn, tid, jid, cmd)
    if a.no_wait: say(f"{hn}:{tid}"); return
    rc = finish_job(cfg, hn, h, tid, jid)
    if key: cache_settle(cfg, key, rc)
    retire_job(cfg, jid)
    return rc

def tree_guard(wt):
    """Why a tree must not be built (a merge in progress, unmerged files, conflict markers), or None when fine or not a git tree.
    How far behind the landing branch it is is not judged here: that is the merge's business, at land."""
    g = lambda *x: sh(["git", "-C", str(wt), *x])
    if g("rev-parse", "--git-dir")[0]: return None
    if g("rev-parse", "-q", "--verify", "MERGE_HEAD")[0] == 0: return "has a merge in progress (MERGE_HEAD)"
    rc, o, e = g("diff", "--name-only", "--diff-filter=U")
    if o.strip(): return f"has unmerged files: {' '.join(o.split()[:3])}"
    rc, o, e = g("grep", "-n", "-I", "-E", "^(<<<<<<<|>>>>>>>) ", "--", ".")
    if rc == 0 and o.strip(): return f"has conflict markers ({o.splitlines()[0][:80]})"
    return None

BUSY_PATTERNS = ["mutants"]   # [busy] patterns default: tools that edit the tree in place while they run (mutation testing)

def busy_reasons(cfg, wt, hs=None, ps=None):
    """Why the tree wt is in use (row 53): a janus job queued or running on it (any host and lane; a job whose host does not
    answer counts as busy), an open unit's own jobs when the unit's cwd is wt (a remote agent's lane jobs on its copy), or a
    local process matching [busy] patterns (default: mutation testing, which edits sources in place) that runs in or names
    the tree. A periodic WIP snapshot must not commit while any holds."""
    names = {str(Path(wt).absolute()), str(Path(wt).resolve())}; wt = Path(wt).resolve(); why = []
    bdir = cfg.f("runs") / "busy"; recs = []
    for f in sorted(bdir.glob("*")) if bdir.is_dir() else []:
        try: ref, src = f.read_text().strip().split("\t", 1)
        except ValueError: continue
        spec = cfg.jget(f"runs/jobs/{f.name}.json")
        if not spec.get("terminal"): recs.append((f, ref, Path(src), spec))
    hosts = {r.split(":")[0] for _, r, _, _ in recs}
    units = []
    try: units = Beads(cfg).units()
    except Err: pass
    mine = [u for u in units if u.get("cwd") and Path(u["cwd"]).resolve() == wt]
    if hs is None:   # a unit's jobs may run on any host; job records name theirs
        hs = probe_all(cfg) if mine else {n: probe(n, cfg.hosts[n], cfg=cfg) for n in hosts if n in cfg.hosts}
    for f, ref, src, spec in recs:
        hn, _, tid = ref.partition(":"); p = hs.get(hn) or {}
        t = ((p.get("pueue") or {}).get("tasks") or {}).get(tid)
        observed = p.get("ok") and (p.get("pueue") or {}).get("tasks") is not None
        if observed and (t is None or task_rc(t) is not None):
            if spec: retire_job(cfg, f.name, spec)
            elif not cfg.run.dry: f.unlink(missing_ok=True)   # no history for tidy to collect
            continue
        if src.resolve() == wt or wt in src.resolve().parents:
            state, _ = job_state(hs, ref)
            unknown = "queue unavailable" if p.get("ok") else "host unreachable"
            why.append(f"job {ref} ({f.name}) " + (f"is {state}" if observed else f"on {hn}: {unknown}, assumed running"))
    for u in mine:
        why += [f"unit {u['name']}'s job {j}" for j in unit_jobs(cfg, hs, u["name"])]
    pats = cfg.c.get("busy", {}).get("patterns", BUSY_PATTERNS)
    if pats:
        rx = re.compile("|".join(re.escape(x) for x in pats))
        for l in (ps if ps is not None else sh(["ps", "-axo", "pid=,command="])[1]).splitlines():
            pid, _, c = l.strip().partition(" ")
            if not pid.isdigit() or not rx.search(c) or int(pid) == os.getpid(): continue
            cwd = proc_cwd(int(pid))
            if any(n in c for n in names) or (cwd and (cwd == wt or wt in cwd.parents)):
                why.append(f"process {pid} ({c.strip()[:80]})")
    return why

def proc_cwd(pid):
    """A local process's working directory, or None."""
    try: return Path(os.readlink(f"/proc/{pid}/cwd")).resolve()
    except OSError: pass
    rc, o, e = sh(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"], timeout=10)
    n = next((l[1:] for l in o.splitlines() if l.startswith("n")), None)
    return Path(n).resolve() if rc == 0 and n else None

def cmd_busy(cfg, a):
    """janus busy <wt>: exit 0 (and say why) while a job or a mutation run uses the tree, 1 when it is free (row 53)."""
    cfg.run.ro = True   # read-only on every host (the probe leaves the overload tracker alone)
    why = busy_reasons(cfg, a.wt)
    return (0, [f"busy: {w}" for w in why]) if why else (1, [f"free: no janus job, unit job or [busy] process uses {Path(a.wt).resolve()}"])

def cmd_cancel(cfg, a):
    """Cancel a janus job (<host>:<task>) that outlived its intent (issue 36): see cancel_job."""
    for l in cancel_job(cfg, a.job, force=a.force): say(l)

def stop_job_cmd(h, jid):
    """Shell that stops what a job left behind, by name: its podman container (runner podman) or its systemd scope (Linux)."""
    if not jid or h.get("local"): return ""
    if h.get("runner") == "podman": return f"podman stop -t 5 janus-run-{jid} >/dev/null 2>&1; "
    return f"systemctl --user stop janus-{jid}.scope >/dev/null 2>&1; "

# The patch helper's systemd scope (remote_patch): one name per project copy on a host (a hash of the project's root there),
# with that root in its Description. A scope is this project's only when both match: recovery and janus thrash stop or reset
# it only then, never a scope of the same name another project or a person made.
def patch_scope(h):
    return "janus_patch-" + hashlib.sha256(str(h["root"]).encode()).hexdigest()[:16] + ".scope"   # janus_ (not janus-): no job id for cap.sh's janus-*.scope

def patch_scope_desc(h):
    return f"janus patch {h['root']}"

def patch_scope_sh(h, act="", grace=5):
    """Shell printing this project's patch scope on host h as one word: none, foreign (a scope of that name that is not this
    project's), nosystemd, unknown, or owned-<ActiveState>. act "stop": an owned scope's processes get TERM, those left KILL
    grace s later (a stop never waits out systemd's 90 s), then it is stopped and its failed state reset; the word printed is
    its state after that. The ownership is checked in the same script, right before."""
    s, d = shlex.quote(patch_scope(h)), shlex.quote(patch_scope_desc(h))
    stop = (f'if systemctl --user kill --signal=TERM {s} >/dev/null 2>&1; then sleep {grace}; systemctl --user kill --signal=KILL {s} >/dev/null 2>&1; fi; '
            f'systemctl --user stop {s} >/dev/null 2>&1; systemctl --user reset-failed {s} >/dev/null 2>&1; '
            f'a=$(systemctl --user show -p ActiveState --value {s} 2>/dev/null); ') if act == "stop" else ""
    return (f"if ! command -v systemctl >/dev/null 2>&1; then echo nosystemd; "
            f"elif ! l=$(systemctl --user show -p LoadState --value {s} 2>/dev/null); then echo unknown; "
            f'elif [ "$l" != loaded ]; then echo none; '
            f'elif [ "$(systemctl --user show -p Description --value {s} 2>/dev/null)" != {d} ]; then echo foreign; '
            f'else a=$(systemctl --user show -p ActiveState --value {s} 2>/dev/null); {stop}echo "owned-${{a:-unknown}}"; fi')

def patch_scope_state(h, act=""):
    """(state word of patch_scope_sh, detail): what this project's patch helper scope on h is (act "stop": stopped, when owned)."""
    if h.get("local"): return "nosystemd", "a local host has no patch scope"
    rc, o, e = hrun(h, patch_scope_sh(h, act), timeout=60)
    w = (o.split() or [""])[-1]
    return (w, "") if not rc and re.fullmatch(r"none|foreign|nosystemd|unknown|owned-[a-z-]+", w) else ("unknown", (e or o).strip()[-160:] or f"no answer (exit {rc})")

def cancel_leftovers(cfg, ref, h):
    """A cancel of a task its host no longer has: the records janus keeps for it (runs/busy/<jid>, runs/jobs/<jid>.json here, and
    <jid>.wait/.gwait/.res in the host's runs dir) are removed, since they still read as a job (busy trees, [old-rule:<host>] when
    admission paused: 'no task 689 on mac' left them for good). Err when there is nothing either."""
    hn, _, tid = ref.partition(":")
    jids = [f.name for f in sorted((cfg.f("runs") / "busy").glob("*")) if f.is_file() and f.read_text().split("\t", 1)[0].strip() == ref] if (cfg.f("runs") / "busy").is_dir() else []
    if not jids: raise Err(f"no task {tid} on {hn}, and janus keeps no record of it")
    if cfg.run.dry: return [f"+ remove the records of {ref} (gone from {hn}'s pueue): {', '.join(jids)}"]
    rd = runs_dir(cfg, h)
    for j in jids:
        for f in (cfg.f("runs") / "busy" / j, cfg.f("runs") / "jobs" / f"{j}.json", pending_path(cfg, j)): f.unlink(missing_ok=True)
        hrun(h, "rm -f " + " ".join(qp(f"{rd}/{j}{x}") for x in (".wait", ".gwait", ".res")), timeout=60)
    return [f"no task {tid} on {hn} (it is gone): removed what janus kept for it ({', '.join(jids)}: busy record, job record, wait and reservation files)"]

def cancel_job(cfg, ref, force=False):
    """Cancel job <host>:<task>: its files are saved here first (runs/<jid>.*; refused when that fails, unless force: nothing is
    removed before it is collected), then pueue kill and remove, then its container or scope is stopped by name."""
    if re.fullmatch(r"request-[\w-]+", ref):
        jid = ref[len("request-"):]; f = pending_path(cfg, jid)
        try: request = json.loads(f.read_text())
        except (OSError, ValueError): raise Err(f"no pending job request {ref}")
        record = cfg.f("runs") / "jobs" / f"{jid}.json"
        if record.is_file():
            spec = json.loads(record.read_text())
            raise Err(f"cancel the recorded task with janus cancel {spec['host']}:{spec['task']}")
        if request["phase"] != "refused" and not force:
            raise Err(f"confirm the submission outcome on {request['host']} first, then janus cancel {ref} --force clears the local request")
        if cfg.run.dry: return [f"+ withdraw {ref}"]
        f.unlink(missing_ok=True)
        return [f"withdrew local placement request {ref}"]
    hn, _, tid = ref.partition(":")
    if hn not in cfg.hosts or not tid.isdigit(): raise Err("expected <host>:<task id>")
    h = cfg.hosts[hn]; t = task_status(h, tid)
    if t is None: raise Err(f"{hn}: queue unavailable; retaining {ref} and its records")
    if not t: return cancel_leftovers(cfg, ref, h)   # the task is gone: what janus kept for it still read as a job (busy, waiting)
    if own_label(cfg, t) is None:   # cross-project safety: never another project's job, nor one with no project id (machine state)
        raise Err(f"refused: {hn}:{tid} ({t.get('label')}) is " + ("machine state (no project id)" if untagged(t) else "another project's job")
                  + f": janus acts only on its own; if it must go, pueue kill {tid} on {hn} by hand")
    if t.get("group") not in LANES and not str(own_label(cfg, t)).startswith(("unit:", "run:")): raise Err(f"{hn}:{tid} is not a janus lane job ({t.get('label')}); stop units with janus stop")
    jid = job_of(t); out = []
    if cfg.run.dry: return [f"+ save {hn}:{tid}'s files; {stop_job_cmd(h, jid)}{pueue(h)} kill {tid}; remove"]
    if jid and not h.get("local"):
        loc = cfg.f("runs"); loc.mkdir(exist_ok=True)
        r = sh(["rsync", "-a", "-e", " ".join(SSH), f"{h['ssh']}:{runs_dir(cfg, h)}/{jid}.*", f"{loc}/"], timeout=300)
        if r[0] and not force: raise Err(f"refused: {hn}:{tid}'s files could not be saved here ({r[2].strip()[-80:]}); --force cancels anyway")
    elif not jid: save_task_log(cfg, h, {"name": f"_cancelled/{hn}-{tid}"}, tid)
    hrun(h, f"{pueue(h)} kill {tid} 2>/dev/null; {stop_job_cmd(h, jid)}sleep 2; {pueue(h)} remove {tid} 2>/dev/null; true", timeout=60)
    out.append(f"cancelled {hn}:{tid} ({t.get('label')}); its files are in {cfg.f('runs') if jid and not h.get('local') else runs_dir(cfg, h) if jid else cfg.p('out', 'out') / '_cancelled'}")
    return out

def thrash_cfg(cfg, h):
    """(threshold PSI, minutes over it) for a shared host: `thrash_psi` when set, else the host's admission pause threshold
    (`psi_pause`) -- item 19: a fixed default of 40 was higher than the 10 that pauses admission, so a shared host whose
    pressure paused admission (PSI ~20) never reached the thrash threshold and nothing stopped its job."""
    return (float(h["thrash_psi"]) if "thrash_psi" in h else float(capv(cfg, h, "psi_pause")), float(h.get("thrash_min", 5)))

def host_psi(p):
    v = p.get("cap_psi") or p.get("psi")
    return fl(v) if v not in (None, "") else None

def thrash_track(cfg, hs):
    """{host: (psi, minutes over thrash_psi)} for shared hosts; the over-since times are kept in thrash.json (writer only)."""
    st = cfg.jget("thrash.json"); out = {}
    for n, h in cfg.hosts.items():
        if not h.get("shared") or not (hs.get(n) or {}).get("ok"): st.pop(n, None); continue
        psi = host_psi(hs[n]); lim, _ = thrash_cfg(cfg, h)
        if psi is None or psi <= lim: st.pop(n, None); out[n] = (psi, 0.0); continue
        st.setdefault(n, int(now())); out[n] = (psi, (now() - st[n]) / 60)
    cfg.jput("thrash.json", st)
    return out

def own_admitted_jobs(cfg, hs, n):
    """[(ref, jid, spec, started)] this project's jobs running past admission on host n, newest first."""
    jd = cfg.f("runs") / "jobs"; p = hs.get(n) or {}; r = []
    for tid, t in ((p.get("pueue") or {}).get("tasks") or {}).items():
        jid = job_of(t); f = jd / f"{jid}.json" if jid else None
        if own_label(cfg, t) is None or not f or not f.is_file() or job_state(hs, f"{n}:{tid}")[0] != "running": continue
        try: spec = json.loads(f.read_text())
        except ValueError: continue
        if spec.get("host") != n or str(spec.get("task")) != str(tid): continue   # recorded by this project for this very task
        info = (t.get("status") or {}).get("Running", {}) if isinstance(t.get("status"), dict) else {}
        try: t0 = calendar.timegm(time.strptime((info.get("start") or "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except ValueError: t0 = int(spec.get("at", 0))
        r.append((f"{n}:{tid}", jid, spec, t0))
    return sorted(r, key=lambda x: x[3], reverse=True)

def requeue_host(cfg, hs, units, n, spec):
    """Another host where the job may run now (reachable, not thrashing, room by admission, meets the job's --needs), else n. Host-only worktrees and historical pinned records stay on n."""
    if spec.get("pinned"): return n
    needs = job_needs(spec.get("needs"), spec.get("usb")); states = placement_states(cfg); fs = host_facts(cfg) if needs else {}
    for m, h in cfg.hosts.items():
        p = hs.get(m) or {}
        if not h.get("local") and (spec.get("local_tree_only") or ("root_destination" in spec and spec["root_destination"] != m)): continue
        if m == n or states[m] in MARK_KINDS or not p.get("ok") or not host_meets(cfg, m, fs.get(m), needs)[0]: continue
        if (p.get("pueue") or {}).get("tasks") is None or fallback_reason(cfg, m, p, bool(spec.get("unit"))): continue
        if h.get("shared") and (host_psi(p) or 0) > thrash_cfg(cfg, h)[0]: continue
        if host_cap(cfg, m, p, units)["free"] > 0 and not host_cap(cfg, m, p, units)["pause"]: return m
    return n

def requeue(cfg, spec, to):
    """Queue a recorded job (.janus/runs/jobs/<jid>.json) again on host to; returns what janus run printed last (its new id)."""
    args = argparse.Namespace(host=to, substitute_for=spec.get("host") if to != spec.get("host") else None, local_tree_only=spec.get("local_tree_only"), root_destination=spec.get("root_destination", spec.get("host")), needs=spec.get("needs"), broad=spec.get("broad"), inputs=spec.get("inputs"), no_cache=spec.get("no_cache", False), lane=spec.get("lane", "jobs"), unit=spec.get("unit"), wt=spec["wt"], subdir=spec.get("subdir"),
                              usb=spec.get("usb", False), priority=spec.get("priority") or 0, no_wait=True, allow_unmerged=True, command=[spec["cmd"]], requeued=spec.get("requeued"))
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf): cmd_run(cfg, args)
    return (buf.getvalue().strip().splitlines()[-1:] or ["?"])[0]

def thrash_log(cfg, h, jid, line):
    """Finding 8: write the stop/re-queue where the job's own record is -- its log (locally the collected copy) and the host's
    job_log, when it has one -- so a stopped job's log says what happened to it and who did it."""
    txt = f"{ts()} janus thrash: {line}"
    if jid:
        loc = Path(runs_dir(cfg, h)) / f"{jid}.log" if h.get("local") else cfg.f("runs") / f"{jid}.log"
        try:
            loc.parent.mkdir(parents=True, exist_ok=True)
            with loc.open("a") as f: f.write(txt + "\n")
        except OSError: pass
    jl = h.get("job_log")
    if jl and jl != "/dev/null": hrun(h, f"printf '%s\\n' {qp(txt)} >> {qp(jl)}", timeout=30)

PATCH_RUNNING = ("owned-active", "owned-activating", "owned-reloading", "owned-deactivating")

def tend_thrash(cfg, hs, units, log, dry=False, explain=False):
    """Lines saying what was (or, dry, would be) done on each shared host over its thrash limit. Finding 8: the stop and the
    re-queue are written to the job's own log and named in the line (the check's finding reads it), and the over-since clock is
    reset after an action, so one pass never stops the next newest job too. This project's patch helper (its own scope, by
    name and Description: patch_scope) is stopped first, as that pass's one action; another project's is never touched.
    explain: a line for every shared host, also those left alone (janus thrash)."""
    out = []
    for n, (psi, mins) in thrash_track(cfg, hs).items():
        lim, need = thrash_cfg(cfg, cfg.hosts[n]); h = cfg.hosts[n]
        if psi is None or psi <= lim or mins < need:
            if dry or explain: out.append(f"{n}: memory PSI {psi if psi is not None else '-'} (limit {lim:g} for {need:g} min): {'over for ' + format(mins, '.0f') + ' min' if mins else 'fine'}")
            continue
        head = f"{n} thrashing (memory PSI {psi} over {lim:g} for {mins:.0f} min)"
        ps, pwhy = patch_scope_state(h)   # a read: a dry run asks too, so it says what it would really do
        if ps in PATCH_RUNNING:
            msg = f"{head}: stop this project's patch helper ({patch_scope(h)}) first"
            if dry: out.append("would " + msg); continue
            st = cfg.jget("thrash.json"); st[n] = int(now()); cfg.jput("thrash.json", st)   # claimed before the host is touched, as for a job
            with cfg.unlocked(): ps2, why2 = patch_scope_state(h, "stop")   # ownership checked again on the host, right before the stop
            line = f"{msg}: " + ("stopped (its collect or backup fails and keeps the earlier patch)" if ps2 in ("owned-inactive", "none")
                                 else f"NOT stopped ({ps2}{': ' + why2 if why2 else ''})")
            rec = cfg.jget("thrash-acts.json"); rec[str(int(now()))] = line; cfg.jput("thrash-acts.json", dict(list(rec.items())[-50:]))
            out.append(line); log(line); continue
        pnote = {"foreign": f"; {patch_scope(h)} there is not this project's (left alone)",
                 "unknown": f"; its patch helper scope could not be read ({pwhy or 'systemctl --user did not answer'})"}.get(ps, "; no patch helper of this project runs there")
        jobs = own_admitted_jobs(cfg, hs, n)
        if not jobs: out.append(f"{n}: memory PSI {psi} over {lim:g} for {mins:.0f} min, but no job of this project runs there{pnote}: nothing to stop"); continue
        ref, jid, spec, _ = jobs[0]; to = requeue_host(cfg, hs, units, n, spec)
        msg = f"{head}: stop {ref} ({jid}, newest of {len(jobs)}), re-queue on {to}" + (pnote if ps in ("foreign", "unknown") else "")
        if to == n: msg += " (no other host has room or meets it: re-queued on the SAME host, which is still over the limit)"
        if dry: out.append("would " + msg); continue
        st = cfg.jget("thrash.json"); st[n] = int(now()); cfg.jput("thrash.json", st)   # claimed before the host is touched: finding 8's over-since clock restarts, so no other pass or command stops/re-queues this job or the next one meanwhile
        try:
            with cfg.unlocked(): done = cancel_job(cfg, ref, force=True); new = [requeue(cfg, spec, to)]   # the host's kill, the file copy, the re-queue: not under the writer lock (a cancelled task cannot be cancelled again, so the re-queue happens once)
            line = f"{msg}: {'; '.join(done)}; now {new[0]}"
            rec = cfg.jget("thrash-acts.json"); rec[str(int(now()))] = line; cfg.jput("thrash-acts.json", dict(list(rec.items())[-50:]))
            if spec.get("unit"): board(cfg, "direct", spec["unit"], f"your job {ref} was stopped on {n} (host thrashing) and re-queued as {new[0]}: wait on that id")
            try:
                with cfg.unlocked(): thrash_log(cfg, cfg.hosts[n], jid, line)
            except LockLost: raise
            except Err as e: out.append(f"{msg}: (its job log could not be written: {e})")
            out.append(line)
        except LockLost: raise
        except Err as e: out.append(f"{msg}: failed: {e}")
        log(out[-1])
    return out

def cmd_thrash(cfg, a):
    """Shared hosts' memory pressure and what the watcher does (--dry-run: says what it would do, changes nothing)."""
    if cfg.run.dry: cfg.run.ro = True
    with cfg.unlocked(): hs = probe_all(cfg)   # never under the writer lock
    units = Beads(cfg).units()
    for u in units: u["state"] = unit_state(u, hs, {})
    if not any(h.get("shared") for h in cfg.hosts.values()): say("no host has shared = true"); return
    lines = tend_thrash(cfg, hs, units, lambda m: None, dry=cfg.run.dry or cfg.run.ro, explain=True)
    lines += [f"{n}: shared, but it did not answer the probe: not judged, nothing done" for n, h in cfg.hosts.items() if h.get("shared") and not (hs.get(n) or {}).get("ok")]
    for l in lines: say(l)

def orphan_jobs(cfg, hs, units):
    """Jobs whose owner is gone: [(ref, why)]. A lane job of a closed unit, or of an open unit whose agent ended and is not parked.
    A host that did not answer has no jobs here: unknown is never an orphan."""
    names = {u["name"]: u for u in units}; out = []
    for hn, p in hs.items():
        for tid, t in ((p.get("pueue") or {}).get("tasks") or {}).items():
            lab = own_label(cfg, t) or ""   # only this project's jobs (another project's, or none's, are never cancelled)
            if task_rc(t) is not None or not lab.startswith("unit:"): continue
            u = names.get(lab[5:])
            if not u: out.append((f"{hn}:{tid}", f"its unit {lab[5:]} is closed"))
            elif agent_ended(u) and not u.get("_park") and not u.get("parked") and not u.get("_sync_failed"):
                out.append((f"{hn}:{tid}", f"its unit {u['name']}'s agent ended ({u['state']}) and is not parked"))
    return out

def recorded_jid(cfg, hn, tid):
    """The job id janus run recorded for <host>:<task> (.janus/runs/jobs; the newest record, pueue reuses ids), or None."""
    best = (-1, None); jd = cfg.f("runs") / "jobs"
    for f in jd.glob("*.json") if jd.is_dir() else []:
        try: s = json.loads(f.read_text())
        except ValueError: continue
        if s.get("host") == hn and str(s.get("task")) == str(tid) and s.get("at", 0) > best[0]: best = (s.get("at", 0), f.stem)
    return best[1]

def task_output(cfg, hn, tid, full=False):
    """(exit code, text) of task <host>:<tid>'s output: its pueue log. Row 223: when the task was a janus job and its pueue log
    is empty or the task is gone (cancelled and removed), the job's own run log (runs/<job>.log: this host's, the copy saved
    here, else the remote host's), named in the first line."""
    h = cfg.hosts[hn]; rc, o, e = hrun(h, f"{pueue(h)} log {int(tid)}" + (" --full" if full else ""), timeout=60)
    t = task_status(h, tid); jid = job_of(t) if t else recorded_jid(cfg, hn, tid)
    if not jid: return rc, o if rc == 0 else (e or o)
    if rc == 0 and t:
        try: body = (json.loads(hrun(h, f"{pueue(h)} log {int(tid)} --json", timeout=60)[1]).get(str(tid)) or {}).get("output")
        except ValueError: body = "?"
        if body: return rc, o
    for f in ([Path(runs_dir(cfg, h)) / f"{jid}.log"] if h.get("local") else []) + [cfg.f("runs") / f"{jid}.log"]:
        if f.is_file() and f.stat().st_size: return 0, f"(pueue has no output for {hn}:{tid}: the job's run log {f})\n" + f.read_text(errors="replace")
    if not h.get("local"):
        r = hrun(h, f"cat {qp(f'{runs_dir(cfg, h)}/{jid}.log')} 2>/dev/null", timeout=60)
        if r[1].strip(): return 0, f"(pueue has no output for {hn}:{tid}: the job's run log on {hn}, runs/{jid}.log)\n" + r[1]
    return rc, o if rc == 0 else (e or o)

def job_of(t):
    m = re.search(r"/runs/([^/ ]+)\.sh", (t or {}).get("command", ""))
    return m.group(1) if m else None

def facts_line(n, f):
    """One host's discovered facts as one line."""
    if not f: return f"{n}: never discovered (unreachable so far)"
    tools = [t for t in f["tools"] if t not in ("git", "rsync", "python3", "flock", "security")]
    extra = [x for x in f["features"] if x not in f["tools"] and x not in (f.get("os"), f.get("arch"))]
    caches = " ".join(f"{k}={v}" for k, v in sorted(f.get("caches", {}).items()))   # facts saved by an older janus have neither key
    return (f"{n}: {f.get('os')} {f.get('arch')}, {f.get('cores')} cores, {(f.get('mem_mb') or 0) / 1024:.1f} GB RAM, {f.get('disk_gb')} GB free; "
            f"tools {' '.join(tools) or '-'}; features {' '.join(extra) or '-'}; logins {' '.join(f['logins']) or '-'}; "
            f"devices {' '.join(f['devices']) or '-'}; container {f.get('container') or '-'}; caches {caches or '-'} (as of {ts(f.get('at'))})")

CLIENTS = ("claude", "codex", "opencode")

def clients_line(cfg, n, f):
    """installed (on the host's PATH), configured (a login present there: its presence only, never the credential) and usable (a
    janus model of that tool is allowed by the one config and may run on the host) for each coding client. A host never
    discovered says unknown, never absent."""
    if not f: return f"  clients: unknown ({n} not discovered)"
    from janus.ledger import model_tool
    from janus.ledger import model_ok
    out = []
    for c in CLIENTS:
        use = [m for m, mc in cfg.models.items() if model_tool(mc) == c and n in mc.get("hosts", list(cfg.hosts)) and model_ok(cfg, m)[0]]
        out.append(f"{c}: " + ("installed" if c in f["tools"] else "absent") + (", login present" if c in f["logins"] else "") + (f", usable via {'/'.join(use)}" if use and c in f["tools"] else ", not usable by janus config"))
    return "  clients: " + "; ".join(out)

def cmd_hosts(cfg, a):
    """janus hosts: what each host is (discovered: OS, arch, cores, memory, disk, tools, agent logins, devices; cached, refreshed
    by check after [capacity] discover_h, or now with --refresh). --mark HOST gone|returning|clear: the owner's word on a host
    that does not answer (probe.host_liveness): gone redirects its work now, returning keeps it waiting, clear goes back to the clock."""
    if getattr(a, "mark", None): return mark_host(cfg, *a.mark)
    cfg.run.ro = cfg.run.ro or not a.refresh   # only --refresh saves what it found
    fs = host_facts(cfg, refresh=True if a.refresh else "stale")
    with cf.ThreadPoolExecutor(8) as ex: hs = dict(zip(cfg.hosts, ex.map(lambda n: probe(n, cfg.hosts[n], ro=True, cfg=cfg), cfg.hosts)))
    use = {n: class_rows(p) if p["ok"] else [] for n, p in hs.items()}
    if a.json: return 0, [json.dumps({n: {**(fs.get(n) or {}), "usage": use[n]} for n in cfg.hosts}, indent=1)]
    m = lambda s: "-" if s is None else f"{s / 60:.0f}m" if s >= 90 else f"{s}s"
    L = []
    for n in cfg.hosts:   # per job class: runs, expected run time, learned cores (the host's own cap.sh numbers)
        L.append(facts_line(n, fs.get(n))); L.append(clients_line(cfg, n, fs.get(n)))
        L += [f"  {u['class']}: {u['runs']} runs, expect {m(u['expect_s'])}, {u['cores']} core(s)" for u in use[n][:8]]
    return 0, L

def mark_host(cfg, name, mark):
    if name not in cfg.hosts: raise Err(f"no host {name!r} in janus.toml (hosts: {', '.join(cfg.hosts)})")
    if mark not in (*MARK_KINDS, "clear"): raise Err(f"mark {mark!r}: gone, returning or clear")
    with cfg.writer():
        mk = cfg.jget(MARKS)
        if mark == "clear": mk.pop(name, None)
        else: mk[name] = {"mark": mark, "at": now()}
        cfg.jput(MARKS, mk)
    st, since = host_liveness(cfg)[name]
    return 0, [f"janus: {name} {'mark cleared' if mark == 'clear' else 'marked ' + mark}; now {st}" + (f" (down since {ts(since)})" if since else "")]

def collect_job(cfg, ref):
    hn, _, tid = ref.partition(":")
    if hn not in cfg.hosts or not tid.isdigit(): raise Err("expected <host>:<task id>")
    h = cfg.hosts[hn]; t = task_status(h, tid)
    if t is None: raise Err(f"{hn}: queue unavailable; cannot collect task {tid}")
    if not t: raise Err(f"no task {tid} on {hn}")
    jid = job_of(t); rc = task_rc(t)
    if rc is None: say(f"{hn}:{tid} is {next(iter(t['status'])) if isinstance(t['status'], dict) else t['status']}, not finished"); return 3
    local = cfg.f("runs"); local.mkdir(exist_ok=True)
    if jid and not h.get("local"):
        r = sh(["rsync", "-a", "-e", " ".join(SSH), f"{h['ssh']}:{runs_dir(cfg, h)}/{jid}.*", f"{local}/"], timeout=300)
        if r[0]: raise Err(f"copy from {hn} failed: {r[2].strip()[-120:]}")
    if jid: retire_job(cfg, jid)
    if jid and (local / f"{jid}.log").exists(): sys.stdout.write((local / f"{jid}.log").read_text())
    try: rc = int((local / f"{jid}.rc").read_text().strip())
    except Exception: pass
    say(f"janus: {hn}:{tid} ({t.get('label')}) exit {rc}; files in {local}/{jid}.*")
    return rc
