"""Intake: the owner's requests, screened before anyone plans, approved before anyone executes.

The front-desk assistant (Anna) never creates runnable work. She files a *request*; code in this module
screens it (secrets, injection, rate, a risk level), a planner assistant turns it into a *plan*, the owner
approves the plan, and each step then runs as a task that carries an immutable permission ceiling.

Everything here is code, not prompt: a persuaded or injected model cannot widen a level, skip an approval or
approve its own plan. Every decision is appended to `~/.memory/intake/ledger.jsonl`.

Levels
  L0  read-only            L1  drafts and own notes
  L2  code, config, scheduled jobs (one owner approval)
  L3  shell, credentials, spend, anything outward-facing or irreversible (owner approval + a second explicit yes)

Config: `config/intake.json` (defaults) overridden by `~/.memory/config/intake.json`.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config.config_loader import load_layered_json_config
from app.config.paths import get_memory_subpath

logger = logging.getLogger(__name__)

LEVELS = ("L0", "L1", "L2", "L3")
_DANGER_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
OPEN_STATUSES = ("screened", "planning", "plan_ready", "awaiting_approval", "awaiting_confirm", "approved", "executing")
TERMINAL_STATUSES = ("done", "failed", "rejected", "refused", "cancelled")


class IntakeConfigError(Exception):
    """The intake configuration is unusable. Nothing runs until it is fixed."""


class PlanError(Exception):
    """The planner's answer is not a valid plan. The reason is reported to the owner as is."""


def level_rank(level: str) -> int:
    if level not in LEVELS:
        raise ValueError(f"unknown level {level!r}")
    return LEVELS.index(level)


def max_level(levels: List[str]) -> str:
    return LEVELS[max((level_rank(l) for l in levels), default=0)]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config() -> Dict[str, Any]:
    repo_default = str(Path(__file__).resolve().parents[2] / "config" / "intake.json")
    cfg = load_layered_json_config(repo_default, get_memory_subpath("config"))  # resolved now, so MEMORY_PATH is honoured
    for key in ("planner_role", "executable_roles", "planning", "step", "level_patterns", "ceilings",
                "max_request_chars", "max_open_requests", "max_plan_steps", "front_desk_roles"):
        if key not in cfg:
            raise IntakeConfigError(f"intake config is missing {key!r}")
    planning = cfg["planning"]
    tiers = planning.get("tier_preference") or []
    if not tiers:
        raise IntakeConfigError("planning.tier_preference must name at least one tier")
    if "paid" in tiers and not float(planning.get("spend_cap_usd") or 0) > 0:
        raise IntakeConfigError("planning uses the 'paid' tier but planning.spend_cap_usd is 0; "
                                "raise the cap on purpose or remove 'paid'")
    if cfg["planner_role"] in cfg["executable_roles"]:
        raise IntakeConfigError("the planner must not be an executable role: planners plan, they do not execute")
    for lv in LEVELS:
        if lv not in cfg["ceilings"]:
            raise IntakeConfigError(f"ceilings has no entry for {lv}")
    stray = [t for t in planning.get("tools", []) if t not in cfg["ceilings"]["L0"].get("allowed_tools", [])]
    if stray:
        raise IntakeConfigError(f"planning.tools {stray} are not in the L0 allowlist; planning is read-only")
    return cfg


