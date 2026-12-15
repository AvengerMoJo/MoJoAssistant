"""Read-only document access for chat roles: find, read, and hand to dreaming for ingestion.

A chat role has no general file tool. These helpers give it just enough to read the owner's own documents,
inside folders the owner has allowed, and never anything that looks like a credential.

Readable places (relative to the memory root), from `~/.memory/config/role_chat.json` key
`readable_dirs`; default ["content", "research"]. Always readable: the role's own folder
(`roles/<role_id>/`) and text files directly in the memory root. Everything else, including `config/`
and other roles' folders, is refused with the reason.

No fallbacks: a path outside the allowed places, a binary file, or a credential-looking name raises
DocumentAccessError with the reason, so the role can tell the owner instead of guessing.
"""
from __future__ import annotations

import ipaddress
import json
import socket
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from app.config.paths import get_memory_path

TEXT_SUFFIXES = {".md", ".txt", ".json", ".csv", ".yaml", ".yml", ".html", ".htm", ".log", ".rst"}
DEFAULT_READABLE_DIRS = ["content", "research"]
DENY_DIR_PARTS = {"config", ".git", ".ssh", "sandboxes", "opencode-sandboxes"}
DENY_NAME_WORDS = ("credential", "secret", "password", "token", "private_key", "id_rsa", "id_ed25519")
DENY_SUFFIXES = {".key", ".pem", ".p8", ".p12", ".pfx", ".env"}
MAX_FILE_BYTES = 2_000_000
DEFAULT_READ_CHARS = 20_000
MAX_READ_CHARS = 60_000


class DocumentAccessError(Exception):
    """The document cannot be read for a stated reason."""


def _memory_root() -> Path:
    return Path(get_memory_path()).resolve()


def _readable_dirs() -> List[str]:
    cfg = _memory_root() / "config" / "role_chat.json"
    if cfg.exists():
        dirs = json.loads(cfg.read_text(encoding="utf-8")).get("readable_dirs")
        if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
            raise DocumentAccessError(f"{cfg}: readable_dirs must be a list of folder names")
        return dirs
    return list(DEFAULT_READABLE_DIRS)


def _roots(role_id: str) -> List[Path]:
    root = _memory_root()
    return [(root / d).resolve() for d in _readable_dirs()] + [(root / "roles" / role_id).resolve()]


def _denied_name(path: Path) -> str:
    low = path.name.lower()
    if low.startswith(".env") or path.suffix.lower() in DENY_SUFFIXES:
        return "credential or environment file"
    if any(w in low for w in DENY_NAME_WORDS):
        return "name looks like a credential"
    return ""


def resolve_readable(role_id: str, path: str) -> Path:
    """Resolve `path` (absolute, ~, or relative to the memory root) and check it may be read."""
    if not path or not path.strip():
        raise DocumentAccessError("path is required")
    root = _memory_root()
    p = Path(path.strip()).expanduser()
    p = (p if p.is_absolute() else root / p).resolve()  # resolve() follows symlinks
    if not p.is_file():
        raise DocumentAccessError(f"not a file: {p}")
    try:
        rel = p.relative_to(root)
    except ValueError:
        raise DocumentAccessError("outside the memory folder; only owner-allowed folders can be read")
    if set(rel.parts) & DENY_DIR_PARTS:
        raise DocumentAccessError(f"{rel.parts[0]!r} is not readable from chat")
    reason = _denied_name(p)
    if reason:
        raise DocumentAccessError(f"refused: {reason}")
    if p.suffix.lower() not in TEXT_SUFFIXES:
        raise DocumentAccessError(f"unsupported file type {p.suffix or '(none)'}; readable: {sorted(TEXT_SUFFIXES)}")
    if len(rel.parts) == 1:  # a text file directly in the memory root
        return p
    if not any(p.is_relative_to(r) for r in _roots(role_id)):
        raise DocumentAccessError(
            f"{rel.parts[0]!r} is not in the readable folders {_readable_dirs()} or this role's own folder")
    return p


def read_text(role_id: str, path: str) -> str:
    p = resolve_readable(role_id, path)
    if p.stat().st_size > MAX_FILE_BYTES:
        raise DocumentAccessError(f"file is larger than {MAX_FILE_BYTES // 1000} KB")
    return p.read_text(encoding="utf-8", errors="replace")


def read_document(role_id: str, path: str, offset: int = 0, max_chars: int = DEFAULT_READ_CHARS) -> Dict[str, Any]:
    text = read_text(role_id, path)
    offset = max(int(offset or 0), 0)
    max_chars = min(max(int(max_chars or DEFAULT_READ_CHARS), 1), MAX_READ_CHARS)
    chunk = text[offset: offset + max_chars]
    end = offset + len(chunk)
    return {
        "path": str(resolve_readable(role_id, path)), "total_chars": len(text), "offset": offset,
        "content": chunk, "truncated": end < len(text), "next_offset": end if end < len(text) else None,
    }


def list_documents(role_id: str, query: str = "", limit: int = 30) -> List[Dict[str, Any]]:
    """Readable files whose path contains every word of `query`, newest first."""
    root = _memory_root()
    words = [w for w in (query or "").lower().split() if w]
    found = []
    candidates = [p for p in root.glob("*") if p.is_file()]
    for r in _roots(role_id):
        if r.is_dir():
            candidates += [p for p in r.rglob("*") if p.is_file()]
    for p in set(candidates):
        rel = str(p.relative_to(root))
        if words and not all(w in rel.lower() for w in words):
            continue
        try:
            resolve_readable(role_id, str(p))
        except DocumentAccessError:
            continue
        st = p.stat()
        found.append((st.st_mtime, {"path": rel, "bytes": st.st_size,
                                    "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")}))
    found.sort(key=lambda t: t[0], reverse=True)
    return [f for _, f in found[: min(int(limit or 30), 100)]]


def check_public_url(url: str) -> str:
    """Return the url if it is http(s) to a public host; raise otherwise.

    Chat is reachable from Telegram and reads web text, so a page must not be able to steer a fetch at this
    machine or the home network (loopback, private, link-local addresses).
    """
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise DocumentAccessError("only http(s) URLs with a host can be fetched")
    try:
        addrs = {ai[4][0] for ai in socket.getaddrinfo(u.hostname, u.port or 443)}
    except socket.gaierror as e:
        raise DocumentAccessError(f"cannot resolve {u.hostname}: {e}")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise DocumentAccessError(f"{u.hostname} resolves to a non-public address; refused")
    return url.strip()
