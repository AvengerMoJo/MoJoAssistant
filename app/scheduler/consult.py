"""Recorded consults: one assistant asks another for a view, so small questions do not wait on the owner.

Rules, enforced here and not in a prompt:
  - the consulted assistant runs in InteractionMode.CONSULT: memory and knowledge search only, nothing it says changes anything
  - only the planner and the executable roles of the intake config can be consulted
  - every turn is recorded in full under roles/<asker>/consults/<id>.json (a copy under the consulted role's folder)
  - the consult ends with a Decision line; if the decision's text reads as L2 or L3 it is marked needs_owner and is
    never treated as settled
  - the owner reviews unreviewed consults in the next one-on-one (see RoleChatSession._consults_context)
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config.paths import get_memory_subpath
from app.scheduler import intake

MAX_TURNS = 6
_DECISION = re.compile(r"^\s*decision\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def consults_dir(role_id: str) -> Path:
    d = Path(get_memory_subpath("roles")) / role_id / "consults"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save(rec: Dict[str, Any]) -> None:
    text = json.dumps(rec, ensure_ascii=False, indent=2)
    for role in (rec["asker"], rec["target"]):
        (consults_dir(role) / f"{rec['id']}.json").write_text(text, encoding="utf-8")


def load_consult(asker: str, consult_id: str) -> Optional[Dict[str, Any]]:
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", consult_id or ""):
        return None
    p = consults_dir(asker) / f"{consult_id}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def unreviewed(asker: str, limit: int = 8) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(consults_dir(asker).glob("*.json"), reverse=True):
        rec = json.loads(p.read_text(encoding="utf-8"))
        if rec.get("asker") == asker and not rec.get("reviewed_at"):
            out.append(rec)
    return out[:limit]


def mark_reviewed(rec: Dict[str, Any]) -> None:
    rec["reviewed_at"] = datetime.now().isoformat(timespec="seconds")
    _save(rec)


async def run_consult(asker: str, target: str, question: str, consult_id: str, resource_manager: Any) -> Dict[str, Any]:
    from app.roles.role_manager import RoleManager
    from app.scheduler.interaction_mode import InteractionMode
    from app.scheduler.role_chat import RoleChatSession

    def fail(msg: str) -> Dict[str, Any]:
        return {"success": False, "error": msg}

    cfg = intake.load_config()
    question = (question or "").strip()
    if not question:
        return fail("question is required")
    consultable = [cfg["planner_role"], *cfg["executable_roles"]]
    if target == asker or target not in consultable or RoleManager().get(target) is None:
        return fail(f"cannot consult {target!r}; available: {', '.join(r for r in consultable if r != asker)}")
    rec = load_consult(asker, consult_id) if consult_id else None
    if consult_id and rec is None:
        return fail(f"no consult {consult_id!r}")
    if rec is not None and rec["target"] != target:
        return fail(f"consult {consult_id} is with {rec['target']}, not {target}")
    if rec is None:
        rec = {"id": f"consult_{datetime.now().strftime('%m%d_%H%M%S')}_{secrets.token_hex(2)}", "asker": asker,
               "target": target, "started_at": datetime.now().isoformat(timespec="seconds"), "turns": [],
               "decision": None, "needs_owner": False, "reviewed_at": None}
    if len(rec["turns"]) >= MAX_TURNS:
        return fail(f"a consult is at most {MAX_TURNS} turns; file a request or ask the owner")
    prompt = (f"{asker} (the owner's personal assistant) asks for your view so the owner can decide:\n{question}\n\n"
              "Answer in under 120 words. If you recommend a decision, finish with one line 'Decision: <what>'; "
              "if there is none, finish with 'Decision: NONE'. Nothing you say here changes anything.")
    session = RoleChatSession(role_id=target, session_id=f"consult_{rec['id']}", mode=InteractionMode.CONSULT)
    result = await session.exchange(message=prompt, resource_manager=resource_manager)
    if result.get("error"):
        return fail(f"{target} could not answer: {result['error']}")
    answer = (result.get("response") or "").strip()
    rec["turns"].append({"ts": datetime.now().isoformat(timespec="seconds"), "question": question, "answer": answer})
    found = _DECISION.findall(answer)
    decision = found[-1].strip() if found else ""
    if decision and decision.upper() != "NONE":
        level, _ = intake.estimate_level(decision, cfg)
        rec["decision"] = decision
        rec["decision_level"] = level
        rec["needs_owner"] = intake.level_rank(level) >= 2
    _save(rec)
    intake.ledger_append("consult", rec["id"], asker=asker, target=target, turns=len(rec["turns"]),
                         decision=rec["decision"], needs_owner=rec["needs_owner"])
    return {"success": True, "consult_id": rec["id"], "from": target, "answer": answer, "decision": rec["decision"],
            "needs_owner": rec["needs_owner"],
            "note": "recorded for the owner's one-on-one review" + ("; this decision changes something, so it is the owner's" if rec["needs_owner"] else "")}
