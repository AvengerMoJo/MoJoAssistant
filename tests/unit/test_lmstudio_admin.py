import json
from types import SimpleNamespace

import pytest

from app.scheduler import lmstudio_admin as lm

ENGINES_OLD = """LLM ENGINE                                         SELECTED    MODEL FORMAT
llama.cpp-linux-x86_64-amd-rocm-avx2@2.46.0                        GGUF
llama.cpp-linux-x86_64-vulkan-avx2@2.65.0             ✓            GGUF
"""
LIST_OUT = """NAME                                    LATEST LOCAL    AVAILABLE                    
llama.cpp-linux-x86_64-amd-rocm-avx2    2.46.0          2.91.0       update available
llama.cpp-linux-x86_64-vulkan-avx2      2.65.0          2.91.0       update available
"""
CFG = {"hosts": {"h": {"transport": "local", "lms": "/bin/lms", "api_base": "http://x/v1", "key_var": "K_T",
                       "smoke": {"model_key": "tiny", "require_tool_call": True}}},
       "engine_query": "llama.cpp", "command_timeout_seconds": 5, "update_timeout_seconds": 5, "smoke_timeout_seconds": 5,
       "install_settle_seconds": 0.3, "install_poll_seconds": 0.01}


@pytest.fixture(autouse=True)
def mem(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    monkeypatch.setenv("K_T", "test-key-value")
    return tmp_path


class Fake:
    """A scripted lms: tracks which vulkan build is installed/selected."""
    def __init__(self, fail_select=False):
        self.new_installed = False
        self.selected = "2.65.0"
        self.calls = []
        self.loaded = []
        self.fail_select = fail_select

    def engines(self):
        rows = ["llama.cpp-linux-x86_64-amd-rocm-avx2@2.46.0  GGUF"]
        vers = ["2.65.0"] + (["2.91.0"] if self.new_installed else [])
        for v in vers:
            rows.append(f"llama.cpp-linux-x86_64-vulkan-avx2@{v}  {'✓' if v == self.selected else ''}  GGUF")
        return "LLM ENGINE  SELECTED  MODEL FORMAT\n" + "\n".join(rows)

    def __call__(self, cmd, **kw):
        a = cmd[1:]
        self.calls.append(a)
        out, rc = "", 0
        if a[:2] == ["runtime", "ls"]:
            out = self.engines()
        elif a[:2] == ["runtime", "get"]:
            out = LIST_OUT if not self.new_installed else LIST_OUT.replace("2.65.0 ", "2.91.0 ")
        elif a[:2] == ["runtime", "update"]:
            self.new_installed = True
        elif a[:2] == ["runtime", "select"]:
            v = a[2].split("@")[1]
            if not (self.fail_select and v == "2.91.0"):
                self.selected = v
        elif a[0] == "load":
            self.loaded.append(a[1])
        elif a[0] == "unload":
            self.loaded.clear()
        elif a[:2] == ["ps", "--json"]:
            out = "[]"
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")


def good_chat(body):
    if body.get("tools"):
        return {"choices": [{"message": {"tool_calls": [{"function": {"name": "get_time"}}]}}]}
    return {"choices": [{"message": {"content": "OK"}}], "usage": {"total_tokens": 9}}


def test_parsers_read_real_cli_output():
    e = lm.parse_engines(ENGINES_OLD)
    assert [x["selected"] for x in e] == [False, True] and e[1]["version"] == "2.65.0"
    u = lm.parse_updates(LIST_OUT)
    assert len(u) == 2 and u[0]["available"] == "2.91.0" and u[0]["update"]
    assert lm.parse_ps("No models are currently loaded.") == [] and lm.parse_ps("[]") == []


def test_only_allowed_operations_and_safe_arguments_run():
    run = Fake()
    for bad in (["get", "some/model"], ["runtime", "remove", "x"], ["server", "start"], ["login"]):
        with pytest.raises(lm.LmAdminError, match="not an allowed"):
            lm.run_lms(CFG, "h", bad, run=run)
    with pytest.raises(lm.LmAdminError, match="characters"):
        lm.run_lms(CFG, "h", ["load", "x; rm -rf /"], run=run)
    assert run.calls == []
    with pytest.raises(lm.LmAdminError, match="unknown host"):
        lm.run_lms(CFG, "nope", ["ps"], run=run)


def test_check_updates_and_plan_are_read_only():
    run = Fake()
    plan = lm.plan_engine_update(CFG, "h", run)
    assert plan["will_select"] == ["llama.cpp-linux-x86_64-vulkan-avx2@2.91.0"]
    assert not any(c[:2] in (["runtime", "update"], ["runtime", "select"], ["load"]) for c in run.calls)


def test_apply_installs_selects_verifies_and_records(mem):
    run = Fake()
    res = lm.apply_engine_update(CFG, "h", run, chat=good_chat)
    assert res["changed"] and res["selected"] == ["llama.cpp-linux-x86_64-vulkan-avx2@2.91.0"]
    updates = [c for c in run.calls if c[:2] == ["runtime", "update"]]
    assert updates == [["runtime", "update", "llama.cpp-linux-x86_64-vulkan-avx2", "--yes"]]  # not the rocm/cpu families
    assert res["smoke"]["ok"] and run.loaded == []           # smoke model unloaded again
    ledger = [json.loads(l)["event"] for l in (mem / "lmstudio_admin" / "ledger.jsonl").read_text().splitlines()]
    assert "apply_start" in ledger and "apply_done" in ledger
    assert json.loads((mem / "lmstudio_admin" / "h_last_change.json").read_text())["previous_selected"] == \
        ["llama.cpp-linux-x86_64-vulkan-avx2@2.65.0"]


def test_failed_verification_restores_the_previous_engine(mem):
    run = Fake()
    bad = lambda body: {"choices": [{"message": {"content": ""}}]}
    with pytest.raises(lm.LmAdminError, match="reverted.*previous selection restored"):
        lm.apply_engine_update(CFG, "h", run, chat=bad)
    assert run.selected == "2.65.0"
    events = [json.loads(l)["event"] for l in (mem / "lmstudio_admin" / "ledger.jsonl").read_text().splitlines()]
    assert events[-2:] == ["apply_failed", "apply_restored"]


def test_a_selection_that_does_not_take_effect_is_reverted():
    run = Fake(fail_select=True)
    with pytest.raises(lm.LmAdminError, match="selection did not take effect"):
        lm.apply_engine_update(CFG, "h", run, chat=good_chat)
    assert run.selected == "2.65.0"


def test_missing_tool_call_fails_verification_and_missing_smoke_model_is_an_error():
    run = Fake()
    no_tool = lambda body: {"choices": [{"message": {"content": "OK"}}]}
    with pytest.raises(lm.LmAdminError, match="reverted"):
        lm.apply_engine_update(CFG, "h", run, chat=no_tool)
    cfg2 = json.loads(json.dumps(CFG)); cfg2["hosts"]["h"]["smoke"]["model_key"] = ""
    with pytest.raises(lm.LmAdminError, match="no smoke model"):
        lm.smoke_test(cfg2, "h", Fake(), chat=good_chat)


def test_nothing_to_update_changes_nothing():
    run = Fake(); run.new_installed = True; run.selected = "2.91.0"
    run_get = lambda cmd, **kw: SimpleNamespace(returncode=0, stderr="", stdout=(
        LIST_OUT.replace("2.65.0          2.91.0       update available", "2.91.0          2.91.0       up to date") if cmd[1:3] == ["runtime", "get"] else run(cmd, **kw).stdout))
    res = lm.apply_engine_update(CFG, "h", run_get, chat=good_chat)
    assert res["changed"] is False


def test_rollback_reselects_and_verifies(mem):
    run = Fake()
    lm.apply_engine_update(CFG, "h", run, chat=good_chat)
    res = lm.rollback(CFG, "h", run, chat=good_chat)
    assert res["restored"] == ["llama.cpp-linux-x86_64-vulkan-avx2@2.65.0"] and run.selected == "2.65.0"


def test_rollback_without_a_recorded_change_is_an_error():
    with pytest.raises(lm.LmAdminError, match="no recorded change"):
        lm.rollback(CFG, "h", Fake())


def test_missing_api_key_is_an_error(monkeypatch):
    monkeypatch.delenv("K_T")
    with pytest.raises(lm.LmAdminError, match="K_T is not set"):
        lm._chat(CFG, "h", {}, 1)


def test_default_config_loads_and_names_both_hosts():
    cfg = lm.load_config()
    assert {"local", "evo-x3"} <= set(cfg["hosts"])


def test_answers_that_lms_writes_to_stderr_are_read():
    run = lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=LIST_OUT)
    assert len(lm.check_updates(CFG, "h", run)["engines"]) == 2
    assert lm.parse_ps(lm._ok(lm.run_lms(CFG, "h", ["ps", "--json"], run=lambda c, **k: SimpleNamespace(
        returncode=0, stdout="", stderr="No models are currently loaded.")), "ps", "h")) == []


