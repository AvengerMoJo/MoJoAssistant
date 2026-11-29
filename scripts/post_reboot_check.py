#!/usr/bin/env python3
"""Post-reboot health check: is everything that should be running, running and reachable?

The checklist is DATA, not code: ~/.memory/config/reboot_checklist.json (personal layer).
Nothing here is hardcoded to a host, port or unit name. This script only READS and reports; it
never starts, stops or restarts anything. Exit status 0 only when every check passed.

Check types (field `type`):
  systemd_user   unit active (finished RemainAfterExit oneshots report active too)
  systemd_system same, for system units
  http           GET/POST a URL; `expect` is the list of acceptable status codes
  tcp            a TCP connect succeeds
  mount          path is a mount point
  docker         container exists and is running
  failed_units   no failed units, except those matching `ignore` substrings (user and system)
  scheduler      MoJoAssistant reachable over MCP; reports task counts (informational)

Failures are pushed through the ntfy adapter already configured in
~/.memory/config/notifications_config.json (endpoint and token variable come from there; nothing
is hardcoded). A notify error is printed and reflected in the exit code, never swallowed.

Usage:  scripts/post_reboot_check.py [--config PATH] [--json] [--only NAME_SUBSTR] [--no-notify]
Writes the latest result to ~/.memory/state/post_reboot_check.json.
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path(os.path.expanduser("~"))
DEFAULT_CONFIG = Path(os.environ.get("MEMORY_PATH", HOME / ".memory")) / "config" / "reboot_checklist.json"
STATE_FILE = Path(os.environ.get("MEMORY_PATH", HOME / ".memory")) / "state" / "post_reboot_check.json"


def run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def check_systemd(c, user):
    base = ["systemctl"] + (["--user"] if user else [])
    rc, out, _ = run(base + ["is-active", c["unit"]])
    # a oneshot unit with RemainAfterExit that finished reports "active", so one rule covers all
    return (out == "active", out or "unknown")


def check_http(c):
    data = json.dumps(c["json"]).encode() if "json" in c else None
    headers = {"User-Agent": "post-reboot-check"}
    headers.update(c.get("headers") or {})
    if data:
        headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(c["url"], data=data, headers=headers, method=c.get("method", "POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=c.get("timeout", 8)) as r:
            code = r.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except (urllib.error.URLError, OSError, socket.timeout) as exc:
        return False, f"unreachable ({getattr(exc, 'reason', exc)})"
    ok = code in c.get("expect", [200])
    return ok, f"HTTP {code}" + ("" if ok else f" (expected {c.get('expect', [200])})")


def check_tcp(c):
    try:
        with socket.create_connection((c["host"], c["port"]), timeout=c.get("timeout", 5)):
            return True, "connected"
    except OSError as exc:
        return False, f"refused/unreachable ({exc})"


def check_mount(c):
    # an automount shows two entries (autofs + the real mount) for one path
    rc, out, _ = run(["findmnt", "-rn", "-T", c["path"], "-o", "TARGET,FSTYPE"])
    entries = [ln.split() for ln in out.splitlines() if ln.split()]
    real = [e for e in entries if e[0] == c["path"] and (len(e) < 2 or e[1] != "autofs")]
    if real:
        return True, f"mounted ({real[0][1] if len(real[0]) > 1 else 'fs'})"
    if any(e[0] == c["path"] for e in entries):
        return False, "automount registered but not mounted (NAS unreachable?)"
    return False, f"not a mount point (parent: {entries[0][0] if entries else 'none'})"


def check_docker(c):
    rc, out, err = run(["docker", "inspect", "-f", "{{.State.Status}}", c["name"]])
    if rc != 0:
        return False, "container missing" if "No such" in err else (err or "docker error")[:80]
    return out == "running", out


def check_failed(c):
    ignore = c.get("ignore", [])
    bad = []
    for scope in (["--user"], []):
        _, out, _ = run(["systemctl"] + scope + ["--failed", "--no-legend", "--plain"])
        for line in out.splitlines():
            name = line.split()[0] if line.split() else ""
            if name and not any(s in name for s in ignore):
                bad.append(name)
    return (not bad, "none" if not bad else ", ".join(bad))


def load_env_var(name):
    val = os.environ.get(name)
    if val:
        return val
    env = REPO / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def load_key():
    return load_env_var("MCP_API_KEY")


NOTIFY_CONFIG = Path(os.environ.get("MEMORY_PATH", HOME / ".memory")) / "config" / "notifications_config.json"


def notify_failures(failed, total, boot):
    """Push the failure list to the configured ntfy adapter. Returns (ok, detail)."""
    try:
        adapters = json.loads(NOTIFY_CONFIG.read_text()).get("adapters", {})
    except (OSError, ValueError) as exc:
        return False, f"cannot read {NOTIFY_CONFIG}: {exc}"
    ad = next((a for a in adapters.values() if a.get("type") == "ntfy" and a.get("enabled")), None)
    if ad is None:
        return False, "no enabled ntfy adapter in notifications_config.json"
    headers = {"Title": f"Post-reboot check: {len(failed)}/{total} failed", "Priority": "4", "Tags": "warning"}
    if ad.get("auth_var"):
        token = load_env_var(ad["auth_var"])
        if not token:
            return False, f"{ad['auth_var']} not found (environment or .env)"
        headers["Authorization"] = f"Bearer {token}"
    body = "\n".join(f"- {r['name']}: {r['detail']}" for r in failed) + f"\n(boot {boot})"
    req = urllib.request.Request(ad["endpoint"], data=body.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status < 300, f"ntfy HTTP {r.status}"
    except (urllib.error.URLError, OSError) as exc:
        return False, f"ntfy unreachable ({getattr(exc, 'reason', exc)})"


def check_scheduler(c):
    key = load_key()
    if not key:
        return False, "MCP_API_KEY not found (environment or .env)"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "scheduler", "arguments": {"action": "list"}}}).encode()
    req = urllib.request.Request(c.get("url", "http://127.0.0.1:8000/"), data=body,
                                 headers={"Content-Type": "application/json", "MCP-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.load(r)
        tasks = json.loads(payload["result"]["content"][0]["text"]).get("tasks", [])
    except Exception as exc:  # report, never hide
        return False, f"scheduler call failed: {exc}"
    counts = {}
    for t in tasks:
        counts[t.get("status")] = counts.get(t.get("status"), 0) + 1
    return True, ", ".join(f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: str(kv[0])))


HANDLERS = {
    "systemd_user": lambda c: check_systemd(c, True),
    "systemd_system": lambda c: check_systemd(c, False),
    "http": check_http, "tcp": check_tcp, "mount": check_mount, "docker": check_docker,
    "failed_units": check_failed, "scheduler": check_scheduler,
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--no-notify", action="store_true", help="do not push failures to ntfy")
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        sys.exit(f"checklist not found: {cfg_path} (see docs/guides/POST_REBOOT_CHECK.md)")
    checks = json.loads(cfg_path.read_text())["checks"]
    results = []
    for c in checks:
        if args.only and args.only not in c["name"]:
            continue
        handler = HANDLERS.get(c["type"])
        if handler is None:
            results.append({"name": c["name"], "ok": False, "detail": f"unknown check type {c['type']!r}", "group": c.get("group", "")})
            continue
        try:
            ok, detail = handler(c)
        except Exception as exc:  # a broken check is a failed check, not a skipped one
            ok, detail = False, f"check error: {exc}"
        results.append({"name": c["name"], "ok": ok, "detail": detail, "group": c.get("group", ""),
                        "note": c.get("note", "")})

    failed = [r for r in results if not r["ok"]]
    summary = {"checked_at": datetime.now().isoformat(timespec="seconds"),
               "boot": run(["uptime", "-s"])[1], "total": len(results), "failed": len(failed), "results": results}
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(summary, indent=2))
    except OSError as exc:
        print(f"warning: could not write {STATE_FILE}: {exc}", file=sys.stderr)

    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        width = max((len(r["name"]) for r in results), default=10)
        group = None
        print(f"post-reboot check @ {summary['checked_at']} (boot {summary['boot']})")
        for r in results:
            if r["group"] != group:
                group = r["group"]
                print(f"\n[{group or 'general'}]")
            print(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['name']:<{width}}  {r['detail']}" + (f"   <- {r['note']}" if not r["ok"] and r.get("note") else ""))
        print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {', '.join(r['name'] for r in failed)}" if failed else ""))
    if failed and not args.no_notify:
        ok, detail = notify_failures(failed, len(results), summary["boot"])
        print(f"notify: {'sent' if ok else 'FAILED'} ({detail})", file=sys.stderr)
        if not ok:
            return 2
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
