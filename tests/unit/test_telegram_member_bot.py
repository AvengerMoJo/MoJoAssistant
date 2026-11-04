"""Member bot: paired by a one-time code, one fixed assistant, plain-language failures, attachments answered."""
import asyncio
from unittest.mock import MagicMock

from app.mcp.adapters import telegram_member_bot as mb
from app.mcp.adapters.telegram_member_bot import TelegramMemberBot
from app.scheduler.interaction_mode import InteractionMode
from app.scheduler.role_chat import RoleChatSession

CODE = "pair-code-123"


def make_bot(tmp_path, exchange=None):
    calls, sent = [], []

    async def default_exchange(agent, session_id, text):
        calls.append((agent, session_id, text))
        return {"response": f"{agent} heard {text}"}

    bot = TelegramMemberBot("tok", CODE, "cecilia", tmp_path / "s.json", exchange or default_exchange,
                            lambda r: r == "cecilia")

    async def api(method, payload, timeout=10):
        if method == "sendMessage":
            sent.append((payload["chat_id"], payload["text"]))
        return {"ok": True}
    bot._api = api
    return bot, calls, sent


def update(chat_id, text=None, chat_type="private", **extra):
    msg = {"chat": {"id": chat_id, "type": chat_type}, **extra}
    if text is not None:
        msg["text"] = text
    return {"message": msg}


def feed(bot, upd):
    out = []

    async def send(t):
        out.append(t)
    asyncio.run(bot.handle_update(upd, send))
    return out


def test_unpaired_chat_is_told_the_bot_is_not_active_and_cecilia_never_hears(tmp_path):
    bot, calls, sent = make_bot(tmp_path)
    feed(bot, update(7, "hello"))
    feed(bot, update(7, f"/start wrong-code"))
    assert [t for _, t in sent] == [mb.NOT_ACTIVE, mb.NOT_ACTIVE] and calls == []


def test_start_with_the_code_pairs_once_and_survives_restart(tmp_path):
    bot, calls, sent = make_bot(tmp_path)
    feed(bot, update(7, f"/start {CODE}"))
    assert sent[-1] == ("7", mb.PAIRED)
    assert feed(bot, update(7, "我想加一個頁面")) == ["cecilia heard 我想加一個頁面"]
    again, _, _ = make_bot(tmp_path)  # same state file
    assert feed(again, update(7, "hi")) == ["cecilia heard hi"]


def test_code_does_not_pair_a_second_chat_and_strangers_are_ignored(tmp_path):
    bot, calls, sent = make_bot(tmp_path)
    feed(bot, update(7, f"/start {CODE}"))
    sent.clear()
    assert feed(bot, update(99, f"/start {CODE}")) == [] and feed(bot, update(99, "hi")) == []
    assert sent == [] and calls == []


def test_group_chat_cannot_pair(tmp_path):
    bot, _, sent = make_bot(tmp_path)
    feed(bot, update(-5, f"/start {CODE}", chat_type="group"))
    assert sent[-1][1] == mb.NOT_ACTIVE and not bot._chat_id


def test_attachment_gets_a_clear_answer_not_silence(tmp_path):
    bot, calls, _ = make_bot(tmp_path)
    feed(bot, update(7, f"/start {CODE}"))
    assert feed(bot, update(7, None, photo=[{"file_id": "x"}])) == [mb.NO_ATTACHMENT] and calls == []


def test_no_switching_assistants(tmp_path):
    bot, calls, _ = make_bot(tmp_path)
    feed(bot, update(7, f"/start {CODE}"))
    assert feed(bot, update(7, "/to anna")) == [mb.UNKNOWN_COMMAND] and calls == []


def test_failure_is_plain_language_without_internals(tmp_path):
    async def boom(agent, session_id, text):
        raise RuntimeError("secret internal detail")
    bot, _, _ = make_bot(tmp_path, boom)
    feed(bot, update(7, f"/start {CODE}"))
    assert feed(bot, update(7, "hi")) == [mb.FAILED]


def test_needs_token_code_and_an_existing_role(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        TelegramMemberBot("", CODE, "cecilia", tmp_path / "s.json", None, lambda r: True)
    with pytest.raises(ValueError, match="not an available role"):
        TelegramMemberBot("t", CODE, "ghost", tmp_path / "s.json", None, lambda r: False)


def test_member_routing_goal_names_the_brief_and_passes_the_spec_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_PATH", str(tmp_path))
    scheduler = MagicMock()
    scheduler.add_task.return_value = True
    chat = RoleChatSession(role_id="cecilia", session_id="hub_cecilia_t", mode=InteractionMode.MEMBER_HUB,
                           scheduler=scheduler, routable_roles=["paul"], route_brief="BRIEF-SITE-REPO")
    import json
    from unittest.mock import patch
    with patch("app.scheduler.role_chat.RoleManager") as rm:
        rm.return_value.list_roles.return_value = [{"id": "paul"}, {"id": "cecilia"}]
        ok = json.loads(chat._route_to_role({"role_id": "paul", "message": "加一個關於我們的頁面"}))
        refused = json.loads(chat._route_to_role({"role_id": "popo", "message": "x"}))
    assert ok["success"] and not refused["success"]
    task = scheduler.add_task.call_args[0][0]
    assert "BRIEF-SITE-REPO" in task.config["goal"] and "not the owner" in task.config["goal"]
    assert task.config["origin"]["channel"] == "member_hub"


def test_telegram_may_reach_only_roles_that_cannot_run_commands():
    import pytest
    from app.mcp.adapters.telegram_hub import check_safe_roles
    roles = {
        "paul": {"capabilities": ["web", "memory", "orchestration", "knowledge", "file"]},
        "popo": {"executor": "coding_agent", "capabilities": ["file", "exec", "terminal"]},
        "shell": {"capabilities": ["exec"]},
    }
    check_safe_roles(["paul"], roles.get, "routable_roles")
    for bad in ("popo", "shell"):
        with pytest.raises(ValueError, match="can run commands"):
            check_safe_roles([bad], roles.get, "routable_roles")
    with pytest.raises(ValueError, match="not an available role"):
        check_safe_roles(["ghost"], roles.get, "routable_roles")