def test_a_build_that_registers_a_moment_late_is_waited_for_but_a_missing_one_reverts():
    class Late(Fake):
        def __init__(self, delay):
            super().__init__(); self.delay, self.ls_after_update = delay, 0
        def __call__(self, cmd, **kw):
            a = cmd[1:]
            if a[:2] == ["runtime", "ls"] and self.new_installed:
                self.ls_after_update += 1
                if self.ls_after_update <= self.delay:
                    shown, self.new_installed = self.engines(), True
                    self.new_installed = False; out = self.engines(); self.new_installed = True
                    return SimpleNamespace(returncode=0, stdout=out, stderr="")
            return super().__call__(cmd, **kw)
    assert lm.apply_engine_update(CFG, "h", Late(delay=3), chat=good_chat)["changed"]
    with pytest.raises(lm.LmAdminError, match="is not installed after the update"):
        lm.apply_engine_update(CFG, "h", Late(delay=10 ** 6), chat=good_chat)


def test_a_newer_build_that_is_installed_but_not_selected_is_selected_without_downloading():
    run = Fake(); run.new_installed = True          # 2.91.0 on disk, 2.65.0 still selected
    plan = lm.plan_engine_update(CFG, "h", run)
    assert plan["will_select"] == ["llama.cpp-linux-x86_64-vulkan-avx2@2.91.0"] and plan["needs_install"] == []
    res = lm.apply_engine_update(CFG, "h", run, chat=good_chat)
    assert res["changed"] and not [c for c in run.calls if c[:2] == ["runtime", "update"]]
