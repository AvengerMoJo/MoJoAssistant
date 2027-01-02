"""LM Studio administration: read the state of a host's inference runtime, plan and apply engine updates with a
verification step, and roll back. One module, config-driven hosts (`config/lmstudio_admin.json`, override
`~/.memory/config/lmstudio_admin.json`), one transport per host (local process or ssh).

Rules
- Only a fixed set of `lms` subcommands can run; arguments are checked against a strict pattern. Downloading models,
  removing engines and starting/stopping the server are not reachable from here.
- Every state-changing call is PRE (read the state, refuse if it cannot be read), ACT, POST (read it back, run the
  smoke test). A failed verification restores the previous engine selection and says so; nothing continues silently.
- Every call is appended to `~/.memory/lmstudio_admin/ledger.jsonl`.
- No guessed values: an unreadable number is reported as unreadable, and a missing key or smoke model is an error.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.config.config_loader import load_layered_json_config
from app.config.paths import get_memory_subpath

ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
SAFE_ARG = re.compile(r"^[A-Za-z0-9._@:/+=,-]+$")
# (first, second) subcommand pairs that may run. Anything else is refused before a process starts.
ALLOWED = {("version",), ("ps",), ("ls",), ("server", "status"), ("runtime", "ls"), ("runtime", "survey"),
           ("runtime", "get"), ("runtime", "update"), ("runtime", "select"), ("load",), ("unload",)}
SMOKE_ID = "mojo_smoke"


class LmAdminError(Exception):
    """The operation cannot be done or verified. The message says why; nothing was assumed."""


def load_config() -> Dict[str, Any]:
    repo_default = str(Path(__file__).resolve().parents[2] / "config" / "lmstudio_admin.json")
    cfg = load_layered_json_config(repo_default, get_memory_subpath("config"))
    if not cfg.get("hosts"):
        raise LmAdminError("lmstudio_admin config has no hosts")
    for name, h in cfg["hosts"].items():
        for key in ("transport", "lms", "api_base", "key_var"):
            if not h.get(key):
                raise LmAdminError(f"host {name!r} is missing {key!r}")
        if h["transport"] not in ("local", "ssh"):
            raise LmAdminError(f"host {name!r}: transport must be 'local' or 'ssh'")
        if h["transport"] == "ssh" and not (h.get("ssh_target") and h.get("identity_file")):
            raise LmAdminError(f"host {name!r}: ssh needs ssh_target and identity_file")
    return cfg


def _host(cfg: Dict[str, Any], name: str) -> Dict[str, Any]:
    if name not in cfg["hosts"]:
        raise LmAdminError(f"unknown host {name!r}; configured: {', '.join(cfg['hosts'])}")
    return cfg["hosts"][name]


def ledger_append(event: str, host: str, **fields: Any) -> None:
    d = Path(get_memory_subpath("lmstudio_admin"))
    d.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, "host": host, **fields}
    with open(d / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def _check_args(args: List[str]) -> None:
    if not args or tuple(args[:2]) not in ALLOWED and (args[0],) not in ALLOWED:
        raise LmAdminError(f"lms {' '.join(args[:2])!r} is not an allowed operation")
    bad = [a for a in args if not a.startswith("--") and not SAFE_ARG.match(a)] + \
          [a for a in args if a.startswith("--") and not SAFE_ARG.match(a[2:])]
    if bad:
        raise LmAdminError(f"argument {bad[0]!r} has characters that are not allowed")


def run_lms(cfg: Dict[str, Any], host: str, args: List[str], timeout: Optional[int] = None,
            run: Callable = subprocess.run) -> Dict[str, Any]:
    """Run one allowed lms command on a host. Returns rc/out/err with colour codes removed."""
    h = _host(cfg, host)
    _check_args(args)
    timeout = timeout or int(cfg.get("command_timeout_seconds", 120))
    if h["transport"] == "local":
        cmd = [os.path.expanduser(h["lms"])] + args
    else:
        remote = f"powershell -NoProfile -Command \"& '{h['lms']}' {' '.join(args)}\""
        cmd = ["ssh", "-i", os.path.expanduser(h["identity_file"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               h["ssh_target"], remote]
    try:
        p = run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise LmAdminError(f"{host}: lms {' '.join(args)} did not finish in {timeout}s") from exc
    except OSError as exc:
        raise LmAdminError(f"{host}: cannot start the command: {exc}") from exc
    return {"rc": p.returncode, "out": ANSI.sub("", p.stdout or ""), "err": ANSI.sub("", p.stderr or "")}


def _ok(res: Dict[str, Any], what: str, host: str) -> str:
    if res["rc"] != 0:
        raise LmAdminError(f"{host}: {what} failed (exit {res['rc']}): {(res['err'] or res['out']).strip()[:300]}")
    return res["out"] if res["out"].strip() else res["err"]   # lms writes some answers to stderr


def parse_engines(text: str) -> List[Dict[str, Any]]:
    """`lms runtime ls` -> [{alias, name, version, selected, format}]"""
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\S+)@(\S+)\s+(✓)?\s*(\S+)\s*$", line.strip())
        if m:
            rows.append({"alias": f"{m.group(1)}@{m.group(2)}", "name": m.group(1), "version": m.group(2),
                         "selected": bool(m.group(3)), "format": m.group(4)})
    return rows


def parse_updates(text: str) -> List[Dict[str, Any]]:
    """`lms runtime get --list` -> [{name, installed, available, update}]"""
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)\s+(\S+)\s+(.+?)\s*$", line.strip())
        if m and m.group(1) != "NAME" and re.match(r"^\d", m.group(2)) and re.match(r"^\d", m.group(3)):
            rows.append({"name": m.group(1), "installed": m.group(2), "available": m.group(3),
                         "update": "update" in m.group(4).lower()})
    return rows


def parse_ps(text: str) -> List[Dict[str, Any]]:
    text = text.strip()
    if not text or not text.startswith("["):
        return []          # "No models are currently loaded." is a valid, empty answer
    return [{"identifier": m.get("identifier") or m.get("modelKey"), "model_key": m.get("modelKey"),
             "size_gb": round((m.get("sizeBytes") or 0) / 1024 ** 3, 1), "context": m.get("contextLength")}
            for m in json.loads(text)]


def status(cfg: Dict[str, Any], host: str, run: Callable = subprocess.run) -> Dict[str, Any]:
    """Everything readable about a host's LM Studio. A part that cannot be read says why."""
    out: Dict[str, Any] = {"host": host, "read_at": datetime.now().isoformat(timespec="seconds")}
    def part(key, fn):
        try:
            out[key] = fn()
        except LmAdminError as exc:
            out[key] = {"unreadable": str(exc)}
    part("version", lambda: [l.strip() for l in _ok(run_lms(cfg, host, ["version"], run=run), "version", host).splitlines()
                             if re.search(r"(?i)commit|version|\d+\.\d+\.\d+", l)][:3])
    part("server", lambda: _ok(run_lms(cfg, host, ["server", "status"], run=run), "server status", host).strip())
    part("models", lambda: parse_ps(_ok(run_lms(cfg, host, ["ps", "--json"], run=run), "ps", host)))
    part("engines", lambda: parse_engines(_ok(run_lms(cfg, host, ["runtime", "ls"], run=run), "runtime ls", host)))
    part("survey", lambda: _ok(run_lms(cfg, host, ["runtime", "survey"], run=run), "runtime survey", host).strip().splitlines()[:8])
    ledger_append("status", host)
    return out


