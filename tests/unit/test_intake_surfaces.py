"""The surfaces around intake: gate ceiling, chat writes, consults, hub approvals and buttons, note and CJK search."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.scheduler import chat_writes, consult, intake
from app.scheduler.chat_documents import DocumentAccessError
from app.scheduler.interaction_mode import InteractionMode
from app.scheduler.role_chat import RoleChatSession, _query_terms
from app.scheduler.security_gate import Decision, SecurityGate


@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    return tmp_path


def run(c):
    return asyncio.run(c)


# --- SecurityGate ceiling ----------------------------------------------------------------------------------------
READ = {"category": "knowledge", "danger_level": "low"}
WRITE = {"category": "file", "danger_level": "medium"}
SHELL = {"category": "exec", "danger_level": "high"}


def test_the_gate_enforces_the_approved_ceiling_and_never_loosens_it(mem):
    gate = SecurityGate()
    gate.set_ceiling("t", "L1")
    assert gate.check("t", "memory_search", READ, {"query": "x"}).allowed
    assert gate.check("t", "web_fetch_medium", {"category": "web", "danger_level": "medium"}, {}).allowed  # within L1
    above = gate.check("t", "dispatch_subtask", {"category": "orchestration", "danger_level": "medium"}, {})
    assert above.rule_source == "ceiling"  # named in L1's blocked_tools
    blocked = gate.check("t", "bash_exec", SHELL, {"command": "ls"})
    assert blocked.decision == Decision.HARD_STOP and blocked.rule_source == "ceiling"
    gate.set_ceiling("t", "L3")  # asking for more later changes nothing
    assert gate.check("t", "bash_exec", SHELL, {"command": "ls"}).rule_source == "ceiling"
    assert gate.check("untouched", "memory_search", READ, {"query": "x"}).allowed  # tasks without a ceiling behave as before
    with pytest.raises(ValueError):
        gate.set_ceiling("t2", "L9")


def test_a_dispatched_subtask_inherits_the_parents_ceiling(mem):
    from app.scheduler.capability_registry import CapabilityRegistry
    from app.scheduler.exec_context import cv_task_id, cv_dispatch_depth, cv_role_id

    added = []

    class Sched:
        def get_task(self, tid):
            return SimpleNamespace(config={"permission_ceiling": "L1"}) if tid == "parent" else None
        def add_task(self, task):
            added.append(task)
            return False  # stop after the task is built; the poll loop is not under test

    reg = CapabilityRegistry()
    reg._scheduler = Sched()
    cv_task_id.set("parent"); cv_dispatch_depth.set(0); cv_role_id.set("")
    goal = "Do it. Done when: it exists. Out of scope: nothing else. Verify by: reading it back."
    run(reg._dispatch_subtask({"role_id": "felix", "goal": goal}))
    assert added and added[0].config["permission_ceiling"] == "L1"


# --- chat writes -------------------------------------------------------------------------------------------------
def test_remember_saves_reads_back_and_is_found_at_once(mem):
    assert chat_writes.remember_note("anna", "Alex prefers the card in English first", "s1")["saved"]
    s = RoleChatSession("anna", session_id="t_note")
    found = s._search_knowledge("card English preference")
    assert found and found[0]["type"] == "note" and "English first" in found[0]["content"]


@pytest.mark.parametrize("note", ["", "x" * 700, "the key is sk-abcdefghijklmnopqrstuvwxyz0123"])  # secret-scan: allow (deliberate fake)
def test_remember_refuses_empty_long_and_secret_notes(mem, note):
    with pytest.raises(DocumentAccessError):
        chat_writes.remember_note("anna", note)


def test_write_draft_never_overwrites_and_versions_the_name(mem):
    a = chat_writes.write_draft("anna", "Christmas_Card", "first text")
    b = chat_writes.write_draft("anna", "christmas_card", "second text")
    assert a["version"] == 1 and b["version"] == 2 and b["path"].endswith("christmas_card_v2.md")
    assert open(a["path"]).read() == "first text" and open(b["path"]).read() == "second text"
    assert a["path"].startswith(str(mem / "content" / "drafts"))


@pytest.mark.parametrize("name,text", [("../etc/passwd", "x"), ("my_password_file", "x"), ("ok", ""),
                                       ("ok", "token ghp_abcdefghijklmnopqrstuvwxyz0123456789")])  # secret-scan: allow (deliberate fake)
def test_write_draft_refuses_bad_names_empty_and_secret_text(mem, name, text):
    with pytest.raises(DocumentAccessError):
        chat_writes.write_draft("anna", name, text)


# --- search: Chinese terms ---------------------------------------------------------------------------------------
def test_chinese_queries_become_character_pairs_and_match_chinese_notes(mem):
    assert _query_terms("聖誕卡") == ["聖誕", "誕卡"]
    chat_writes.remember_note("anna", "Alex 喜歡聖誕卡用中文寫", "s")
    found = RoleChatSession("anna", session_id="t_zh")._search_knowledge("聖誕卡")
    assert found and "聖誕卡" in found[0]["content"]


# --- consults ----------------------------------------------------------------------------------------------------
class FakeConsultSession:
    answers = []
    def __init__(self, role_id, session_id, mode):
        assert mode == InteractionMode.CONSULT
    async def exchange(self, message, resource_manager=None):
        return {"response": FakeConsultSession.answers.pop(0)}


def consult_with(mem, question, answer, consult_id=""):
    FakeConsultSession.answers = [answer]
    with patch("app.scheduler.role_chat.RoleChatSession", FakeConsultSession), \
         patch("app.roles.role_manager.RoleManager") as rm:
        rm.return_value.get.return_value = {"id": "paul"}
        return run(consult.run_consult("anna", "paul", question, consult_id, object()))


def test_a_consult_is_recorded_in_full_and_reviewed_once_in_the_one_on_one(mem):
    out = consult_with(mem, "English first or both languages for the card?", "Both reads better.\nDecision: write English first, Chinese after")
    assert out["success"] and out["decision"].startswith("write English") and not out["needs_owner"]
    for role in ("anna", "paul"):
        assert (mem / "roles" / role / "consults" / f"{out['consult_id']}.json").exists()
    chat = RoleChatSession("anna", session_id="t_121", mode=InteractionMode.OWNER_ONE_ON_ONE)
    ctx = chat._consults_context()
    assert out["consult_id"] not in ctx and "English first or both" in ctx and "Both reads better" in ctx
    assert chat._consults_context() == ""  # shown once


def test_a_consult_decision_that_changes_something_is_marked_for_the_owner(mem):
    out = consult_with(mem, "Should we restart the service tonight?", "Yes.\nDecision: restart the service and update the config")
    assert out["needs_owner"] and "owner's" in out["note"]


def test_consult_limits_who_and_how_long(mem):
    with patch("app.roles.role_manager.RoleManager") as rm:
        rm.return_value.get.return_value = {"id": "x"}
        assert "cannot consult" in run(consult.run_consult("anna", "ahman", "hello there", "", object()))["error"]
        assert "cannot consult" in run(consult.run_consult("anna", "anna", "hello there", "", object()))["error"]
    out = consult_with(mem, "first?", "ok\nDecision: NONE")
    assert out["decision"] is None
    rec = consult.load_consult("anna", out["consult_id"])
    rec["turns"] += [rec["turns"][0]] * 5
    consult._save(rec)
    assert "at most" in consult_with(mem, "again?", "x", out["consult_id"])["error"]


# --- hub: approvals decided in code, buttons --------------------------------------------------------------------
class StubIntake:
    def __init__(self): self.calls = []
    async def approve(self, rid): self.calls.append(("approve", rid)); return "Approved. Starting."
    async def confirm(self, rid): self.calls.append(("confirm", rid)); return "Confirmed. Starting."
    async def reject(self, rid): self.calls.append(("reject", rid)); return "rejected"
    def requests_text(self): return "req_1 [awaiting_approval] fix it"
    def plan_view(self, rid): return f"plan {rid}"
    def set_paused(self, p): return "paused" if p else "resumed"
    async def reconcile(self): pass


def hub_with_intake(mem):
    from app.mcp.adapters.telegram_hub import TelegramHub
    calls = []

    async def ex(agent, sid, text):
        calls.append(text)
        return {"response": "assistant heard it"}
    hub = TelegramHub("tok", "42", {"default_agent": "anna"}, mem / "state.json", ex, lambda r: True, lambda: ["anna"],
                      intake=StubIntake())
    api = []

    async def fake_api(method, payload, timeout=10):
        api.append((method, payload))
        return {"ok": True}
    hub._api = fake_api
    return hub, calls, api


async def say(hub, text):
    out = []

    async def send(t): out.append(t)
    await hub.handle_text(text, send)
    return out


def test_approval_words_and_commands_reach_the_service_and_never_the_assistant(mem):
    hub, calls, _ = hub_with_intake(mem)
    with patch("app.scheduler.intake.list_requests", return_value=[{"id": "req_1"}]):
        assert run(say(hub, "approve")) == ["Approved. Starting."]
    assert run(say(hub, "/reject req_9")) == ["rejected"]
    assert run(say(hub, "confirm req_3")) == ["Confirmed. Starting."]
    assert hub._intake.calls == [("approve", "req_1"), ("reject", "req_9"), ("confirm", "req_3")]
    assert calls == []  # not one of those messages went to Anna
    assert run(say(hub, "approve the plan that I mentioned yesterday")) == ["assistant heard it"]  # prose is just a chat


def test_a_bare_approve_with_two_open_plans_asks_which(mem):
    hub, _, _ = hub_with_intake(mem)
    with patch("app.scheduler.intake.list_requests", return_value=[{"id": "req_1"}, {"id": "req_2"}]):
        assert "Which one? req_1, req_2" in run(say(hub, "approve"))[0]
    assert hub._intake.calls == []


def test_a_button_press_from_the_owner_chat_decides_and_removes_the_buttons(mem):
    hub, _, api = hub_with_intake(mem)
    cb = {"id": "c1", "data": "ip:approve:req_1", "message": {"chat": {"id": 42}, "message_id": 7}}
    run(hub.handle_callback(cb))
    assert hub._intake.calls == [("approve", "req_1")]
    methods = [m for m, _ in api]
    assert "answerCallbackQuery" in methods and "editMessageReplyMarkup" in methods
    stranger = {"id": "c2", "data": "ip:approve:req_1", "message": {"chat": {"id": 99}, "message_id": 8}}
    run(hub.handle_callback(stranger))
    assert hub._intake.calls == [("approve", "req_1")]  # another chat cannot approve


def test_option_buttons_answer_a_waiting_task_with_the_chosen_text(mem):
    hub, _, api = hub_with_intake(mem)
    task = SimpleNamespace(id="t9", config={"pending_options": ["Proceed anyway", "Cancel task"]})
    sent = []
    hub._task_lookup = lambda tid: task if tid == "t9" else None
    hub._task_reply = lambda tid, ans: sent.append((tid, ans)) or {"success": True}
    run(hub.handle_callback({"id": "c", "data": "ans:t9:1", "message": {"chat": {"id": 42}, "message_id": 1}}))
    assert sent == [("t9", "Cancel task")]


def test_a_member_bot_starts_and_can_never_approve_anything(mem):
    """TelegramMemberBot extends the hub without calling its constructor: it must not need the owner-only parts."""
    from app.mcp.adapters.telegram_member_bot import TelegramMemberBot

    async def ex(agent, sid, text):
        return {"response": "hi"}
    bot = TelegramMemberBot("tok", "pair", "cecilia", mem / "m.json", ex, lambda r: True)

    async def idle(): await asyncio.sleep(0)
    bot._poll_loop = idle

    async def go():
        await bot.start()
        out = []

        async def send(t): out.append(t)
        for text in ("/approve req_1", "approve req_1", "/intake pause"):
            await bot.handle_text(text, send)
        return out
    out = run(go())
    assert "/new" in out[0] and "/new" in out[2]  # the member bot's own refusal of unknown commands
    assert out[1] == "hi" and bot._intake is None  # plain "approve ..." is only a chat message for the assistant


def test_submit_plan_validates_at_once_and_only_inside_a_planning_task(mem):
    from app.scheduler.capability_registry import CapabilityRegistry
    from app.scheduler.exec_context import cv_task_id
    from app.scheduler.intake_flow import IntakeService

    good = ("Draft the card. Done when: a draft exists. Out of scope: sending it. Verify by: re-reading it.")

    class Sched:
        def __init__(self): self.tasks = {}
        def get_task(self, tid): return self.tasks.get(tid)
        def add_task(self, t): self.tasks[t.id] = t; return True
    sched = Sched()

    async def nop(*a, **k): pass
    with patch("app.scheduler.intake_flow.RoleManager") as rm:
        rm.return_value.get.side_effect = lambda r: {"id": r, "purpose": "x", "capabilities": []}
        rid = IntakeService(sched, nop).file_request("Please draft the Christmas card for the family", "owner_words", "anna")["request_id"]
    reg = CapabilityRegistry(); reg._scheduler = sched
    with patch("app.roles.role_manager.RoleManager") as rm2:
        rm2.return_value.get.side_effect = lambda r: {"id": r}
        cv_task_id.set("not_a_task")
        assert "only inside the planning task" in reg._submit_plan({"summary": "s", "steps": []})["error"]
        cv_task_id.set(f"{rid}_plan")
        bad = reg._submit_plan({"summary": "Draft it", "steps": [{"id": "s1", "role_id": "anna", "goal": good, "level": "L1"}]})
        assert not bad["success"] and "cannot execute" in bad["error"] and "submit_plan again" in bad["error"]
        assert "plan_candidate" not in intake.load_request(rid)
        ok = reg._submit_plan({"summary": "Draft it", "steps": [{"id": "s1", "role_id": "felix", "goal": good, "level": "L1"}]})
        assert ok["success"] and intake.load_request(rid)["plan_candidate"]["hash"] == ok["hash"]
