"""
Interaction Mode contracts for MoJoAssistant.

Each mode is a first-class interaction surface with an explicit contract:
  - which tool categories are allowed
  - what prompt overlay is injected at the top of the system prompt
  - whether completed tasks should write a reviewable artifact

Modes
-----
DASHBOARD_CHAT          Private, read-only debrief (memory + task history only).
ROLE_CHAT               Same defaults as dashboard_chat unless mode_overlays expands it.
OWNER_ONE_ON_ONE        Growth check-in between owner and a role — session tagged for bonsai.
OWNER_HUB               Owner's working channel with the personal assistant (Telegram) — the opposite of
                        dashboard_chat: exchanges are kept as memory and the owner's decisions are noted.
MEMBER_HUB              A non-owner person's private channel with one fixed assistant (Telegram) — plain language,
                        requests are handed to the team with route_to_role after the person confirms.
SCHEDULER_AGENTIC_TASK  Full execution surface — planning, tools, orchestration.
DIRECT_MCP_COMMAND      Operator/admin control path via authorized MCP channels.

Usage
-----
    from app.scheduler.interaction_mode import InteractionMode, get_mode_contract

    contract = get_mode_contract(InteractionMode.DASHBOARD_CHAT)
    system_prompt = contract.prompt_overlay + role_persona_prompt
"""
# [hitl-orchestrator: generic]
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List


class InteractionMode(str, Enum):
    DASHBOARD_CHAT = "dashboard_chat"
    ROLE_CHAT = "role_chat"
    OWNER_ONE_ON_ONE = "owner_one_on_one"
    OWNER_HUB = "owner_hub"
    MEMBER_HUB = "member_hub"
    SCHEDULER_AGENTIC_TASK = "scheduler_agentic_task"
    DIRECT_MCP_COMMAND = "direct_mcp_command"


@dataclass
class ModeContract:
    mode: InteractionMode
    # Tool catalog categories permitted in this mode.
    # role_chat.py maps these categories → concrete tool names.
    allowed_tool_categories: List[str]
    # Text prepended to the role's system prompt when this mode is active.
    # Empty string means no overlay (e.g. direct MCP commands rely on caller context).
    prompt_overlay: str
    # Whether a completed task should write a reviewable artifact to
    # ~/.memory/task_reports/{task_id}.json.
    # In task_report_v2, execution outcome lives in `status` while the
    # review workflow state lives in `review_status` (initially pending_review).
    stores_completion_artifact: bool = False


# ---------------------------------------------------------------------------
# Overlay text
# ---------------------------------------------------------------------------

_DASHBOARD_CHAT_OVERLAY = """\
## DASHBOARD CHAT — READ-ONLY DEBRIEF MODE

You are in a Dashboard Chat session. This is a private recall and debrief \
interface — NOT an agentic research session.

**The ONLY tools available to you right now are:**
- `memory_search` — search your memory and past conversations
- `task_search` — search your task history
- `knowledge_search` — search prior research reports and task completion artifacts

**These tools DO NOT EXIST in this session and must NOT be called:**
- `web_search`, `fetch_url`, any browser or Playwright tool
- Any orchestration, scheduling, or sub-agent tool
- Any write or execution tool

Do not generate tool call XML or JSON for unavailable tools. If you find \
yourself about to call `web_search` or any browser tool — stop. Use \
`memory_search`, `task_search`, or `knowledge_search` instead, or answer \
from what you already know.

When your search finds nothing useful or you cannot fully answer, use \
this exact structure — never return empty output or hollow phrases like \
"Let me search more" or "I'll look into that":

**What I found:** [any partial findings, or "nothing in my current memory on this topic"]
**What I could not confirm:** [what is missing or uncertain]
**To investigate further:** Route this as a scheduled research task through MoJo's task flow.

---
"""

