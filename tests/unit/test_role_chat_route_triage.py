"""Owner hub: a reply that claims a hand-off without a filed request or created task is marked as not sent."""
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


def test_a_reference_to_earlier_tasks_is_not_a_new_claim():
    assert not unbacked_dispatch_claim("All five tasks I routed to Paul are still waiting on you (task id 1).", ["paul"], [])
    assert unbacked_dispatch_claim("I routed it to Paul. Task id 7.", ["paul"], [])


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


def test_a_claimed_save_without_a_write_is_caught():
    from app.scheduler.role_chat import unbacked_save_claim
    assert unbacked_save_claim("Updated the draft. Saved as **christmas_card_2026_draft**.", [])
    assert unbacked_save_claim("I've written it into the file.", [])
    assert not unbacked_save_claim("Saved as christmas_card_2026_draft_v3.", ["christmas_card_2026_draft_v3.md"])
    assert not unbacked_save_claim("Noted: finances stay private.", [])   # remembering in chat is not a file claim
    assert not unbacked_save_claim("", [])


def test_describing_stored_knowledge_is_not_a_save_claim():
    from app.scheduler.role_chat import unbacked_save_claim
    assert not unbacked_save_claim("That is from my own stored knowledge, not the letter.", [])
    assert not unbacked_save_claim("Ask me to save it as a draft and I will.", [])
    assert unbacked_save_claim("Got it. Saved and ready.", [])
    assert unbacked_save_claim("I've saved it as christmas_card_2026_draft.", [])
    assert unbacked_save_claim("Saved as christmas_card_2026_draft.", [])
    assert unbacked_save_claim("Draft saved. Now updating the draft.", [])
