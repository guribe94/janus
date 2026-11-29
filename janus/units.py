"""A unit's derived state, its report and the unit queries every layer uses (section 7, Step 2).

unit_state (from the live source it runs in), verdict (report.json's verdict first, else the prose; a resumed report only counts
a verdict written after the resume started; PENDING is not a verdict), report_path/report_json/report_summary, herdr_agents,
ws_id (the workspace agents run in); get_unit/unit_any/all_units (open units, the latest record of any unit), unit_runs/unit_spent,
api_out, the WAITING line of its report (waiting_line_jobs), agent_ended, and whether its tree is its own (own_tree,
main_checkout)."""
import os
from janus.beads import Beads, unit_record
from janus.context import Err, now, sh
from janus.ledger import budget_of, ledger_read
from janus.platform import herdr
from janus.project import own_card, own_label, unit_tmux
import json, re
from pathlib import Path

def unit_state(u, ps, agents):
    """working | idle | blocked | queued | done | failed | gone, from the live source the unit runs in."""
    via = u.get("via")
    if via == "herdr":
        a = agents.get(u["name"])
        return a.get("agent_status", "unknown") if a else "gone"
    p = ps.get(u.get("host"), {})
    if not p.get("ok"): return "unknown"
    if u.get("name") in p.get("reports", {}): u["_report_mtime"] = int(p["reports"][u["name"]] or 0)   # refresh_due: written since last brought here
    if via == "tmux":   # from its screen (the probe): working while it shows the agent busy, idle at its prompt
        t = unit_tmux(u)
        if t not in p.get("tmux", []): return "gone"
        if t in p.get("tmux_dead", {}):   # its process ended, the pane kept (remain-on-exit): a per-turn client's turn is over
            u["_turn_end"] = p["tmux_dead"][t] or "dead"; return "idle"
        return "working" if u.get("turns") or t in p.get("tmux_busy", []) else "idle"   # a per-turn client works while its process lives
    if via == "pueue":
        if (p.get("pueue") or {}).get("tasks") is None: return "unknown"
        t = ((p.get("pueue") or {}).get("tasks") or {}).get(str(u.get("task")))
        if not t: return "gone"
        s = t.get("status"); k = s if isinstance(s, str) else next(iter(s), "")
        if k == "Done": return "done" if s["Done"].get("result") == "Success" or s["Done"] == "Success" else "failed"
        return {"Queued": "queued", "Running": "working"}.get(k, k.lower())
    return "unknown"

def unfinished_text(rp, board=None, unit=None):
    """What an agent whose turn ended with neither a verdict nor a park is told: by its Stop hook (Claude, Codex), and by the
    watcher's one nudge for a client that has no hook (lifecycle.tend_nudge). One text; the board script by its full path."""
    return (f"[janus] Not finished. Before you stop, {rp} must either (a) end with 'VERDICT: DONE', 'VERDICT: BLOCKED' or "
            f"'VERDICT: FAILED' plus the real exit codes of what you ran, or (b) hold a line 'WAITING <job ids>' for jobs you "
            f"submitted detached. Write the true one; never write DONE to get past this check. If you wait for an answer, post it "
            f"with {board or 'board.sh'} post {unit or '<you>'} question <text> and end your turn again.")

REPORT_SEED = "VERDICT: PENDING"   # what launch writes as a new unit's report; the agent's first write replaces it

def reopened(text):
    """text with a final verdict on its line 1 put back to the seed (PENDING), or None when line 1 holds none: a resumed unit's
    report, before its agent writes it again (launch, resume)."""
    t = text.split("\n", 1)
    if not t[0].startswith("VERDICT:") or NONFINAL.search(t[0]): return None
    return REPORT_SEED + "\n" + (t[1] if len(t) > 1 else "")

def report_untouched(cfg, u):
    """The unit's report is still the seed launch wrote: its agent has not written a word (a prompt it sits at, a crash)."""
    try: return report_path(cfg, u).read_text().strip() == REPORT_SEED
    except OSError: return False

