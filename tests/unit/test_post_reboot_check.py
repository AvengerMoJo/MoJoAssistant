"""The post-reboot checker must report failures explicitly and never hide a broken check."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("post_reboot_check", Path(__file__).resolve().parents[2] / "scripts" / "post_reboot_check.py")
prc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prc)


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(401 if self.path == "/auth" else 200)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        self.send_response(503)
        self.end_headers()

    def log_message(self, *a):
        pass


def _server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_http_expected_codes_and_unreachable():
    srv = _server()
    base = f"http://127.0.0.1:{srv.server_port}"
    assert prc.check_http({"url": base + "/"})[0] is True
    assert prc.check_http({"url": base + "/auth", "expect": [200, 401]})[0] is True
    ok, detail = prc.check_http({"url": base + "/auth"})
    assert ok is False and "401" in detail
    ok, detail = prc.check_http({"url": base + "/mcp", "json": {"a": 1}})
    assert ok is False and "503" in detail
    srv.shutdown()
    assert prc.check_http({"url": base + "/", "timeout": 2})[0] is False


def test_tcp_closed_port_fails():
    srv = _server()
    port = srv.server_port
    assert prc.check_tcp({"host": "127.0.0.1", "port": port})[0] is True
    srv.shutdown()
    srv.server_close()
    assert prc.check_tcp({"host": "127.0.0.1", "port": port, "timeout": 2})[0] is False


def test_automount_without_real_mount_is_a_failure(monkeypatch):
    monkeypatch.setattr(prc, "run", lambda cmd, timeout=15: (0, "/mnt/x autofs", ""))
    ok, detail = prc.check_mount({"path": "/mnt/x"})
    assert not ok and "automount" in detail
    monkeypatch.setattr(prc, "run", lambda cmd, timeout=15: (0, "/mnt/x autofs\n/mnt/x nfs4", ""))
    assert prc.check_mount({"path": "/mnt/x"})[0] is True


def test_unknown_type_and_broken_check_are_reported(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"checks": [{"name": "weird", "type": "nope"}, {"name": "boom", "type": "http"}]}))
    monkeypatch.setattr(prc, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr("sys.argv", ["x", "--config", str(cfg), "--json"])
    assert prc.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] == 2
    assert any("unknown check type" in r["detail"] for r in out["results"])
    assert any("check error" in r["detail"] for r in out["results"])


def test_notify_requires_enabled_ntfy_adapter(tmp_path, monkeypatch):
    import json
    import scripts.post_reboot_check as m
    cfg = tmp_path / "n.json"
    cfg.write_text(json.dumps({"adapters": {"0": {"type": "ntfy", "enabled": False, "endpoint": "http://x"}}}))
    monkeypatch.setattr(m, "NOTIFY_CONFIG", cfg)
    ok, detail = m.notify_failures([{"name": "a", "detail": "b"}], 1, "boot")
    assert not ok and "no enabled ntfy adapter" in detail