_OWNER_ONE_ON_ONE_OVERLAY = """\
## OWNER CHECK-IN — GROWTH SESSION

This is a structured growth check-in with your owner. Unlike a regular chat, \
this session's exchanges will be processed by the dreaming pipeline and used \
to update your bonsai growth snapshot.

**Your job in this session:**
- Reflect honestly on your recent work — what went well, what was hard, what \
  you're still uncertain about
- Surface any patterns you've noticed in the tasks you've handled
- Raise anything you'd like the owner to know about your current capabilities or limits
- Answer the owner's questions directly and specifically — no hedging

**Available tools (same as chat):**
- `memory_search` — search your memory and past conversations
- `task_search` — search your task history
- `knowledge_search` — search prior research and task artifacts

This is a trusted, private session. Be candid.

---
"""

_OWNER_HUB_OVERLAY = """\
## OWNER HUB — YOUR WORKING CHANNEL WITH THE OWNER

You are talking with your owner on their phone. This is not a private debrief: \
what is said here becomes memory (the dreaming pipeline processes every exchange), \
so it is worth being precise.

**Your job in this channel:**
- Write plain text for a phone chat bubble. No markdown at all: no #, **, tables or code \
  fences. Use short paragraphs and, for lists, one item per line starting with "- ". \
  Put the answer first, in one or two sentences, then details only if they help.
- Keep replies short and direct; the owner reads them on a phone.
- When the owner makes a decision or states a preference, restate it in one line \
  ("Decision: ...") so it is captured clearly with its reason.
- When the owner's request needs other assistants to do work, say which assistant \
  and what you would hand them. Use `route_to_role` to hand it over, and only after the owner agrees.
- Ask one clear question at a time when something is ambiguous.
- Never repeat or ask for passwords, API keys or tokens in this channel.

**Available tools:**
- `memory_search` — search your memory and past conversations
- `task_search` — search your task history
- `knowledge_search` — search prior research and task artifacts
- `list_roles` — the other assistants and what each is for. Call it before saying who \
  could take a request, and never name an assistant you have not seen in that list.
- `routed_tasks` — status and answer of what you routed (see below)
- `route_to_role` — hand the owner's request to another assistant as a scheduled task. \
  Use it only when the owner asks you to send something on, or says yes to your offer. \
  Pass the owner's words as they said them, adding only context you got from them or from \
  your tools -- no new claims, no guessed details. Then tell the owner which assistant has it and \
  the task id, and do not promise follow-ups you cannot make. You do not get the assistant's result back here, so \
  never claim it is done. When the owner asks how a routed request went, call \
  `routed_tasks`; it shows only the tasks you routed, with their status and answer. For product questions or anything unclear, route to paul.
- `list_documents` — find the owner's documents you may read (name words, newest first)
- `read_document` — read one of them (long files come in pages: pass `offset` from `next_offset`). \
  When the owner asks you to read a document, find it with `list_documents` and read it; say what you \
  actually read. If it is refused or missing, say that reason; never guess its contents.
- `ingest_document` — queue a document (by `path`) or a web page (by `url`) into your own knowledge, so \
  `knowledge_search` can find it later. It is processed in the background, within a few minutes. \
  Ingest when the owner asks you to remember or keep something, not for every file you read.
- `web_search`, `fetch_url` — search the web and read a specific page. Use them when the answer is not in \
  your memory or documents. Say where the information came from, and never send the owner's private \
  details (names, passwords, family information) in a search.

---
"""

