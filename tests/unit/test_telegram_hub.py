"""Telegram hub: owner-only, agent switching, daily sessions, errors surfaced in the chat."""
import asyncio

import pytest

from app.mcp.adapters.telegram_hub import TelegramHub, split_message

ROLES = ["anna", "rebecca", "popo"]


def make_hub(tmp_path, config=None, exchange=None):
    calls = []

    async def default_exchange(agent, session_id, text):
        calls.append((agent, session_id, text))
        return {"response": f"{agent} heard {text}"}

    hub = TelegramHub("tok", "42", config or {"default_agent": "anna"}, tmp_path / "state.json",
                      exchange or default_exchange, lambda r: r in ROLES, lambda: ROLES)
    return hub, calls


async def say(hub, text):
    out = []

    async def send(t):
        out.append(t)
    await hub.handle_text(text, send)
    return out


def run(coro):
    return asyncio.run(coro)


def test_plain_text_goes_to_default_agent_in_a_daily_session(tmp_path):
    hub, calls = make_hub(tmp_path)
    assert run(say(hub, "hello")) == ["anna heard hello"]
    agent, sid, _ = calls[0]
    assert agent == "anna" and sid.startswith("hub_anna_")


def test_to_switches_agent_and_keeps_a_session_per_agent(tmp_path):
    hub, calls = make_hub(tmp_path)
    run(say(hub, "one"))
    assert run(say(hub, "/to rebecca")) == ["Now talking with rebecca."]
    run(say(hub, "two"))
    run(say(hub, "/to anna"))
    run(say(hub, "three"))
    assert [c[0] for c in calls] == ["anna", "rebecca", "anna"]
    assert calls[0][1] == calls[2][1]  # anna keeps her session across the detour


def test_unknown_agent_is_refused_and_current_agent_unchanged(tmp_path):
    hub, _ = make_hub(tmp_path)
    out = run(say(hub, "/to nobody"))
    assert "No assistant 'nobody'" in out[0] and hub.agent == "anna"


def test_agent_allow_list_is_enforced(tmp_path):
    hub, _ = make_hub(tmp_path, {"default_agent": "anna", "agents": ["anna"]})
    assert "No assistant 'popo'" in run(say(hub, "/to popo"))[0]


def test_default_agent_must_exist(tmp_path):
    with pytest.raises(ValueError, match="not an available role"):
        make_hub(tmp_path, {"default_agent": "ghost"})


def test_new_starts_a_fresh_session(tmp_path):
    hub, calls = make_hub(tmp_path)
    run(say(hub, "a"))
    run(say(hub, "/new"))
    run(say(hub, "b"))
    assert calls[0][1] != calls[1][1]


def test_state_survives_restart(tmp_path):
    hub, _ = make_hub(tmp_path)
    run(say(hub, "/to rebecca"))
    hub2, _ = make_hub(tmp_path)
    assert hub2.agent == "rebecca"


def test_other_chats_are_ignored(tmp_path):
    hub, calls = make_hub(tmp_path)
    out = []

    async def send(t):
        out.append(t)
    run(hub.handle_update({"message": {"chat": {"id": 999}, "text": "hi"}}, send))
    assert out == [] and calls == []
    run(hub.handle_update({"message": {"chat": {"id": 42}, "text": "hi"}}, send))
    assert out == ["anna heard hi"]


def test_exchange_error_is_reported_not_swallowed(tmp_path):
    async def failing(agent, sid, text):
        return {"error": "no resource available"}
    hub, _ = make_hub(tmp_path, exchange=failing)
    assert run(say(hub, "hi")) == ["anna could not answer: no resource available"]


def test_exchange_exception_is_reported(tmp_path):
    async def boom(agent, sid, text):
        raise RuntimeError("down")
    hub, _ = make_hub(tmp_path, exchange=boom)
    assert "RuntimeError: down" in run(say(hub, "hi"))[0]


def test_long_reply_is_split_within_the_limit():
    parts = split_message(("word " * 30 + "\n\n") * 60, limit=500)
    assert len(parts) > 1 and all(len(p) <= 500 for p in parts)
    assert split_message("") == ["(empty reply)"]


