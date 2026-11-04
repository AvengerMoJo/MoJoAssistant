"""Telegram bot for one person who is not the owner, talking to one fixed assistant.

Differs from the owner hub (telegram_hub.py): the assistant cannot be switched, the person is paired by a
one-time code instead of a chat id in the environment, failures are answered in plain language, and
photos or files get a clear "I cannot read this yet" instead of silence.

Config (~/.memory/config/telegram_member_bots.json), one entry per bot:
    {"cecilia": {"enabled": true, "agent": "cecilia", "key_var": "CECILIA_TELEGRAM_BOT_TOKEN",
                 "pair_code_var": "CECILIA_TELEGRAM_PAIR_CODE", "routable_roles": ["paul"],
                 "route_brief": "what a routed assistant must know about this person's work"}}
Secrets (token, pair code) come from the environment, never the config.
Pairing: the person opens https://t.me/<bot>?start=<pair code>; the first match stores their chat id in
~/.memory/state/telegram_member_bot_<name>.json and the code stops working. Any other chat is ignored.
"""
import hmac
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.mcp.adapters.telegram_hub import ExchangeFn, SendFn, TelegramHub, check_safe_roles

logger = logging.getLogger("mojo_assistant.telegram_member_bot")

NOT_ACTIVE = "這個機器人還沒有開通。"
PAIRED = "平安！已經連接好了。請直接用文字告訴我，你希望網站有什麼新的內容或改變。"
NO_ATTACHMENT = "我現在還看不懂圖片或檔案，請用文字告訴我。"
FAILED = "我現在沒有辦法回答，請稍後再試一次。"
HELP = "直接用文字告訴我你想要的網站內容或改變。\n/new 開始新的對話"
UNKNOWN_COMMAND = "我只認得 /new 和 /help。"


class TelegramMemberBot(TelegramHub):
    def __init__(self, token: str, pair_code: str, agent: str, state_path: Path, exchange: ExchangeFn,
                 role_exists: Callable[[str], bool]):
        if not token or not pair_code:
            raise ValueError("member bot needs a bot token and a pair code")
        if not role_exists(agent):
            raise ValueError(f"member bot: agent {agent!r} is not an available role")
        self._token = token
        self._pair_code = pair_code
        self._allowed = [agent]
        self._default = agent
        self._state_path = Path(state_path)
        self._exchange = exchange
        self._role_exists = role_exists
        self._role_ids = lambda: [agent]
        self._state = self._load_state()
        self._task = None
        self._chat_id = str(self._state.get("chat_id") or "")

    def _failure_text(self, agent: str, reason: str) -> str:
        logger.error("[telegram_member_bot] %s could not answer: %s", agent, reason)
        return FAILED

    async def _say(self, chat_id: str, text: str) -> None:
        await self._api("sendMessage", {"chat_id": chat_id, "text": text})

    async def _pair(self, chat_id: str, chat_type: str, text: str) -> None:
        """Pair on '/start <code>' from a private chat; everyone else just hears that the bot is not active."""
        cmd, _, code = text.partition(" ")
        if chat_type == "private" and cmd.split("@")[0] == "/start" and code.strip() \
                and hmac.compare_digest(code.strip(), self._pair_code):
            self._chat_id = chat_id
            self._state["chat_id"] = chat_id
            self._save_state()
            logger.info("[telegram_member_bot] paired with a chat")
            await self._say(chat_id, PAIRED)
        else:
            await self._say(chat_id, NOT_ACTIVE)

    async def handle_update(self, update: Dict[str, Any], send: SendFn) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if not chat_id:
            return
        text = (msg.get("text") or "").strip()
        if not self._chat_id:
            await self._pair(chat_id, chat.get("type", ""), text)
            return
        if chat_id != self._chat_id:
            return  # not the paired person
        if not text:
            await send(NO_ATTACHMENT)
            return
        await self.handle_text(text, send)

    async def _command(self, text: str, send: SendFn) -> None:
        cmd = text.partition(" ")[0].split("@")[0].lower()
        if cmd in ("/start", "/help"):
            await send(HELP)
        elif cmd == "/new":
            self._session_for(self.agent, fresh=True)
            await send("好，我們開始一個新的對話。")
        else:
            await send(UNKNOWN_COMMAND)


def load_member_bot_configs(path: Optional[Path] = None) -> Dict[str, Any]:
    from app.config.paths import get_memory_subpath
    path = path or Path(get_memory_subpath("config")) / "telegram_member_bots.json"
    if not path.exists():
        return {}
    import json
    return json.loads(path.read_text(encoding="utf-8"))


def build_member_bots(resource_manager_factory: Optional[Callable[[], Any]] = None,
                      scheduler: Optional[Any] = None) -> List[TelegramMemberBot]:
    """One bot per enabled config entry. Raises when an enabled entry is misconfigured; nothing is substituted."""
    from app.config.paths import get_memory_subpath
    from app.roles.role_manager import RoleManager
    from app.scheduler.interaction_mode import InteractionMode
    from app.scheduler.role_chat import RoleChatSession

    roles = RoleManager()
    bots: List[TelegramMemberBot] = []
    for name, cfg in load_member_bot_configs().items():
        if not cfg.get("enabled"):
            continue
        if not cfg.get("routable_roles"):
            raise ValueError(f"member bot {name!r}: config must set routable_roles (e.g. [\"paul\"])")
        check_safe_roles(cfg["routable_roles"], roles.get, f"member bot {name!r} routable_roles")
        check_safe_roles([cfg.get("agent", "")], roles.get, f"member bot {name!r} agent")
        holder: Dict[str, Any] = {}

        async def exchange(agent: str, session_id: str, text: str, cfg=cfg, holder=holder) -> Dict[str, Any]:
            if "rm" not in holder:
                holder["rm"] = resource_manager_factory() if resource_manager_factory else None
            session = RoleChatSession(role_id=agent, session_id=session_id, mode=InteractionMode.MEMBER_HUB,
                                      scheduler=scheduler, routable_roles=cfg["routable_roles"],
                                      route_brief=cfg.get("route_brief", ""))
            return await session.exchange(message=text, resource_manager=holder["rm"])

        bots.append(TelegramMemberBot(
            token=os.getenv(cfg.get("key_var", ""), ""), pair_code=os.getenv(cfg.get("pair_code_var", ""), ""),
            agent=cfg.get("agent", ""), state_path=Path(get_memory_subpath("state")) / f"telegram_member_bot_{name}.json",
            exchange=exchange, role_exists=lambda r: roles.get(r) is not None))
    return bots
