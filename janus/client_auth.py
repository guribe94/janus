"""Read agent login status on a host. The probe sends this file to the host's Python over its existing connection."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

CLIENTS = ("claude", "codex", "opencode")


def client_status(client):
    """A list of usable authentication methods (OpenCode: provider IDs), or an explicit reason."""
    if not shutil.which(client):
        return "missing"
    if client == "opencode":
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        try:
            records = json.loads((data / "opencode/auth.json").read_bytes())
        except FileNotFoundError:
            return "signed out"
        providers = []
        if not isinstance(records, dict):
            return "unknown"
        for name, entry in records.items():
            if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) or not isinstance(entry, dict):
                continue
            if ((entry.get("type") == "api" and entry.get("key")) or
                    (entry.get("type") == "oauth" and (entry.get("access") or entry.get("refresh")))):
                providers.append(name)
        return sorted(providers) or "signed out"
    args = ["claude", "auth", "status", "--json"] if client == "claude" else ["codex", "login", "status"]
    p = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=3)
    if client == "claude":
        status = json.loads(p.stdout)
        if not isinstance(status, dict):
            return "unknown"
        if status.get("loggedIn") is False:
            return "signed out"
        if not p.returncode and status.get("loggedIn") is True:
            method = status.get("authMethod")
            if method == "claude.ai": return ["subscription"]
            if method in ("api_key", "api-key", "apiKey"): return ["api_key"]
    else:
        lines = (p.stdout + b"\n" + p.stderr).lower().splitlines()
        if not p.returncode and b"logged in using chatgpt" in lines: return ["subscription"]
        if not p.returncode and any(s.startswith(b"logged in using api key") for s in lines): return ["api_key"]
        if p.returncode and b"not logged in" in lines: return "signed out"
    return "unknown"


def read_clients():
    clients = {}
    for name in CLIENTS:
        try:
            clients[name] = client_status(name)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            clients[name] = "unknown"
    return clients


if __name__ == "__main__":
    print("clients=" + json.dumps(read_clients()))
