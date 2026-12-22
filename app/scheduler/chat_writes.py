"""The two things a chat assistant may write, and nothing else.

  remember(note)           a short note in the assistant's own folder, searchable at once
  write_draft(name, text)  a NEW text file in <memory>/content/drafts/, never overwriting (v2, v3, ...)

Both refuse secrets, refuse credential-looking names, read back what they wrote, and append to the intake ledger.
An assistant has no other write access: anything that changes something else goes through a filed request.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from app.config.paths import get_memory_path
from app.scheduler import intake
from app.scheduler.chat_documents import DocumentAccessError, _denied_name

MAX_NOTE_CHARS = 600
MAX_DRAFT_CHARS = 200_000
_NAME = re.compile(r"[a-z0-9][a-z0-9_\-]{0,59}")


def _root() -> Path:
    return Path(get_memory_path()).resolve()


def _refuse_secrets(text: str, what: str) -> None:
    if intake.contains_secret(text):
        raise DocumentAccessError(f"the {what} contains what looks like a credential; credentials are never stored here")


def notes_dir(role_id: str) -> Path:
    return _root() / "roles" / role_id / "notes"


def remember_note(role_id: str, note: str, session_id: str = "") -> Dict[str, Any]:
    note = (note or "").strip()
    if not note:
        raise DocumentAccessError("note is empty")
    if len(note) > MAX_NOTE_CHARS:
        raise DocumentAccessError(f"a note is at most {MAX_NOTE_CHARS} characters; keep it to the fact itself")
    _refuse_secrets(note, "note")
    now = datetime.now()
    d = notes_dir(role_id)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{now.strftime('%Y-%m')}.jsonl"
    rec = {"ts": now.isoformat(timespec="seconds"), "note": note, "session_id": session_id, "source": "owner_told"}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])  # read back what was written
    if last != rec:
        raise DocumentAccessError("the note did not read back as written; it may not have been saved")
    intake.ledger_append("note_saved", "", role=role_id, chars=len(note))
    return {"saved": True, "note_count_this_month": len(path.read_text(encoding="utf-8").splitlines())}


def read_notes(role_id: str) -> List[Dict[str, Any]]:
    d = notes_dir(role_id)
    out: List[Dict[str, Any]] = []
    if d.is_dir():
        for p in sorted(d.glob("*.jsonl"), reverse=True):
            out += [json.loads(l) for l in reversed(p.read_text(encoding="utf-8").splitlines()) if l.strip()]
    return out


def write_draft(role_id: str, name: str, text: str) -> Dict[str, Any]:
    name = (name or "").strip().lower().removesuffix(".md").removesuffix(".txt")
    if not _NAME.fullmatch(name):
        raise DocumentAccessError("name must be 1-60 characters: lowercase letters, digits, - and _")
    reason = _denied_name(Path(name + ".md"))
    if reason:
        raise DocumentAccessError(f"refused: {reason}")
    if not (text or "").strip():
        raise DocumentAccessError("text is empty")
    if len(text) > MAX_DRAFT_CHARS:
        raise DocumentAccessError(f"a draft is at most {MAX_DRAFT_CHARS} characters")
    _refuse_secrets(text, "draft")
    drafts = _root() / "content" / "drafts"
    drafts.mkdir(parents=True, exist_ok=True)
    version, path = 1, drafts / f"{name}.md"
    while path.exists():
        version += 1
        path = drafts / f"{name}_v{version}.md"
    fd, tmp = tempfile.mkstemp(dir=str(drafts), prefix=".draft.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.link(tmp, path)  # fails if the name appeared meanwhile: never overwrites
    finally:
        os.unlink(tmp)
    if path.read_text(encoding="utf-8") != text:
        raise DocumentAccessError(f"{path.name} did not read back as written")
    intake.ledger_append("draft_written", "", role=role_id, path=str(path.relative_to(_root())), version=version)
    return {"saved": True, "path": str(path), "version": version, "chars": len(text)}
