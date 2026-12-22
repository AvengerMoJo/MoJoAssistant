"""Telegram hub: the owner's working channel with their assistants.

Deliberately NOT a notification adapter (those are Discord/ntfy: read 99%, write 1%) and NOT the
dashboard chat (a private, recall-only debrief). Here the owner talks, on a phone, with one assistant
at a time -- the personal assistant by default -- in InteractionMode.OWNER_HUB: every exchange is kept
as role chat history, which the dreaming pipeline turns into memory.

Only the configured owner chat is answered; any other chat is ignored. A failure is answered in the chat
with its reason; nothing is retried under a different agent.

Config (~/.memory/config/telegram_hub.json):
    {"enabled": true, "default_agent": "anna", "agents": ["anna", "rebecca", "popo"]}
`agents` is optional: without it any existing role can be addressed with /to.
Secrets: TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID come from the environment (.env), never the config.
State (poll offset, current agent, session ids): ~/.memory/state/telegram_hub.json.
"""
import asyncio
import json
import logging
import os
import re
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger("mojo_assistant.telegram_hub")

MAX_MESSAGE_CHARS = 4000  # Telegram's limit is 4096
HELP_TEXT = (
    "Talking with {agent}.\n"
    "/to <agent> switch assistant\n"
    "/agents list assistants\n"
    "/who who you are talking to\n"
    "/new start a fresh session with the current assistant\n"
    "Anything else is sent to the current assistant."
)

ExchangeFn = Callable[[str, str, str], Awaitable[Dict[str, Any]]]  # (agent, session_id, text) -> result
SendFn = Callable[[str], Awaitable[None]]


# A Telegram-facing assistant may only hand work to roles that cannot run commands themselves; the PM
# role reviews the request and starts coding jobs under the scheduler's gates (sandbox, budget, branch rules).
EXEC_CAPABILITIES = {"exec", "terminal"}


