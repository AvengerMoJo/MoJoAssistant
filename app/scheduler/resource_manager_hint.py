"""Tell first-time users and agents that a second, authoritative resource catalog exists.

MoJoAssistant's resource pool (resource_pool.json + ResourceManager) is what the scheduler routes
with today. When the standalone ai-credential-manager service is configured, its catalog is the
catalog of record (live probes, leases, `list_resources` MCP, GET /api/v1/resources). Without a
pointer, an agent that only calls `resource_status` believes the pool snapshot is the whole picture.

`resource_manager_hint()` reads ONLY the service addresses from the bootstrap file and checks
`GET /health`. It never reads or returns the client secret or any key. When no bootstrap file
exists it returns None, so pool-only installs see no change at all.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from app.config.paths import get_memory_subpath

HEALTH_TIMEOUT_SECONDS = 1.5
_CACHE_SECONDS = 30.0
_cache: Dict[str, Any] = {"at": 0.0, "path": None, "value": None}

POOL_LABEL = "local pool mirror (MoJoAssistant ResourceManager) -- what the scheduler routes with today"
AGENT_NOTE = (
    "For the authoritative live catalog and acquire leases, use the credential manager "
    "(list_resources MCP, or GET /api/v1/resources with a discover-scoped token), not only this pool snapshot."
)


def bootstrap_path() -> Path:
    return Path(get_memory_subpath("config", "ai_credential_manager_client.json"))


def _read_addresses(path: Path) -> Optional[Dict[str, Optional[str]]]:
    """Only the three address fields. Everything else in the file (client secrets) stays unread."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"service_url_local": None, "service_url": None, "mcp_endpoint": None}
    return {
        "service_url_local": data.get("service_url_local"),
        "service_url": data.get("service_url"),
        "mcp_endpoint": data.get("mcp_endpoint"),
    }


async def _healthy(base_url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT_SECONDS) as client:
            resp = await client.get(base_url.rstrip("/") + "/health")
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def resource_manager_hint(path: Optional[Path] = None, use_cache: bool = True) -> Optional[Dict[str, Any]]:
    """None when the credential manager is not configured; otherwise a small, secret-free dict."""
    path = path or bootstrap_path()
    now = time.monotonic()
    if use_cache and _cache["path"] == str(path) and now - _cache["at"] < _CACHE_SECONDS:
        return _cache["value"]

    addrs = _read_addresses(path)
    if addrs is None:
        value = None
    else:
        reachable_url = None
        for candidate in (addrs.get("service_url_local"), addrs.get("service_url")):
            if candidate and await _healthy(candidate):
                reachable_url = candidate
                break
        if reachable_url:
            value = {
                "configured": True,
                "available": True,
                "service_url": reachable_url,
                "mcp_endpoint": addrs.get("mcp_endpoint"),
                "catalog_of_record": "ai-credential-manager",
                "pool_role": POOL_LABEL,
                "how_to_list": "Call list_resources on the credential manager MCP, or GET /api/v1/resources (discover scope).",
                "agent_note": AGENT_NOTE,
            }
        else:
            value = {
                "configured": True,
                "available": False,
                "warning": (
                    "credential manager configured but unreachable; showing pool-only view; "
                    "keys for credential_engine resources may fail."
                ),
            }
    _cache.update(at=now, path=str(path), value=value)
    return value
