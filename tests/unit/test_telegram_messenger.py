"""Telegram HITL buttons round-trip the original task and choice."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.mcp.adapters.messenger.telegram import TelegramMessengerAdapter

pytestmark = pytest.mark.stable


@pytest.fixture
def adapter():
    messenger = TelegramMessengerAdapter(
        "telegram", {"bot_token": "test", "chat_id": "42"}
    )
    messenger.set_scheduler(Mock())
    messenger._api = AsyncMock(return_value={"ok": True, "result": {"message_id": 17}})
    return messenger


def click(data, message_id=17, chat_id=42):
    return {
        "callback_query": {
            "id": "click",
            "message": {"message_id": message_id, "chat": {"id": chat_id}},
            "data": data,
        }
    }


async def test_long_choices_round_trip_across_rows(adapter):
    choices = ["确认" * 20, "x" * 80 + "1", "x" * 80 + "2"]
    await adapter.send_hitl("task:1", "Which one?", choices)
    rows = adapter._api.await_args.args[1]["reply_markup"]["inline_keyboard"]
    buttons = [button for row in rows for button in row]
    assert [b["text"] for b in buttons] == choices
    callbacks = [b["callback_data"] for b in buttons]
    assert all(1 <= len(data.encode("utf-8")) <= 64 for data in callbacks)
    assert len(set(callbacks)) == len(choices)

    await adapter._handle_update(click(callbacks[-1]))
    await adapter._handle_update(click(callbacks[-1]))
    adapter._scheduler.resume_task_with_reply.assert_called_once_with(
        "task:1", choices[-1]
    )


async def test_invalid_callbacks_leave_question_open(adapter):
    await adapter.send_hitl("task", "Continue?", ["yes"])
    data = adapter._api.await_args.args[1]["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ]
    for update in (
        click(data, chat_id=43),
        click(data, message_id=18),
        click("hitl:task:other"),
    ):
        await adapter._handle_update(update)
        adapter._scheduler.resume_task_with_reply.assert_not_called()
        assert adapter._api.await_args.args[0] == "answerCallbackQuery"

    await adapter._handle_update(click(data))
    adapter._scheduler.resume_task_with_reply.assert_called_once_with("task", "yes")


async def test_text_reply_expires_the_buttons(adapter):
    await adapter.send_hitl("task", "Continue?", ["yes"])
    data = adapter._api.await_args.args[1]["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ]
    await adapter._handle_update({"message": {"chat": {"id": 42}, "text": "later"}})
    await adapter._handle_update(click(data))
    adapter._scheduler.resume_task_with_reply.assert_called_once_with("task", "later")
