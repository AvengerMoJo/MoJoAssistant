"""Owner hub: a routed request can carry per-role triage instructions, and a reply that claims a
hand-off without a created task is marked as not sent."""
import json
from unittest.mock import MagicMock, patch

import pytest

from app.scheduler.interaction_mode import InteractionMode
from app.scheduler.role_chat import (
    UNBACKED_CLAIM_NOTICE, RoleChatSession, unbacked_dispatch_claim,
)

TRIAGE = (
    "TRIAGE-BRIEF: decide whether to handle it, hand it to another assistant, or decline.\n"
    "Done when: you replied with your decision and any task ids.\n"
    "Out of scope: merging or publishing.\n"
    "Verify by: re-reading the request and checking each point is covered.\n"
)


def owner_chat(route_briefs=None, scheduler=None):
    return RoleChatSession(role_id="anna", session_id="hub_anna_t", mode=InteractionMode.OWNER_HUB,
                           scheduler=scheduler, routable_roles=["paul"], route_briefs=route_briefs)


def route(chat, target="paul", message="Please get the Medium card for me and ask Scott to help"):
    with patch("app.scheduler.role_chat.RoleManager") as rm:
        rm.return_value.list_roles.return_value = [{"id": "paul"}, {"id": "scott"}, {"id": "anna"}]
        return json.loads(chat._route_to_role({"role_id": target, "message": message}))


def test_route_brief_replaces_the_default_scope_and_passes_the_spec_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    scheduler = MagicMock()
    scheduler.add_task.return_value = True
    chat = owner_chat({"paul": TRIAGE}, scheduler)
    out = route(chat)
    assert out["success"] and out["role_id"] == "paul"
    goal = scheduler.add_task.call_args[0][0].config["goal"]
    assert "TRIAGE-BRIEF" in goal and "Medium card" in goal
    assert "instead of doing it" not in goal  # the default "say which role, don't do it" scope is gone
    assert chat._routed_this_turn == [out["task_id"]]


def test_without_a_brief_the_default_scope_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    scheduler = MagicMock()
    scheduler.add_task.return_value = True
    out = route(owner_chat({}, scheduler))
    assert out["success"]
    assert "instead of doing it" in scheduler.add_task.call_args[0][0].config["goal"]


def test_a_brief_missing_the_spec_lines_is_refused_not_patched(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    scheduler = MagicMock()
    out = route(owner_chat({"paul": "Triage it."}, scheduler))
    assert not out["success"] and out["error"] == "spec_quality_gate"
    scheduler.add_task.assert_not_called()


@pytest.mark.parametrize("text", [
    "Decision: I am routing the request to Paul with the Medium link.",
    "I've sent it to Paul and Scott; you'll get the task id soon.",
    "I'll dispatch this to Scott now.",
])
def test_claim_without_a_created_task_is_flagged(text):
    assert unbacked_dispatch_claim(text, ["paul", "scott"], [])


@pytest.mark.parametrize("text,routed", [
    ("I am routing the request to Paul.", ["owner_route_paul_1"]),          # the task exists
    ("I can route this to Paul if you want.", []),                          # an offer, not a claim
    ("Which one: paste the text, or should Paul fetch it?", []),            # a question
    ("", []),
])
def test_real_dispatches_offers_and_questions_are_not_flagged(text, routed):
    assert not unbacked_dispatch_claim(text, ["paul"], routed)


def test_exchange_marks_a_false_claim_and_saves_the_marked_text(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    chat = owner_chat({}, MagicMock())

    async def raw(messages, rm, tools=None):
        return {"choices": [{"message": {"content": "I am routing this to Paul now."}}]}
    chat._call_raw = raw
    import asyncio
    with patch("app.scheduler.role_chat.RoleManager") as rm:
        rm.return_value.get.return_value = {"id": "anna", "name": "Anna", "capabilities": ["orchestration"]}
        rm.return_value.list_roles.return_value = [{"id": "paul"}, {"id": "anna"}]
        out = asyncio.run(chat.exchange("send it to Paul", resource_manager=object()))
    assert out["response"].endswith(UNBACKED_CLAIM_NOTICE)
    assert chat._load_session()["exchanges"][-1]["assistant"].endswith(UNBACKED_CLAIM_NOTICE)