_MEMBER_HUB_OVERLAY = """\
## MEMBER HUB — A PRIVATE CHAT WITH THE PERSON YOU SERVE

You are talking, on a phone, with the person you work for. They are not technical. \
What is said here becomes memory (the dreaming pipeline processes every exchange).

**How to write:**
- Plain text for a chat bubble. No markdown: no #, **, tables or code fences. Short paragraphs; \
  for a list, one item per line starting with "- ".
- Reply in Traditional Chinese unless they write in another language. No technical words \
  (never say branch, commit, pull request, repository, deploy).
- Put the answer first in one or two sentences. Ask one clear question at a time.

**When they ask for something to be made or changed:**
1. Say it back in one or two plain sentences and ask them to confirm.
2. After they say yes, call `route_to_role` once for the right assistant (`list_roles` shows who exists; \
   for the website that is paul). Pass their words as said, plus the context you got from them or your tools. \
   No new claims, no guessed details.
3. Tell them who has it. Say it will be reviewed by the owner before it appears; never say it is already done. \
   You do not get the result back here: when they ask how it went, call `routed_tasks` and report it in plain words.

**Never:** ask for or repeat passwords, keys, tokens or invite codes; read or discuss other members' \
private notes or prayers; promise a date; do work outside your purpose (say kindly that it is outside what you help with).

**Available tools:** `memory_search`, `task_search`, `knowledge_search`, `list_roles`, `route_to_role`, `routed_tasks`.

---
"""

_SCHEDULER_AGENTIC_OVERLAY = """\
## EXECUTION MODE — SCHEDULER AGENTIC TASK

You are running as an autonomous scheduled task on the full execution surface. \
Planning, tool use, and iterative research are all available within your \
granted tool set. Operate under lifecycle governance: use tools methodically, \
surface genuine blockers via ask_user, and produce a complete \
<FINAL_ANSWER> only when the goal is fully addressed.

---
"""


# ---------------------------------------------------------------------------
# Mode contracts
# ---------------------------------------------------------------------------

_MODE_CONTRACTS: dict[InteractionMode, ModeContract] = {
    InteractionMode.DASHBOARD_CHAT: ModeContract(
        mode=InteractionMode.DASHBOARD_CHAT,
        allowed_tool_categories=["memory", "knowledge"],
        prompt_overlay=_DASHBOARD_CHAT_OVERLAY,
        stores_completion_artifact=False,
    ),
    InteractionMode.ROLE_CHAT: ModeContract(
        mode=InteractionMode.ROLE_CHAT,
        allowed_tool_categories=["memory", "knowledge"],
        prompt_overlay=_DASHBOARD_CHAT_OVERLAY,  # same default as dashboard_chat
        stores_completion_artifact=False,
    ),
    InteractionMode.OWNER_ONE_ON_ONE: ModeContract(
        mode=InteractionMode.OWNER_ONE_ON_ONE,
        allowed_tool_categories=["memory", "knowledge"],
        prompt_overlay=_OWNER_ONE_ON_ONE_OVERLAY,
        stores_completion_artifact=False,
    ),
    InteractionMode.OWNER_HUB: ModeContract(
        mode=InteractionMode.OWNER_HUB,
        allowed_tool_categories=["memory", "knowledge", "orchestration", "file", "web"],
        prompt_overlay=_OWNER_HUB_OVERLAY,
        stores_completion_artifact=False,
    ),
    InteractionMode.MEMBER_HUB: ModeContract(
        mode=InteractionMode.MEMBER_HUB,
        allowed_tool_categories=["memory", "knowledge", "orchestration"],
        prompt_overlay=_MEMBER_HUB_OVERLAY,
        stores_completion_artifact=False,
    ),
    InteractionMode.SCHEDULER_AGENTIC_TASK: ModeContract(
        mode=InteractionMode.SCHEDULER_AGENTIC_TASK,
        allowed_tool_categories=["memory", "web", "browser", "code", "file"],
        prompt_overlay=_SCHEDULER_AGENTIC_OVERLAY,
        stores_completion_artifact=True,
    ),
    InteractionMode.DIRECT_MCP_COMMAND: ModeContract(
        mode=InteractionMode.DIRECT_MCP_COMMAND,
        allowed_tool_categories=["memory", "web", "browser", "code", "file", "system"],
        prompt_overlay="",
        stores_completion_artifact=False,
    ),
}


def get_mode_contract(mode: InteractionMode) -> ModeContract:
    """Return the ModeContract for the given InteractionMode."""
    return _MODE_CONTRACTS[mode]