def ceiling_rules(level: str, cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = cfg or load_config()
    level_rank(level)
    return cfg["ceilings"][level]


def check_against_ceiling(level: str, tool_name: str, tool_def: Optional[Dict[str, Any]],
                          cfg: Optional[Dict[str, Any]] = None) -> str:
    """'' when the tool is within the ceiling, otherwise the reason it is not. Unknown tools are not guessed."""
    rules = ceiling_rules(level, cfg)
    if "allowed_tools" in rules and tool_name not in rules["allowed_tools"]:
        return f"tool {tool_name!r} is not on the {level} allowlist (only read-only tools run at {level})"
    if tool_def is None:
        return f"tool {tool_name!r} has no catalog entry, so its risk is unknown and the {level} ceiling does not allow it"
    danger = str(tool_def.get("danger_level", "")).lower()
    if danger not in _DANGER_RANK:
        return f"tool {tool_name!r} has an unknown danger level {danger!r}"
    if _DANGER_RANK[danger] > _DANGER_RANK[rules["max_danger"]]:
        return f"tool {tool_name!r} is danger={danger}, above the {level} ceiling ({rules['max_danger']})"
    if tool_name in rules.get("blocked_tools", []):
        return f"tool {tool_name!r} is not allowed under the {level} ceiling"
    if tool_def.get("category") in rules.get("blocked_categories", []):
        return f"{tool_def.get('category')} tools are not allowed under the {level} ceiling"
    return ""


# ---------------------------------------------------------------------------
# Storage: request records and the append-only ledger
# ---------------------------------------------------------------------------

def intake_dir() -> Path:
    d = Path(get_memory_subpath("intake"))
    (d / "requests").mkdir(parents=True, exist_ok=True)
    return d


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def ledger_append(event: str, request_id: str = "", **fields: Any) -> None:
    """One line per decision. A failure to write is an error for the caller: no unrecorded decisions."""
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "event": event, "request_id": request_id, **fields}
    with open(intake_dir() / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def ledger_read(since: Optional[datetime] = None) -> List[Dict[str, Any]]:
    path = intake_dir() / "ledger.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if since is not None:
        rows = [r for r in rows if datetime.fromisoformat(r["ts"]) >= since]
    return rows


def save_request(req: Dict[str, Any]) -> None:
    req["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_write(intake_dir() / "requests" / f"{req['id']}.json", json.dumps(req, ensure_ascii=False, indent=2))


def load_request(request_id: str) -> Optional[Dict[str, Any]]:
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", request_id or ""):
        return None
    path = intake_dir() / "requests" / f"{request_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def list_requests(statuses: Optional[tuple] = None) -> List[Dict[str, Any]]:
    out = []
    for p in sorted((intake_dir() / "requests").glob("*.json")):
        req = json.loads(p.read_text(encoding="utf-8"))
        if statuses is None or req.get("status") in statuses:
            out.append(req)
    return out


def new_request_id() -> str:
    return f"req_{datetime.now().strftime('%m%d_%H%M%S')}_{secrets.token_hex(2)}"


# ---------------------------------------------------------------------------
# Screening
# ---------------------------------------------------------------------------

@dataclass
class Screening:
    accepted: bool
    level: str = "L1"
    tainted: bool = False
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"accepted": self.accepted, "level": self.level, "tainted": self.tainted, "reasons": self.reasons}


_NEGATION = re.compile(r"\b(?:do not|don'?t|must not|never|cannot|can'?t|nothing|no|not|without|avoid)\b[^.;,\n:]*", re.IGNORECASE)


def _without_negations(text: str) -> str:
    """Drop the clauses that only say what NOT to do ("no shell commands", "do not fix them"), so a step is not rated
    by the things it promises to avoid. A clause after a comma or semicolon stays and still counts. A misjudgement
    here only affects how soon the owner is asked: execution is bounded by the permission ceiling of the rated level."""
    return _NEGATION.sub(" ", text)


def estimate_level(text: str, cfg: Optional[Dict[str, Any]] = None) -> tuple:
    """Highest level whose pattern matches (conservative); L1 when none does. Returns (level, matched words)."""
    cfg = cfg or load_config()
    low = _without_negations(text or "").lower()
    for lv in ("L3", "L2", "L1"):
        hits = []
        for pat in cfg["level_patterns"].get(lv, []):
            hits += [m.group(0) for m in re.finditer(pat, low)]
        if hits:
            return lv, sorted(set(hits))[:6]
    return "L1", []


# Shapes of secrets the shared PII scanner does not catch (it stops at the second underscore, ignores GitHub/Slack tokens).
_EXTRA_SECRETS = [re.compile(p) for p in (
    r"\b(?:sk|pk|ghp|gho|ghs|xox[abp]|AIza)[-_][A-Za-z0-9_\-]{16,}",
    r"\b(?:api[_-]?key|secret|token|passwd|password)[_-][A-Za-z0-9_\-]{16,}",
    r"\b[A-Fa-f0-9]{40,}\b",
    r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
)]


def contains_secret(text: str) -> bool:
    from app.scheduler.security.pii_scanner import scan_text
    return "credentials" in scan_text(text).categories or any(p.search(text) for p in _EXTRA_SECRETS)


def screen(text: str, *, source: str, open_count: int, cfg: Optional[Dict[str, Any]] = None) -> Screening:
    """Deterministic screen of a request. Refusals carry the reason the owner needs to fix the request."""
    cfg = cfg or load_config()
    text = (text or "").strip()
    if cfg.get("paused"):
        return Screening(False, reasons=["intake is paused by the owner"])
    if len(text) < 15:
        return Screening(False, reasons=["the request is too short to plan"])
    if len(text) > int(cfg["max_request_chars"]):
        return Screening(False, reasons=[f"the request is longer than {cfg['max_request_chars']} characters; split it"])
    if open_count >= int(cfg["max_open_requests"]):
        return Screening(False, reasons=[f"{open_count} requests are already open; finish or reject one first"])
    if contains_secret(text):
        return Screening(False, reasons=["the request contains what looks like a credential; remove it, "
                                         "credentials never travel in requests"])
    tainted = source != "owner_words"
    reasons: List[str] = []
    low = text.lower()
    for pat in cfg.get("injection_patterns", []):
        if re.search(pat, low):
            tainted = True
            reasons.append("contains instruction-like phrasing, so it is treated as untrusted")
            break
    if tainted and source != "owner_words":
        reasons.append("derived from web or document content, so every plan needs the owner's approval")
    level, words = estimate_level(text, cfg)
    if words:
        reasons.append(f"risk {level} because of: {', '.join(words)}")
    return Screening(True, level, tainted, reasons)


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

_STEP_ID = re.compile(r"[a-z0-9_]{1,12}")


def plan_hash(plan: Dict[str, Any]) -> str:
    canon = json.dumps({"summary": plan["summary"], "steps": plan["steps"]}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def validate_plan(raw: Any, cfg: Dict[str, Any], role_exists) -> Dict[str, Any]:
    """Check a plan submitted by the planner (summary + steps). A bad plan is a PlanError with the reason, which the
    planner receives and can fix; nothing is repaired or guessed here."""
    from app.scheduler.spec_qualifier import classify_goal
    if not isinstance(raw, dict):
        raise PlanError("the plan must be an object with a summary and steps")
    summary = str(raw.get("summary") or "").strip()
    steps_in = raw.get("steps")
    if isinstance(steps_in, str):
        try:
            steps_in = json.loads(steps_in)
        except json.JSONDecodeError as exc:
            raise PlanError(f"steps is a string that is not valid JSON: {exc}") from exc
    if not summary or not isinstance(steps_in, list) or not steps_in:
        raise PlanError("a plan needs a summary and at least one step")
    if len(steps_in) > int(cfg["max_plan_steps"]):
        raise PlanError(f"a plan may have at most {cfg['max_plan_steps']} steps, this one has {len(steps_in)}")
    steps: List[Dict[str, Any]] = []
    seen: List[str] = []
    for i, s in enumerate(steps_in, 1):
        if not isinstance(s, dict):
            raise PlanError(f"step {i} is not an object")
        sid, role, goal = str(s.get("id") or ""), str(s.get("role_id") or ""), str(s.get("goal") or "").strip()
        if not _STEP_ID.fullmatch(sid) or sid in seen:
            raise PlanError(f"step {i} needs a unique id of 1-12 lowercase letters, digits or underscores")
        if role not in cfg["executable_roles"] or not role_exists(role):
            raise PlanError(f"step {sid}: role {role!r} cannot execute plan steps "
                            f"(allowed: {', '.join(cfg['executable_roles'])})")
        spec = classify_goal(goal)
        if not spec.passed:
            raise PlanError(f"step {sid}: the goal is not specific enough ({'; '.join(spec.missing)})")
        declared = str(s.get("level") or "")
        if declared not in LEVELS:
            raise PlanError(f"step {sid}: level must be one of {', '.join(LEVELS)}")
        deps = s.get("depends_on") or []
        if not isinstance(deps, list) or any(d not in seen for d in deps):
            raise PlanError(f"step {sid}: depends_on may only name earlier steps")
        estimated, _ = estimate_level(goal, cfg)
        steps.append({"id": sid, "role_id": role, "goal": goal, "declared_level": declared,
                      "level": max_level([declared, estimated]), "depends_on": deps})
        seen.append(sid)
    plan = {"summary": summary, "steps": steps, "level": max_level([s["level"] for s in steps])}
    plan["hash"] = plan_hash(plan)
    return plan


def needs_owner(req: Dict[str, Any], plan: Dict[str, Any]) -> bool:
    """L2+ plans and anything derived from untrusted content need the owner; L0/L1 from the owner's own words do not."""
    return level_rank(plan["level"]) >= 2 or bool(req.get("tainted"))


# ---------------------------------------------------------------------------
# Digest
# ---------------------------------------------------------------------------

def digest(days: int = 7) -> str:
    """Plain-text summary of intake activity for the owner's review."""
    rows = ledger_read(datetime.now() - timedelta(days=days))
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["event"]] = counts.get(r["event"], 0) + 1
    open_now = list_requests(OPEN_STATUSES)
    lines = [f"Intake, last {days} days: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "no activity")]
    if open_now:
        lines.append("Open now:")
        lines += [f"- {r['id']} [{r['status']}, {r.get('plan_level') or r.get('level')}] {r['text'][:70]}" for r in open_now]
    refused = [r for r in rows if r["event"] in ("refused", "rejected", "step_failed", "plan_invalid")]
    if refused:
        lines.append("Needs a look:")
        lines += [f"- {r['ts'][:16]} {r['event']} {r.get('request_id', '')}: {str(r.get('reason', ''))[:90]}" for r in refused[-8:]]
    return "\n".join(lines)
