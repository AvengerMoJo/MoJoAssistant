"""resource_status must point at the credential manager when it is configured.

A first-time agent that only calls resource_status otherwise believes the pool snapshot is the whole
catalog. Pool-only installs must see no change, and no secret may ever appear in the hint.
"""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.scheduler import resource_manager_hint as rmh

SECRET = "SECRET-VALUE-MUST-NOT-LEAK"


class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/health"
        self.send_response(200 if ok else 404)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *a):
        pass


@pytest.fixture
def health_server():
    srv = HTTPServer(("127.0.0.1", 0), _Health)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _bootstrap(tmp_path, **kw):
    p = tmp_path / "ai_credential_manager_client.json"
    p.write_text(json.dumps({"mojoassistant_client": {"client_secret": SECRET}, **kw}))
    return p


def _run(path):
    return asyncio.run(rmh.resource_manager_hint(path=path, use_cache=False))


def test_no_bootstrap_means_no_hint(tmp_path):
    assert _run(tmp_path / "missing.json") is None


def test_healthy_service_gives_available_hint_without_secrets(tmp_path, health_server):
    p = _bootstrap(tmp_path, service_url_local=health_server, mcp_endpoint="https://keys.example/mcp")
    hint = _run(p)
    assert hint["available"] is True
    assert hint["service_url"] == health_server
    assert hint["mcp_endpoint"] == "https://keys.example/mcp"
    assert "authoritative" in hint["agent_note"]
    assert "local pool mirror" in hint["pool_role"]
    assert SECRET not in json.dumps(hint)


def test_configured_but_unreachable_warns(tmp_path):
    p = _bootstrap(tmp_path, service_url_local="http://127.0.0.1:9", service_url="http://127.0.0.1:9")
    hint = _run(p)
    assert hint["configured"] is True and hint["available"] is False
    assert "unreachable" in hint["warning"] and "pool-only" in hint["warning"]
    assert SECRET not in json.dumps(hint)


def test_falls_through_to_public_url_when_local_is_down(tmp_path, health_server):
    p = _bootstrap(tmp_path, service_url_local="http://127.0.0.1:9", service_url=health_server)
    assert _run(p)["service_url"] == health_server


@pytest.mark.asyncio
async def test_resource_status_response_carries_the_hint(tmp_path, health_server, monkeypatch):
    from app.mcp.core.tools import ToolRegistry

    p = _bootstrap(tmp_path, service_url_local=health_server)
    monkeypatch.setattr(rmh, "bootstrap_path", lambda: p)
    monkeypatch.setitem(rmh._cache, "at", 0.0)

    class _RM:
        def get_status(self): return {"r1": {"enabled": True}}
        def get_agentic_capable(self, rid): return None
        def selection_order(self): return []

    reg = ToolRegistry.__new__(ToolRegistry)
    reg._get_resource_manager = lambda: _RM()
    out = await ToolRegistry._execute_resource_pool_status(reg, {})
    assert out["resource_manager"]["available"] is True
    assert "local pool mirror" in out["pool_label"]
    assert SECRET not in json.dumps(out)

    monkeypatch.setattr(rmh, "bootstrap_path", lambda: tmp_path / "none.json")
    monkeypatch.setitem(rmh._cache, "at", 0.0)
    out = await ToolRegistry._execute_resource_pool_status(reg, {})
    assert "resource_manager" not in out and "pool_label" not in out