def check_safe_roles(names: Optional[List[str]], get_role: Callable[[str], Optional[Dict[str, Any]]], what: str) -> None:
    """Raise when a listed role is missing or can run commands (exec/terminal capability or a coding_agent executor)."""
    for name in names or []:
        role = get_role(name)
        if role is None:
            raise ValueError(f"telegram: {what} names {name!r}, which is not an available role")
        if role.get("executor") == "coding_agent" or EXEC_CAPABILITIES & set(role.get("capabilities") or []):
            raise ValueError(f"telegram: {what} names {name!r}, which can run commands; Telegram may reach only the PM role")


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> List[str]:
    """Split on paragraph, then line, then hard boundaries so each part fits one Telegram message."""
    text = text.strip() or "(empty reply)"
    parts: List[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


def to_plain_text(md: str) -> str:
    """Markdown -> text that reads cleanly in a Telegram bubble (sent without parse_mode, so nothing renders).

    Headings become a plain line, bold/italic/code markers are dropped, bullets become a dot, tables
    become one line per row, links keep their URL in brackets, and runs of blank lines collapse."""
    out, in_code = [], False
    for line in md.replace("\r\n", "\n").split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            out.append("  " + line)
            continue
        if re.fullmatch(r"\s*\|?[\s:\-|]+\|?\s*", line) and "-" in line:
            continue  # table separator row
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        line = re.sub(r"^(\s*)[*+-]\s+", lambda m: m.group(1) + "\u2022 ", line)
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            line = " \u2014 ".join(c for c in cells if c)
        line = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", line)
        line = re.sub(r"(\*\*|__)(.+?)\1", r"\2", line)
        line = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        out.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def load_hub_config(path: Optional[Path] = None) -> Dict[str, Any]:
    from app.config.paths import get_memory_subpath
    path = path or Path(get_memory_subpath("config")) / "telegram_hub.json"
    if not path.exists():
        return {"enabled": False}
    return json.loads(path.read_text(encoding="utf-8"))


class TelegramHub:
    # Defaults for subclasses that do not call __init__ (the member bots): no intake, no task updates.
    _intake: Optional[Any] = None
    _task_lookup: Optional[Callable[[str], Any]] = None
    _task_reply: Optional[Callable[[str, str], Dict[str, Any]]] = None

    def __init__(self, token: str, chat_id: str, config: Dict[str, Any], state_path: Path,
                 exchange: ExchangeFn, role_exists: Callable[[str], bool], role_ids: Callable[[], List[str]],
                 task_lookup: Optional[Callable[[str], Any]] = None,
                 task_reply: Optional[Callable[[str, str], Dict[str, Any]]] = None,
                 intake: Optional[Any] = None):
        if not token or not chat_id:
            raise ValueError("telegram hub needs TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID")
        self._token = token
        self._chat_id = str(chat_id)
        self._allowed: Optional[List[str]] = config.get("agents")
        self._default = config.get("default_agent") or "anna"
        self._state_path = Path(state_path)
        self._exchange = exchange
        self._role_exists = role_exists
        self._role_ids = role_ids
        self._task_lookup = task_lookup
        self._task_reply = task_reply  # (task_id, answer) -> scheduler.resume_task_with_reply result
        self._intake = intake          # IntakeService; approvals are decided here, in code, never by an assistant
        self._last_told: Dict[str, str] = {}  # task id -> the last update sent, so a repeat is not sent twice
        self._state = self._load_state()
        self._task: Optional[asyncio.Task] = None
        if not self._valid_agent(self._default):
            raise ValueError(f"telegram hub: default_agent {self._default!r} is not an available role")

    # -- state ---------------------------------------------------------------
    def _load_state(self) -> Dict[str, Any]:
        if self._state_path.exists():
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        return {"offset": 0, "agent": None, "sessions": {}}

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(self._state, indent=2), encoding="utf-8")

    @property
    def agent(self) -> str:
        return self._state.get("agent") or self._default

    def _valid_agent(self, agent: str) -> bool:
        if self._allowed is not None and agent not in self._allowed:
            return False
        return self._role_exists(agent)

    def _agents(self) -> List[str]:
        return [a for a in self._role_ids() if self._allowed is None or a in self._allowed]

    def _session_for(self, agent: str, fresh: bool = False) -> str:
        """One session per agent per day: dreaming ingests a session file once, so a session that
        never ends would never have its later exchanges processed."""
        today = datetime.now().strftime("%Y%m%d")
        base = f"hub_{agent}_{today}"
        current = self._state["sessions"].get(agent)
        if current and current.startswith(base) and not fresh:
            return current
        if fresh and current and current.startswith(base):
            tail = current[len(base):].lstrip("_")
            sid = f"{base}_{int(tail) + 1 if tail.isdigit() else 2}"
        else:
            sid = base
        self._state["sessions"][agent] = sid
        self._save_state()
        return sid

    # -- message handling ----------------------------------------------------
    async def handle_text(self, text: str, send: SendFn) -> None:
        text = (text or "").strip()
        if not text:
            return
        if text.startswith("/"):
            await self._command(text, send)
            return
        decided = await self._plain_decision(text)
        if decided is not None:
            await send(decided)
            return
        agent = self.agent
        session_id = self._session_for(agent)
        try:
            result = await self._exchange(agent, session_id, text)
        except Exception as e:
            logger.error("[telegram_hub] exchange with %s failed: %s", agent, e, exc_info=True)
            await send(self._failure_text(agent, f"{type(e).__name__}: {e}"))
            return
        if result.get("error"):
            await send(self._failure_text(agent, result["error"]))
            return
        if result.get("model"):
            self._state["model"] = result["model"]
            self._save_state()
        for part in split_message(to_plain_text(result.get("response") or "")):
            await send(part)

    def _failure_text(self, agent: str, reason: str) -> str:
        return f"{agent} could not answer: {reason}"

    async def _command(self, text: str, send: SendFn) -> None:
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip().lower()
        if cmd in ("/start", "/help"):
            await send(HELP_TEXT.format(agent=self.agent))
        elif cmd == "/who":
            model = self._state.get("model")
            await send(f"You are talking with {self.agent} (session {self._session_for(self.agent)})."
                       + (f"\nLast answer came from {model}." if model else ""))
        elif cmd == "/agents":
            await send("Assistants: " + ", ".join(self._agents()))
        elif cmd == "/to":
            if not arg:
                await send("Usage: /to <agent>. See /agents.")
            elif not self._valid_agent(arg):
                await send(f"No assistant {arg!r}. Available: " + ", ".join(self._agents()))
            else:
                self._state["agent"] = arg
                self._save_state()
                await send(f"Now talking with {arg}.")
        elif cmd in ("/approve", "/confirm", "/reject", "/requests", "/plan", "/intake"):
            await send(await self._intake_command(cmd, arg))
        elif cmd == "/new":
            sid = self._session_for(self.agent, fresh=True)
            await send(f"New session with {self.agent} ({sid}).")
        else:
            await send(f"Unknown command {cmd}. Try /help.")

    async def handle_update(self, update: Dict[str, Any], send: SendFn) -> None:
        msg = update.get("message") or {}
        if str((msg.get("chat") or {}).get("id", "")) != self._chat_id:
            return  # not the owner chat
        await self.handle_text(msg.get("text") or "", send)

    # -- approvals: decided here, in code, from the owner's own messages and buttons ---------------------
    _DECISION_WORDS = {"approve": "awaiting_approval", "confirm": "awaiting_confirm", "reject": None}

    async def _plain_decision(self, text: str) -> Optional[str]:
        """"approve", "approve req_..." (also confirm, reject) typed by the owner. None when the text is not one."""
        words = text.lower().split()
        if not words or words[0] not in self._DECISION_WORDS or len(words) > 2 or self._intake is None:
            return None
        if len(words) == 2 and not words[1].startswith("req_"):
            return None
        return await self._intake_command("/" + words[0], words[1] if len(words) == 2 else "")

    async def _intake_command(self, cmd: str, arg: str) -> str:
        from app.scheduler import intake as intake_mod
        if self._intake is None:
            return "Requests are not enabled."
        if cmd == "/requests":
            return self._intake.requests_text()
        if cmd == "/plan":
            return self._intake.plan_view(arg) if arg else "Usage: /plan <request id>."
        if cmd == "/intake":
            if arg in ("pause", "resume"):
                return self._intake.set_paused(arg == "pause")
            return intake_mod.digest(7)
        want = {"/approve": ("awaiting_approval",), "/confirm": ("awaiting_confirm",),
                "/reject": ("awaiting_approval", "awaiting_confirm", "planning", "executing")}[cmd]
        rid = arg
        if not rid:
            open_ = intake_mod.list_requests(want)
            if len(open_) != 1:
                return ("Which one? " + ", ".join(r["id"] for r in open_)) if open_ else "Nothing is waiting for that."
            rid = open_[0]["id"]
        return await {"/approve": self._intake.approve, "/confirm": self._intake.confirm,
                      "/reject": self._intake.reject}[cmd](rid)

    async def handle_callback(self, cb: Dict[str, Any]) -> None:
        """A button press. Only the owner's chat counts; the press is answered and the buttons removed."""
        msg = cb.get("message") or {}
        if str((msg.get("chat") or {}).get("id", "")) != self._chat_id:
            return
        kind, _, rest = (cb.get("data") or "").partition(":")
        reply = "That button is no longer valid."
        if kind == "ip" and self._intake is not None:
            action, _, rid = rest.partition(":")
            if action in ("approve", "confirm", "reject"):
                reply = await {"approve": self._intake.approve, "confirm": self._intake.confirm,
                               "reject": self._intake.reject}[action](rid)
        elif kind == "ans" and self._task_lookup and self._task_reply:
            task_id, _, idx = rest.rpartition(":")
            task = self._task_lookup(task_id)
            options = ((task.config if task else None) or {}).get("pending_options") or []
            if idx.isdigit() and int(idx) < len(options):
                out = self._task_reply(task_id, options[int(idx)])
                reply = f"Sent '{options[int(idx)]}' to {task_id}." if out.get("success") else out.get("error", "not sent")
        await self._api("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": reply[:180]})
        await self._api("editMessageReplyMarkup", {"chat_id": self._chat_id, "message_id": msg.get("message_id"),
                                                   "reply_markup": {"inline_keyboard": []}})
        for part in split_message(reply):
            await self._send(part)

    async def notify_owner(self, agent: str, text: str, buttons: Optional[List[List[tuple]]] = None) -> None:
        """Tell the owner, with optional buttons, and record it in the assistant's session so it knows what was said."""
        from app.scheduler.interaction_mode import InteractionMode
        from app.scheduler.role_chat import RoleChatSession
        session = RoleChatSession(role_id=agent, session_id=self._session_for(agent), mode=InteractionMode.OWNER_HUB)
        session._save_session(session._load_session(), "[update from the system]", text)
        markup = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]} if buttons else None
        parts = split_message(text)
        for i, part in enumerate(parts):
            if markup and i == len(parts) - 1:
                resp = await self._api("sendMessage", {"chat_id": self._chat_id, "text": part, "reply_markup": markup})
                if not resp or not resp.get("ok"):
                    logger.error("[telegram_hub] sendMessage with buttons failed: %s", resp)
            else:
                await self._send(part)

    # -- routed-task updates -------------------------------------------------
    @staticmethod
    def _routed_update_text(task: Any, event_type: str) -> str:
        """Plain text for the owner about a task an assistant routed; '' when there is nothing to say yet."""
        role = (task.config or {}).get("role_id", "an assistant")
        status = getattr(task.status, "value", task.status)
        if event_type == "task_waiting_for_input" and status == "waiting_for_input":
            return (f"{role} is waiting for your answer on task {task.id}:\n{task.pending_question}\n\n"
                    "Tell me your answer here and I will pass it on.")
        if event_type == "task_completed" and status == "completed":
            answer = (((task.result or {}).get("metrics") if isinstance(task.result, dict)
                       else getattr(task.result, "metrics", None)) or {}).get("final_answer") or ""
            return f"{role} finished task {task.id}.\n\n{answer.strip()[:2500] or '(no written answer)'}"
        if event_type == "task_failed" and status == "failed":  # not while a retry is still pending
            return f"{role} could not finish task {task.id}: {task.last_error or 'no reason recorded'}"
        return ""

    async def on_task_event(self, event: Dict[str, Any]) -> None:
        """Scheduler listener: tell the owner, and the assistant that routed it, how a routed task went."""
        if event.get("event_type") not in ("task_waiting_for_input", "task_completed", "task_failed"):
            return
        task = self._task_lookup(event.get("task_id", "")) if self._task_lookup else None
        origin = ((task.config if task else None) or {}).get("origin") or {}
        agent = origin.get("via")
        channel_ok = origin.get("channel") == "owner_hub" or (
            origin.get("channel") == "intake" and event["event_type"] == "task_waiting_for_input")
        if task is None or not channel_ok or not agent or not self._valid_agent(agent):
            return
        text = self._routed_update_text(task, event["event_type"])
        if not text or self._last_told.get(task.id) == text:
            return
        self._last_told[task.id] = text
        options = (task.config or {}).get("pending_options") or []
        buttons = [[(str(o)[:40], f"ans:{task.id}:{i}")] for i, o in enumerate(options[:6])] or None
        await self.notify_owner(agent, text, buttons)

    # -- Telegram transport --------------------------------------------------
    async def _api(self, method: str, payload: Dict[str, Any], timeout: int = 10) -> Optional[Dict[str, Any]]:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")

        def call():
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        try:
            return await asyncio.get_event_loop().run_in_executor(None, call)
        except Exception as e:
            logger.warning("[telegram_hub] %s failed: %s (bot %s)", method, e, getattr(self, "_label", "owner"))
            return None

    async def _send(self, text: str) -> None:
        resp = await self._api("sendMessage", {"chat_id": self._chat_id, "text": text})
        if not resp or not resp.get("ok"):
            logger.error("[telegram_hub] sendMessage failed: %s", resp)

    async def _poll_loop(self) -> None:
        backoff = 1
        while True:
            try:
                resp = await self._api("getUpdates", {"offset": self._state["offset"], "timeout": 30,
                                                      "allowed_updates": ["message", "callback_query"]}, timeout=35)
                if not (resp and resp.get("ok")):
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
                backoff = 1
                for update in resp.get("result", []):
                    self._state["offset"] = update["update_id"] + 1
                    self._save_state()
                    if self._chat_id:
                        await self._api("sendChatAction", {"chat_id": self._chat_id, "action": "typing"})
                    if update.get("callback_query"):
                        await self.handle_callback(update["callback_query"])
                    else:
                        await self.handle_update(update, self._send)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.error("[telegram_hub] poll error: %s", e, exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def start(self) -> None:
        if self._intake is not None:
            try:
                await self._intake.reconcile()  # plans and steps that finished while the service was down
            except Exception as e:
                logger.error("[telegram_hub] intake reconcile failed: %s", e, exc_info=True)
        self._task = asyncio.create_task(self._poll_loop())
        logger.info("[telegram_hub] started (default agent %s)", self._default)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()


def build_hub(resource_manager_factory: Optional[Callable[[], Any]] = None,
              scheduler: Optional[Any] = None) -> Optional[TelegramHub]:
    """Build the hub from config and environment. None when disabled; raises when enabled but misconfigured."""
    from app.config.paths import get_memory_subpath
    from app.roles.role_manager import RoleManager
    from app.scheduler.interaction_mode import InteractionMode
    from app.scheduler.role_chat import RoleChatSession

    config = load_hub_config()
    if not config.get("enabled"):
        return None
    rm_holder: Dict[str, Any] = {}
    holder: Dict[str, Any] = {}  # the hub and intake service, created below (the exchange closure needs them)

    async def exchange(agent: str, session_id: str, text: str) -> Dict[str, Any]:
        if "rm" not in rm_holder:
            rm_holder["rm"] = resource_manager_factory() if resource_manager_factory else None
        session = RoleChatSession(role_id=agent, session_id=session_id, mode=InteractionMode.OWNER_HUB,
                                  scheduler=scheduler, routable_roles=config["routable_roles"],
                                  route_briefs=config.get("route_briefs"), intake=holder.get("intake"))
        return await session.exchange(message=text, resource_manager=rm_holder["rm"])

    roles = RoleManager()
    if config.get("routable_roles") is None:
        raise ValueError("telegram hub: config must set routable_roles (the roles Telegram may hand work to, e.g. [\"paul\"])")
    check_safe_roles(config["routable_roles"], roles.get, "routable_roles")
    check_safe_roles(config.get("agents"), roles.get, "agents")
    for target, brief in (config.get("route_briefs") or {}).items():
        if target not in config["routable_roles"]:
            raise ValueError(f"telegram hub: route_briefs names {target!r}, which is not in routable_roles")
        if not isinstance(brief, str) or not brief.strip():
            raise ValueError(f"telegram hub: route_briefs[{target!r}] must be non-empty text")
    hub = TelegramHub(
        token=os.getenv("TELEGRAM_BOT_TOKEN", ""), chat_id=os.getenv("TELEGRAM_OWNER_CHAT_ID", ""),
        config=config, state_path=Path(get_memory_subpath("state")) / "telegram_hub.json",
        exchange=exchange, role_exists=lambda r: roles.get(r) is not None, role_ids=lambda: sorted(r["id"] for r in roles.list_roles() if r.get("id")),
        task_lookup=(lambda tid: scheduler.queue.get(tid)) if scheduler is not None else None,
        task_reply=scheduler.resume_task_with_reply if scheduler is not None else None,
    )
    if scheduler is not None:
        from app.scheduler.intake_flow import IntakeService
        hub._intake = holder["intake"] = IntakeService(scheduler, hub.notify_owner)
        scheduler.add_event_listener(hub.on_task_event)
        scheduler.add_event_listener(hub._intake.on_event)
    return hub