def test_markdown_becomes_plain_text():
    from app.mcp.adapters.telegram_hub import to_plain_text
    md = ("## Plan\n\n**Known:**\n* item `one`\n- item *two*\n\n\n\n"
          "| a | b |\n|---|---|\n| 1 | 2 |\n\nsee [docs](https://x.io/a)\n```\ncode here\n```")
    out = to_plain_text(md)
    assert out == ("Plan\n\nKnown:\n\u2022 item one\n\u2022 item two\n\n"
                   "a \u2014 b\n1 \u2014 2\n\nsee docs (https://x.io/a)\n  code here")
    for mark in ("**", "##", "```", "|---"):
        assert mark not in out


def test_who_reports_the_model_that_answered(tmp_path):
    async def ex(agent, sid, text):
        return {"response": "ok", "model": "ornith-1.5"}
    hub, _ = make_hub(tmp_path, exchange=ex)
    run(say(hub, "hi"))
    assert "ornith-1.5" in run(say(hub, "/who"))[0]


# --- routed-task updates: the owner and the routing assistant both hear what happened ---------------

class _Task:
    def __init__(self, status, via="anna", channel="owner_hub", **kw):
        from types import SimpleNamespace
        self.id, self.status = "owner_route_paul_1", SimpleNamespace(value=status)
        self.config = {"role_id": "paul", "origin": {"channel": channel, "via": via, "session_id": "s"}}
        self.pending_question, self.last_error, self.result = kw.get("question"), kw.get("error"), kw.get("result")


def routed_hub(tmp_path, monkeypatch, task):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    hub, _ = make_hub(tmp_path)
    hub._task_lookup = lambda tid: task if tid == task.id else None
    sent = []

    async def fake_send(t):
        sent.append(t)
    hub._send = fake_send
    return hub, sent


def test_a_routed_task_question_reaches_the_owner_and_the_assistants_session(tmp_path, monkeypatch):
    import json
    task = _Task("waiting_for_input", question="Proceed without shell?")
    hub, sent = routed_hub(tmp_path, monkeypatch, task)
    run(hub.on_task_event({"event_type": "task_waiting_for_input", "task_id": task.id}))
    assert len(sent) == 1 and "Proceed without shell?" in sent[0] and "paul is waiting" in sent[0]
    saved = json.loads(next((tmp_path / "roles" / "anna" / "chat_history").glob("hub_anna_*.json")).read_text())
    assert "Proceed without shell?" in saved["exchanges"][-1]["assistant"]
    run(hub.on_task_event({"event_type": "task_waiting_for_input", "task_id": task.id}))
    assert len(sent) == 1  # the same update is not sent twice


def test_a_finished_routed_task_sends_its_answer_and_a_pending_retry_stays_quiet(tmp_path, monkeypatch):
    done = _Task("completed", result={"metrics": {"final_answer": "The plan: step 1, step 2."}})
    hub, sent = routed_hub(tmp_path, monkeypatch, done)
    run(hub.on_task_event({"event_type": "task_completed", "task_id": done.id}))
    assert "The plan: step 1, step 2." in sent[0]
    retry = _Task("pending", error="timed out")
    hub2, sent2 = routed_hub(tmp_path, monkeypatch, retry)
    run(hub2.on_task_event({"event_type": "task_failed", "task_id": retry.id}))
    assert sent2 == []
    failed = _Task("failed", error="Task timed out after 900s")
    hub3, sent3 = routed_hub(tmp_path, monkeypatch, failed)
    run(hub3.on_task_event({"event_type": "task_failed", "task_id": failed.id}))
    assert "timed out after 900s" in sent3[0]


def test_tasks_not_routed_from_the_owner_hub_are_ignored(tmp_path, monkeypatch):
    for task in (_Task("completed", channel="member_hub"), _Task("completed", via="stranger")):
        hub, sent = routed_hub(tmp_path, monkeypatch, task)
        run(hub.on_task_event({"event_type": "task_completed", "task_id": task.id}))
        assert sent == []