def verdict(cfg, u):
    """The unit's final VERDICT line: report.json's verdict when it states one (preferred over the prose, unless an earlier run of
    the unit wrote it: written before this run started, resumed_at or started), else the last
    'VERDICT:' line of its report (a resumed unit: its original report, report_path). A resumed report still holds the earlier
    run's verdict, so only a verdict written after the resume started counts, and a line 1 that is still PENDING means not
    finished. A report whose LAST VERDICT line is PENDING or WAITING is not finished (item 11, finding 2): whatever earlier
    DONE lines or a stale report.json say, it is parked, not done."""
    p = report_path(cfg, u); j = report_json(cfg, u)
    try: text = p.read_text()
    except OSError: text = ""
    t = text.splitlines()
    if u.get("resume"):
        try: mt = p.stat().st_mtime
        except OSError: mt = 0
        jp = p.with_name("report.json")
        if jp.exists(): mt = max(mt, jp.stat().st_mtime)
        if mt < u.get("started", 0) or (t and "PENDING" in t[0]): return None
    # finding 1 (high): the LAST of the report's VERDICT: lines and its park lines decides. A park line after the last VERDICT
    # line means parked, never finished, whatever earlier DONE lines (or a stale report.json) say. Finding 5: a park line counts
    # only when it names a job janus knows (a host in cfg.hosts) -- a prose line, or a park line whose ids janus cannot read
    # (`mac:9` for an unknown host, a bare `9`), is not a park, so the closing VERDICT line still stands.
    # Finding 1 (fix-install6): ONE reader for both readers -- the park jobs come from park_jobs, which reads the ids on the park
    # line or on the line(s) after it (WAIT_RX's `\s*` spans the line break), so a unit parked with its ids on the next line is
    # judged parked here exactly as waiting_line_jobs yields them.
    # A park whose jobs janus has all handled (it resumed the agent on them) is history, not a park: a report may keep its
    # verdict on line 1 above a checkpoint log, as the brief asks.
    vi = next((i for i in range(len(t) - 1, -1, -1) if t[i].startswith("VERDICT:")), None)
    pi, pj = park_jobs(cfg, text)
    if pi is not None and (vi is None or pi > vi) and not set(pj) <= set(u.get("handled_jobs", [])): return None
    last = t[vi] if vi is not None else None                                  # the report's last VERDICT line decides
    if last is not None and NONFINAL.search(last): return None                # ends parked/pending: not finished
    v, present = verdict_line(j)
    if present and not (last and older(p.with_name("report.json"), u.get("resumed_at") or u.get("started"))): return v
    return last

def herdr_agents(cfg):
    r = herdr("agent", "list")
    return {a.get("name") or a["pane_id"]: a for a in (r or {}).get("agents", [])} if r else {}

def ws_id(cfg, create=False):
    lab = cfg.c.get("herdr", {}).get("workspace", cfg.name)
    r = herdr("workspace", "list") or {}
    for w in r.get("workspaces", []):
        if w.get("label") == lab: return w["workspace_id"]
    if create and not cfg.run.dry:
        r = herdr("workspace", "create", "--label", lab, "--no-focus") or {}
        return r.get("workspace", {}).get("workspace_id")

TAB_SEP = " · "   # a unit's tab is labelled <unit> · <model> · <host>: the only tabs janus closes or flags (issue 267)

def orphan_tabs(cfg, names):
    """[(tab_id, unit, label)]: tabs janus opened for units (their label, in this project's workspace, the host one of this
    project's) whose unit is closed. Never another tab: a label that is not exactly janus's, or a unit not recorded as closed,
    is left alone. names: the open units."""
    ws = ws_id(cfg); out = []; au = None
    for t in ((herdr("tab", "list", "--workspace", ws) or {}).get("tabs", []) if ws else []):
        f = (t.get("label") or "").split(TAB_SEP)
        if len(f) != 3 or f[2] not in cfg.hosts or f[0] in names or not t.get("tab_id"): continue
        au = all_units(cfg) if au is None else au
        if au.get(f[0], {}).get("status") == "closed": out.append((t["tab_id"], f[0], t["label"]))
    return out

def report_path(cfg, u):
    """The report janus reads for the unit: out/<unit>/REPORT.md; a local unit launched with --report writes that file instead.
    A remote unit's is always its own folder's (soak 43b): its agent writes <root>/out/<unit>/REPORT.md there and collect
    brings that folder here, never into another unit's."""
    remote = u.get("host") in cfg.hosts and not cfg.hosts[u["host"]].get("local")
    return Path(u["report"]) if u.get("report") and not remote else cfg.p("out", "out") / u["name"] / "REPORT.md"

def older(f, t):
    """File f was last written before epoch t: an earlier run's (no t, or no file: False)."""
    try: return bool(t) and f.stat().st_mtime < t
    except OSError: return False