def check_updates(cfg: Dict[str, Any], host: str, run: Callable = subprocess.run) -> Dict[str, Any]:
    res = run_lms(cfg, host, ["runtime", "get", "--list", cfg.get("engine_query", "llama.cpp")], run=run)
    text = _ok(res, "runtime get --list", host)
    rows = parse_updates(text)
    if not rows:
        raise LmAdminError(f"{host}: the update list could not be read: {text.strip()[:200]!r}")
    ledger_append("check_updates", host, updates=[r for r in rows if r["update"]])
    return {"host": host, "engines": rows, "updates_available": [r for r in rows if r["update"]]}


def _selected(engines: List[Dict[str, Any]]) -> List[str]:
    return [e["alias"] for e in engines if e["selected"]]


def _engines(cfg, host, run) -> List[Dict[str, Any]]:
    rows = parse_engines(_ok(run_lms(cfg, host, ["runtime", "ls"], run=run), "runtime ls", host))
    if not rows:
        raise LmAdminError(f"{host}: no engines could be read from `lms runtime ls`")
    return rows


def _chat(cfg, host, body: Dict[str, Any], timeout: int) -> Dict[str, Any]:
    h = _host(cfg, host)
    key = os.environ.get(h["key_var"], "")
    if not key:
        raise LmAdminError(f"{host}: the api key variable {h['key_var']} is not set")
    req = urllib.request.Request(h["api_base"].rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LmAdminError(f"{host}: the chat request failed: {exc}") from exc


def smoke_test(cfg: Dict[str, Any], host: str, run: Callable = subprocess.run,
               chat: Optional[Callable] = None) -> Dict[str, Any]:
    """Load the configured small model under the CURRENTLY SELECTED engine, ask it one question and one tool call,
    unload it. Loading fresh is the point: a loaded model keeps running on the engine it started with."""
    h = _host(cfg, host)
    smoke = h.get("smoke") or {}
    if not smoke.get("model_key"):
        raise LmAdminError(f"{host}: no smoke model is configured (hosts.{host}.smoke.model_key); "
                           "an update cannot be verified without one")
    chat = chat or (lambda body: _chat(cfg, host, body, int(cfg.get("smoke_timeout_seconds", 240))))
    timeout = int(cfg.get("smoke_timeout_seconds", 240))
    result: Dict[str, Any] = {"host": host, "model": smoke["model_key"], "ok": False}
    loaded = False
    try:
        _ok(run_lms(cfg, host, ["load", smoke["model_key"], "--identifier", SMOKE_ID, "--yes",
                                "--context-length", str(smoke.get("context_length", 8192)), "--ttl", "600"],
                    timeout=timeout, run=run), "load of the smoke model", host)
        loaded = True
        t0 = time.time()
        r = chat({"model": SMOKE_ID, "max_tokens": 64, "temperature": 0,
                  "messages": [{"role": "user", "content": "Reply with the single word OK."}]})
        msg = (r.get("choices") or [{}])[0].get("message", {})
        result["chat"] = {"ok": bool(msg.get("content") or msg.get("reasoning_content")),
                          "seconds": round(time.time() - t0, 1), "usage": r.get("usage")}
        if smoke.get("require_tool_call", True):
            tools = [{"type": "function", "function": {"name": "get_time", "description": "Return the current time.",
                                                       "parameters": {"type": "object", "properties": {}}}}]
            r2 = chat({"model": SMOKE_ID, "max_tokens": 256, "temperature": 0, "tools": tools,
                       "messages": [{"role": "user", "content": "What time is it? Use the tool."}]})
            calls = ((r2.get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []
            result["tool_call"] = {"ok": bool(calls) and calls[0]["function"]["name"] == "get_time"}
        result["ok"] = result["chat"]["ok"] and result.get("tool_call", {"ok": True})["ok"]
    finally:
        if loaded:
            try:
                run_lms(cfg, host, ["unload", SMOKE_ID], run=run)
            except LmAdminError as exc:
                result["unload_error"] = str(exc)
    ledger_append("smoke_test", host, **{k: v for k, v in result.items() if k != "host"})
    return result


def _ver(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", v))


def plan_engine_update(cfg, host, run=subprocess.run) -> Dict[str, Any]:
    """Read-only: what is selected, and which newer build of that engine family exists (installed or downloadable)."""
    upd = check_updates(cfg, host, run)
    eng = _engines(cfg, host, run)
    will_select, needs_install = [], []
    for sel in (e for e in eng if e["selected"]):
        installed = [e["version"] for e in eng if e["name"] == sel["name"]]
        avail = [u["available"] for u in upd["engines"] if u["name"] == sel["name"]]
        target = max(installed + avail, key=_ver)
        if _ver(target) > _ver(sel["version"]):
            will_select.append(f"{sel['name']}@{target}")
            if target not in installed:
                needs_install.append(sel["name"])
    return {"host": host, "selected": _selected(eng), "updates_available": upd["updates_available"],
            "will_select": will_select, "needs_install": needs_install}


def apply_engine_update(cfg, host, run=subprocess.run, chat=None) -> Dict[str, Any]:
    """Install the available engine updates, select the new build of the engine in use, verify with a fresh
    load, and restore the previous selection if verification fails. Loaded models are left untouched."""
    plan = plan_engine_update(cfg, host, run)
    if not plan["will_select"]:
        ledger_append("apply_skipped", host, reason="nothing to update for the selected engine")
        return {"host": host, "changed": False, "reason": "the selected engine is already the newest", **plan}
    before = _engines(cfg, host, run)
    prev = _selected(before)
    state = Path(get_memory_subpath("lmstudio_admin")) / f"{host}_last_change.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "previous_selected": prev}))
    ledger_append("apply_start", host, previous=prev, will_select=plan["will_select"])
    for family in plan["needs_install"]:     # only the engine family in use; the other families are not downloaded
        _ok(run_lms(cfg, host, ["runtime", "update", family, "--yes"],
                    timeout=int(cfg.get("update_timeout_seconds", 1800)), run=run), f"runtime update {family}", host)
    for alias in plan["will_select"]:
        # LM Studio registers a finished install a moment after `runtime update` returns (seen live: 2.91.0 was on
        # disk seconds after the first, too-early read said it was absent). Wait for it, within a limit.
        deadline = time.time() + float(cfg.get("install_settle_seconds", 60))
        while True:
            after = _engines(cfg, host, run)
            if any(e["alias"] == alias for e in after):
                break
            if time.time() >= deadline:
                return _revert(cfg, host, prev, run, f"{alias} is not installed after the update")
            time.sleep(float(cfg.get("install_poll_seconds", 3)))
        _ok(run_lms(cfg, host, ["runtime", "select", alias], run=run), f"select {alias}", host)
    now = _selected(_engines(cfg, host, run))
    missing = [a for a in plan["will_select"] if a not in now]
    if missing:
        return _revert(cfg, host, prev, run, f"selection did not take effect for {missing}")
    try:
        smoke = smoke_test(cfg, host, run, chat)
    except LmAdminError as exc:
        return _revert(cfg, host, prev, run, f"verification could not run: {exc}")
    if not smoke["ok"]:
        return _revert(cfg, host, prev, run, f"verification failed: {json.dumps(smoke, default=str)[:300]}")
    ledger_append("apply_done", host, selected=now, smoke=smoke)
    return {"host": host, "changed": True, "previous": prev, "selected": now, "smoke": smoke,
            "note": "Loaded models still run on the old engine; reload them to use the new one."}


def _revert(cfg, host, prev: List[str], run, reason: str) -> Dict[str, Any]:
    ledger_append("apply_failed", host, reason=reason, restoring=prev)
    for alias in prev:
        _ok(run_lms(cfg, host, ["runtime", "select", alias], run=run), f"restore {alias}", host)
    restored = _selected(_engines(cfg, host, run))
    ok = sorted(restored) == sorted(prev)
    ledger_append("apply_restored", host, restored=restored, ok=ok)
    raise LmAdminError(f"{host}: update reverted ({'previous selection restored' if ok else 'RESTORE DID NOT MATCH: '}"
                       f"{restored}): {reason}")


def rollback(cfg, host, run=subprocess.run, chat=None) -> Dict[str, Any]:
    state = Path(get_memory_subpath("lmstudio_admin")) / f"{host}_last_change.json"
    if not state.exists():
        raise LmAdminError(f"{host}: there is no recorded change to roll back")
    prev = json.loads(state.read_text())["previous_selected"]
    for alias in prev:
        _ok(run_lms(cfg, host, ["runtime", "select", alias], run=run), f"select {alias}", host)
    now = _selected(_engines(cfg, host, run))
    if sorted(now) != sorted(prev):
        raise LmAdminError(f"{host}: rollback did not restore {prev}; selected now: {now}")
    smoke = smoke_test(cfg, host, run, chat)
    ledger_append("rollback", host, restored=now, smoke=smoke)
    if not smoke["ok"]:
        raise LmAdminError(f"{host}: rolled back to {now} but the smoke test failed: {json.dumps(smoke, default=str)[:300]}")
    return {"host": host, "restored": now, "smoke": smoke}