def report_json(cfg, u):
    """The unit's structured report, report.json next to its REPORT.md (verdict, files_changed, jobs with exit codes,
    tests_added with the failure each catches, left), or {} when it is absent or not a JSON object. janus prefers it over
    parsing the prose and falls back to REPORT.md cleanly (row: structured reports)."""
    try: d = json.loads(report_path(cfg, u).with_name("report.json").read_text())
    except (OSError, ValueError): return {}
    return d if isinstance(d, dict) else {}

def verdict_line(j):
    """('VERDICT: <V>' | None, present): the verdict a report.json states, and whether the file stated one at all. PENDING and
    WAITING are never a final verdict (item 11)."""
    if not j or "verdict" not in j: return None, False
    v = str(j.get("verdict") or "").strip().upper()
    return (f"VERDICT: {v}" if v and v not in NONFINAL_WORDS else None), True

NONFINAL = re.compile(r"VERDICT:\s*(PENDING|WAITING)\b")   # a report that ends WAITING is parked, not finished (item 11)
NONFINAL_WORDS = ("PENDING", "WAITING")

RESULT_RX = re.compile(r"^\W*(result|summary|outcome|conclusion)s?\b\W*", re.I)

def report_summary(text, j=None):
    """(verdict, one-line result) of a unit's report: report.json (j) wins over the prose; its verdict, and a
    'Result:'/'Summary:' line, else the report.json 'left', else the last content line before the final verdict."""
    L = [l.rstrip() for l in text.splitlines()]
    vi = next((i for i in range(len(L) - 1, -1, -1) if L[i].startswith("VERDICT:") and not NONFINAL.search(L[i])), None)
    v = (str(j.get("verdict") or "").strip() if isinstance(j, dict) and j.get("verdict") else "") or (L[vi][8:].strip() if vi is not None else "none")
    res = next((RESULT_RX.sub("", l) for l in L if RESULT_RX.match(l) and len(RESULT_RX.sub("", l)) > 3), None)
    if not res and isinstance(j, dict) and j.get("left"): res = str(j["left"])
    if not res:
        body = [l for l in L[1:vi if vi and vi > 0 else len(L)] if l.strip() and not l.lstrip().startswith(("#", "VERDICT:", "|---", "```"))]
        res = body[-1] if body else ""
    return (v[:24] or "none"), re.sub(r"\s+", " ", res.strip(" -*"))[:140]

def main_checkout(cwd):
    """True when cwd is the main working tree of a repository that has linked worktrees (agents get a worktree, H9)."""
    rc, o, e = sh(["git", "-C", str(cwd), "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir"])
    if rc: return False
    top, gd, cd = o.split("\n")[:3]
    if Path(top).resolve() != Path(cwd).resolve() or Path(cwd, gd).resolve() != Path(cwd, cd).resolve(): return False
    rc, o, e = sh(["git", "-C", str(cwd), "worktree", "list", "--porcelain"])
    return rc == 0 and o.count("\nworktree ") + o.startswith("worktree ") > 1

def get_unit(cfg, name):
    bd = Beads(cfg); u = next((u for u in bd.units() if u["name"] == name), None)
    if not u: raise Err(f"no open unit {name}")
    return bd, u

def own_tree(cfg, u, units):
    """The unit has a worktree of its own: not the project root, not shared with another open unit."""
    c = Path(u["cwd"]).resolve()
    return c != cfg.root.resolve() and not any(Path(x.get("cwd", "/")).resolve() == c for x in units if x["id"] != u["id"])

def force_close_refusal(cfg, u, units):
    """Why `janus close <u> --force` is refused, else None: the one rule close and the guard hook share. A tree of its own is
    refused only when it is a main checkout with linked worktrees. A unit with no tree of its own (the project root, or another
    open unit's tree) is allowed: close never touches that tree, and it keeps the checks that matter there (its agent stopped,
    its remote copy collected) except on a host the owner marked gone, whose copy that mark declares lost."""
    if own_tree(cfg, u, units) and main_checkout(Path(u["cwd"])): return f"{u['cwd']} is a main checkout with linked worktrees"
    return None

ENDED = ("done", "failed", "gone", "idle")

WAIT_RX = re.compile(r"^[ \t*>`#-]*(?:(?:state(?: *[/] *next(?: +command)?)?|next command)[ *`]*:[ *`]*)?(?P<w>waiting)\b\**:?\s*(.*)$", re.M | re.I)   # WAITING, Waiting, waiting: agents write all three (item 8)

JOBREF = re.compile(r"(?<![\w/.-])([A-Za-z0-9][\w.-]*):(\d+)\b")

LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"   # what str.splitlines breaks a line at
ID_LIST = re.compile(r"^\s*(?:[-*+>]|\d+[.)])?[\s,;&`*]*(?:(?:[A-Za-z0-9][\w.-]*:\d+|and)[\s,;&`*]*)+$")   # a line of job ids and nothing else

def park_jobs(cfg, text):
    """(line index, jobs) of the report's last park line that names a job janus knows (a host in cfg.hosts): finding 1 -- the ONE
    reader verdict and waiting_line_jobs share. The ids sit on the park line itself; only when it names none are they read from
    the line(s) after it (`WAITING` with `here:9` on the next line, `WAITING on jobs:` and a bullet or numbered LIST of ids: the
    unit parks on all of them). Review F1 (budget-follow item 9): a following line counts only when it is a list of ids and
    nothing else (ID_LIST), so prose that names a job (a result line `- here:3 exit 0: ...` under a park line) is never read as
    a job to wait for. A blank line and a `Jobs:`-like header are skipped; any other line ends the list.
    Finding 5: a prose line, or a park line whose ids janus cannot read (`mac:9` for an unknown host, a bare `9`), is not a park.
    (None, []) when there is no such park line."""
    out = (None, [])
    for m in WAIT_RX.finditer(text):
        jobs = [f"{h}:{t}" for h, t in JOBREF.findall(m.group(2)) if cfg is None or h in cfg.hosts]
        # WAIT_RX's `\s*` spans the line break: ids caught from the line AFTER the park word are the start of a list
        gap = text[m.end("w"):m.start(2)]; own = bool(jobs) and not any(c in gap for c in LINE_BREAKS)
        for line in ([] if own else text[m.end():].splitlines()):
            st = line.strip()
            if not st: continue
            if st.startswith("VERDICT:"): break
            if ID_LIST.match(line): jobs.extend(f"{h}:{t}" for h, t in JOBREF.findall(line) if cfg is None or h in cfg.hosts); continue
            if st.endswith(":") and not JOBREF.search(line): continue   # a header like `Jobs:` before the list
            break
        # finding A: the line index is a splitlines index, exactly like verdict's `text.splitlines()` (a form feed, U+2028 or
        # \x1c-\x1e counts as a line break in splitlines but not in `count("\n")`, so the two indexes must use one model).
        if jobs: out = (len(text[:m.start()].splitlines()), list(dict.fromkeys(jobs)))
    return out

def report_text(cfg, u):
    try: return report_path(cfg, u).read_text()
    except OSError: return ""

def board_wait(cfg, u, text, hs):
    """An owner-scoped board wait corroborated by the queue or a recorded submission for this turn."""
    from janus.actions.jobs import recorded_jid
    from janus.msgboard import epoch_of
    from janus.transcripts import card_fields
    card = card_fields(cfg, u["name"])
    since = u.get("resumed_at") or u.get("started", 0)
    if not own_card(cfg, card) or card.get("state") != "waiting": return []
    updated = epoch_of(card.get("updated") or "")
    if not updated or updated < since: return []
    step = re.fullmatch(r"waiting(?: on)?(?: jobs?)?[: ]+(.+)", card.get("step", ""), re.I)
    if not step or not ID_LIST.fullmatch(step[1]): return []
    mentioned = set(JOBREF.findall(text)); jobs = []
    for host, tid in JOBREF.findall(step[1]):
        if host not in cfg.hosts or (host, tid) not in mentioned: return []
        probe = (hs or {}).get(host, {})
        task = ((probe.get("pueue") or {}).get("tasks") or {}).get(tid) if probe.get("ok") else None
        if task is not None:
            if own_label(cfg, task) != f"unit:{u['name']}": return []
        else:
            jid = recorded_jid(cfg, host, tid)
            rec = cfg.jget(f"runs/jobs/{jid}.json") if jid else {}
            if rec.get("unit") != u["name"] or rec.get("at", 0) < since: return []
        jobs.append(f"{host}:{tid}")
    return jobs


def waiting_line_jobs(cfg, u, hs=None):
    """The jobs (<host>:<task>) named on the latest park line of the unit's report that it has not been resumed for yet. A resumed
    unit's report counts only once written after the unit started. Finding 1: the same reader verdict uses (park_jobs), so the two
    never disagree about whether the unit is parked."""
    try:
        if u.get("resume") and report_path(cfg, u).stat().st_mtime < u.get("started", 0): return []
    except OSError: return []
    text = report_text(cfg, u)
    _, jobs = park_jobs(cfg, text)
    if not jobs: jobs = board_wait(cfg, u, text, hs)
    done = set(u.get("handled_jobs", []))
    return [j for j in dict.fromkeys(jobs) if j not in done]

def unit_runs(u): return list(dict.fromkeys([*u.get("runs", []), *([u["run"]] if u.get("run") else [])]))

def unit_spent(cfg, u, wrapup=False):
    """Dollars the unit's runs have used (ledger: each run's done cost, its budget while it runs), over all its resumes; the
    wrap-up run is outside the unit's budget and counted only with wrapup=True. A still-open run counts at its BUDGET, never at
    the ledger's reservation (budget + [budget] overshoot_pct: a cap margin, not money, item 31)."""
    pv = cfg.prov.get(cfg.models.get(u.get("model"), {}).get("provider"), {})
    if "ledger" not in pv: return 0.0
    runs = ledger_read(cfg, pv)[0]
    return sum((r["cost"] or 0.0) if r["done"] else budget_of(cfg, r["budget"] or 0.0) for k in unit_runs(u)
               if (r := runs.get(k)) and (wrapup or (k != u.get("wrapup") and k not in u.get("wrapups", []))))

def api_out(cfg, u):
    try: return json.loads((cfg.p("out", "out") / u["name"] / "api.json").read_text())
    except Exception: return {}

def all_units(cfg):
    """Every unit ever recorded (open and closed): {name: meta}; the latest record of a name wins."""
    if cfg.run.all_units is None:
        try:
            r = Beads(cfg).run("list", "--label", "unit", "--all", "-n", "0")
            r = r.get("issues", r) if isinstance(r, dict) else r
        except Err as e: r = []; cfg.run.all_units_err = str(e)   # read as none: callers that remove things say so (tidy)
        out = {}
        for i in sorted(r, key=lambda i: i.get("created_at", "")):
            t = i.get("title", "")
            if not t.startswith("unit:"): continue
            out[t[5:]] = {**unit_record(i), "id": i["id"], "name": t[5:], "status": i.get("status"), "_closed_at": i.get("closed_at")}
        cfg.run.all_units = out
    return cfg.run.all_units

def agent_live(u, st):
    """Whether u's agent may still run in state st: working, queued, blocked, unknown (its host cannot say), or idle in tmux (its
    session stays until janus stop ends it; closing a herdr agent's tab ends it)."""
    return st in ("working", "queued", "blocked", "unknown") or (st == "idle" and u.get("via") == "tmux")

def agent_ended(u):
    """The unit's agent is gone: an API run ended, a tmux session or herdr agent is gone (an idle one is alive)."""
    return u.get("state") == "gone" if u.get("via") in ("herdr", "tmux") else u.get("state") in ENDED

def unit_any(cfg, name):
    """An open unit, else the latest record of a closed one."""
    try: u = next((u for u in Beads(cfg).units() if u["name"] == name), None)
    except Err: u = None
    return u or all_units(cfg).get(name)

__all__ = ["unit_state", "unfinished_text", "verdict", "verdict_line", "herdr_agents", "ws_id", "TAB_SEP", "orphan_tabs", "report_path", "report_json", "report_summary", "RESULT_RX", "main_checkout", "force_close_refusal", "REPORT_SEED", "reopened", "report_untouched", "get_unit", "own_tree", "ENDED", "WAIT_RX", "JOBREF", "report_text", "waiting_line_jobs", "unit_runs", "unit_spent", "api_out", "all_units", "agent_live", "agent_ended", "unit_any"]


def no_remote_copy(u):
    """A unit whose remote output check must not copy: it failed or is still being started, or a close is removing its copy."""
    return u.get("via") in ("failed", "starting") or bool(u.get("closing"))

def busy_mark(op):
    """What a launch or close records on the unit's record before its remote part runs without the writer lock."""
    return {"op": op, "pid": os.getpid(), "at": int(now())}

def busy_dead(u):
    """The busy mark of a launch or close whose process is gone, else None. Age alone never makes it dead: a slow live operation is not."""
    b = u.get("busy")
    if not b: return None
    if b.get("unconfirmed"): return b
    try:
        pid = int(b.get("pid", 0))
        if pid <= 0: return b
        os.kill(pid, 0); alive = True
    except PermissionError: alive = True
    except (OSError, ValueError, TypeError, OverflowError): alive = False
    return None if alive else b
