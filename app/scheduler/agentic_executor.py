"""
Agentic Executor

Autonomous think-act loop that drives LLM conversations to completion
using resources from the ResourceManager.
"""
# [mojo-integration]

import asyncio
import inspect
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

from app.scheduler.action_ledger import REFUSAL_MARKER, ActionLedger, too_often_error
from app.scheduler.models import Task, TaskResult
from app.scheduler.log_util import emit
from app.scheduler.resource_pool import LLMResource, ResourceManager, ResourceTier
from app.scheduler.session_storage import SessionMessage, SessionStorage, TaskSession
from app.scheduler.planning_prompt_manager import PlanningPromptManager
from app.scheduler.capability_registry import CapabilityRegistry
from app.scheduler.safety_policy import SafetyPolicy
from app.scheduler.security_gate import SecurityGate, Decision as SecurityDecision
from app.scheduler.interaction_mode import InteractionMode, get_mode_contract
from app.roles.owner_context import load_owner_profile, infer_context_tier, build_owner_context_slice
from app.scheduler.capability_resolver import CapabilityResolver
from app.scheduler.role_template_engine import RoleTemplateEngine
from app.scheduler.capability_gap_checker import CapabilityGapChecker
from app.scheduler.intent_class_preflight import (
    evaluate_intent_class_preflight,
    provider_health_from_tools,
)

# Per-execution isolated state.  Each scheduler task runs as a separate
# asyncio.Task (via asyncio.create_task), so ContextVars give automatic
# per-task isolation with no locks and no dict lookups.
_cv_waiting_q:       ContextVar = ContextVar("exec_waiting_q",       default=None)
_cv_waiting_c:       ContextVar = ContextVar("exec_waiting_c",       default=None)
from app.scheduler.exec_context import (
    cv_gate_pending as _cv_gate_pending,
    cv_dispatch_blocked as _cv_dispatch_blocked,
    # task_id/role_id/enabled_tools/dispatch_depth live in exec_context.py, not
    # declared here, because capability_registry.py also needs them (dispatch_
    # subtask parent linkage, the depth cap, role-scoped memory_search, and the
    # tool allowlist check) and can't import agentic_executor.py without a
    # circular import. See exec_context.py's module docstring and
    # ~/.memory/research/scheduler_concurrency_context_race_2607.md.
    cv_task_id as _cv_task_id,
    cv_dispatch_depth as _cv_dispatch_depth,
    cv_role_id as _cv_role_id,
    cv_enabled_tools as _cv_enabled_tools,
)
_cv_tool_calls:      ContextVar = ContextVar("exec_tool_calls",      default=0)
_cv_consec_notool:   ContextVar = ContextVar("exec_consec_notool",   default=0)
_cv_budget_ext:      ContextVar = ContextVar("exec_budget_ext",      default=0)
_cv_duration_ext:    ContextVar = ContextVar("exec_duration_ext",    default=0.0)
_cv_exhausts_ask:    ContextVar = ContextVar("exec_exhausts_ask",    default=False)
_cv_requires_tool:   ContextVar = ContextVar("exec_requires_tool",   default=True)
# Bug found live 2026-08-25 (Rebecca, task rebecca_agent_boundary_research_2608):
# her task goal and her own role's "Deliver" workflow stage both said to
# write findings to memory/a file before finishing -- a prompt-level
# instruction with nothing enforcing it. She produced a <FINAL_ANSWER> and
# stopped without ever calling write_file or add_conversation; the task
# was accepted as a success anyway, and the "durable research" the task
# existed to produce simply didn't exist. Mirrors the existing
# requires_tool_use guard (behavior_rules-driven, checked before accepting
# a final answer) but for a configurable set of *specific* tool names
# rather than "any tool at all".
_cv_requires_deliverable:      ContextVar = ContextVar("exec_requires_deliverable",      default=())
_cv_deliverable_tools_called:  ContextVar = ContextVar("exec_deliverable_tools_called",  default=frozenset())
# State-changing tool calls and their failures, so a final answer cannot claim success over a failed one
# (see app/scheduler/action_ledger.py). None outside a running task.
_cv_action_ledger:             ContextVar = ContextVar("exec_action_ledger",             default=None)

# Tools whose output commonly bloats context (bash stdout, file reads).
# Results longer than this cap are truncated before being added to messages.
_TOOL_OUTPUT_CAP_CHARS = 4000
# Every other tool (e.g. playwright__browser_evaluate dumping a whole page, 2026-10-25: one result pushed the
# context to ~450k tokens and both MiniMax and GLM refused the call) gets a much larger cap, still explicit.
_TOOL_OUTPUT_CAP_ANY_CHARS = 100_000
_TOOL_OUTPUT_LARGE_TOOLS = {"bash_exec", "read_file", "file_read", "list_files", "search_in_files"}

# Smoke-only tool definitions. These are intentionally kept out of the normal
# builtin tool surface and are only injected for internal smoke-test tasks.
SMOKE_ONLY_TOOLS = {
    "smoke_lookup": {
        "type": "function",
        "function": {
            "name": "smoke_lookup",
            "description": (
                "Look up a deterministic smoke-test token by key. "
                "Available keys include alpha/beta/gamma/delta and plan_red/plan_blue/plan_green."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Lookup key, e.g. 'alpha'.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    "smoke_compare": {
        "type": "function",
        "function": {
            "name": "smoke_compare",
            "description": (
                "Evaluate a named project option (A/B/C/D) against the canonical constraints "
                "(reliability=high AND speed=fast). Returns properties and pass/fail verdict."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "option": {
                        "type": "string",
                        "description": "Project option label: 'A', 'B', 'C', or 'D'.",
                    },
                },
                "required": ["option"],
            },
        },
    },
    "smoke_fail_once": {
        "type": "function",
        "function": {
            "name": "smoke_fail_once",
            "description": (
                "Fails on the first call for a given key and succeeds on the second call. "
                "Used only by internal smoke tests to validate retry behavior."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "description": "Retry test key, e.g. 'test'.",
                    },
                },
                "required": ["key"],
            },
        },
    },
    "smoke_dispatch": {
        "type": "function",
        "function": {
            "name": "smoke_dispatch",
            "description": (
                "Dispatch a sub-task to a sub-role and return its result. "
                "Mirrors the production dispatch_subtask tool but returns a deterministic "
                "canned result for smoke testing. The goal MUST include a 'Done when:' "
                "clause and a 'Verify by:' clause or it is rejected by the spec quality gate."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "role_id": {
                        "type": "string",
                        "description": "Sub-role to dispatch to, e.g. 'researcher'.",
                    },
                    "goal": {
                        "type": "string",
                        "description": (
                            "The sub-task goal. Must be spec-gate-compliant: include a "
                            "'Done when:' completion clause and a 'Verify by:' acceptance clause."
                        ),
                    },
                },
                "required": ["goal"],
            },
        },
    },
}




def _to_lean_openai_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Strip nonessential schema description/default fields from OpenAI tool defs."""
    import copy

    def _strip_schema(node: Any) -> Any:
        if isinstance(node, dict):
            out = {}
            for key, value in node.items():
                if key in {"description", "default"}:
                    continue
                out[key] = _strip_schema(value)
            return out
        if isinstance(node, list):
            return [_strip_schema(v) for v in node]
        return node

    lean_tools: List[Dict[str, Any]] = []
    for tool in tools:
        lean = copy.deepcopy(tool)
        fn = lean.get("function", {})
        desc = fn.get("description")
        if isinstance(desc, str):
            fn["description"] = desc.split("\n", 1)[0]
        if "parameters" in fn:
            fn["parameters"] = _strip_schema(fn["parameters"])
        lean_tools.append(lean)
    return lean_tools

def _estimate_tokens(messages: List[Dict]) -> int:
    """Fast token estimate: ~4 chars per token + 10 overhead per message."""
    total = 0
    for m in messages:
        content = m.get("content") or ""
        if isinstance(content, list):
            content = " ".join(
                c.get("text", "") for c in content if isinstance(c, dict)
            )
        total += len(str(content)) // 4 + 10
        for tc in m.get("tool_calls", []):
            total += len(json.dumps(tc)) // 4 + 5
    return total


def _extract_xml_tool_calls(text: str) -> List[Dict]:
    """
    Detect and parse XML-format tool calls that leaked into response text.

    Qwen (and some local models) occasionally output tool call markup as plain
    text instead of using the function-call API.  Two patterns are handled:

    Pattern A — Qwen internal format (jinja template leak):
        <tool_call>
        <function=tool_name>
        <parameter=arg_name>value</parameter>
        </function>
        </tool_call>

    Pattern B — bare tag format:
        <tool_name>
        <arg_name>value</arg_name>
        </tool_name>
        (only matched when tool_name is a known common tool name)

    Returns a list in the same shape as message["tool_calls"] so the executor
    can treat them identically to real function calls.  Returns [] if nothing found.
    """
    import re as _re
    import json as _json
    import uuid as _uuid

    results = []

    # Pattern A: <tool_call>...<function=name>...</function></tool_call>
    tc_blocks = _re.findall(
        r"<tool_call>(.*?)</tool_call>", text, _re.DOTALL | _re.IGNORECASE
    )
    for block in tc_blocks:
        fn_match = _re.search(
            r"<function=([^>]+)>(.*?)</function>", block, _re.DOTALL | _re.IGNORECASE
        )
        if not fn_match:
            continue
        fn_name = fn_match.group(1).strip()
        fn_body = fn_match.group(2)
        params = {}
        for pm in _re.finditer(
            r"<parameter=([^>]+)>(.*?)</parameter>", fn_body, _re.DOTALL | _re.IGNORECASE
        ):
            params[pm.group(1).strip()] = pm.group(2).strip()
        results.append({
            "id": f"xml_{_uuid.uuid4().hex[:8]}",
            "type": "function",
            "function": {"name": fn_name, "arguments": _json.dumps(params)},
        })

    # Pattern B: bare <tool_name>...</tool_name> — only for known tools to avoid
    # false positives on FINAL_ANSWER tags, think tags, etc.
    _KNOWN_TOOL_TAGS = {
        "write_file", "read_file", "bash_exec", "web_search", "fetch_url",
        "memory_search", "add_conversation", "list_files", "search_in_files",
    }
    if not results:
        for tool_name in _KNOWN_TOOL_TAGS:
            pattern = _re.compile(
                rf"<{_re.escape(tool_name)}>(.*?)</{_re.escape(tool_name)}>",
                _re.DOTALL | _re.IGNORECASE,
            )
            for m in pattern.finditer(text):
                body = m.group(1)
                params = {}
                for pm in _re.finditer(r"<([^/][^>]*)>(.*?)</\1>", body, _re.DOTALL):
                    params[pm.group(1).strip()] = pm.group(2).strip()
                if params:
                    results.append({
                        "id": f"xml_{_uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {"name": tool_name, "arguments": _json.dumps(params)},
                    })

    return results


def _cap_tool_output(fn_name: str, result_str: str) -> str:
    """Cut an oversized tool result, saying so in the text: shell/file tools at 4k chars, every other tool at 100k."""
    cap = _TOOL_OUTPUT_CAP_CHARS if fn_name in _TOOL_OUTPUT_LARGE_TOOLS else _TOOL_OUTPUT_CAP_ANY_CHARS
    if len(result_str) <= cap:
        return result_str
    return result_str[:cap] + f'... [truncated {len(result_str) - cap} chars by context guard]'


def _trim_to_context_budget(
    messages: List[Dict],
    input_budget: int,
) -> tuple:
    """Trim middle messages until estimated tokens fit within input_budget.

    Protected: system prompt (index 0), first user/goal message (index 1),
    and the last 4 messages. Everything in between is dropped oldest-first.

    Returns (trimmed_messages, was_trimmed).
    """
    if _estimate_tokens(messages) <= input_budget:
        return messages, False

    protected_head = messages[:2]
    protected_tail = messages[-4:] if len(messages) > 6 else messages[2:]
    trimmable = messages[2: len(messages) - 4] if len(messages) > 6 else []

    while trimmable and _estimate_tokens(protected_head + trimmable + protected_tail) > input_budget:
        trimmable.pop(0)

    return protected_head + trimmable + protected_tail, True


def _parse_final_answer_sections(text: str) -> Dict[str, Any]:
    """
    Extract structured sections from a FINAL_ANSWER that follows the contract:
      **Completed:** bullet list
      **Findings:** bullet list
      **Incomplete:** bullet list
      **Resume hint:** single line or bullet list

    Returns a dict with keys: completed, findings, incomplete, resume_hint.
    Any missing section is an empty list (or empty string for resume_hint).
    """
    section_keys = {
        "completed": re.compile(r"\*\*Completed[:\*]*\*\*", re.IGNORECASE),
        "findings": re.compile(r"\*\*Findings[:\*]*\*\*", re.IGNORECASE),
        "incomplete": re.compile(r"\*\*Incomplete[:\*]*\*\*", re.IGNORECASE),
        "resume_hint": re.compile(r"\*\*Resume hint[:\*]*\*\*", re.IGNORECASE),
    }
    ordered = ["completed", "findings", "incomplete", "resume_hint"]

    # Find start/end positions of each section header
    # positions[key] = (header_start, header_end) — content begins at header_end,
    # and the block for key ends at header_start of the next section.
    positions: Dict[str, tuple] = {}
    for key, pattern in section_keys.items():
        m = pattern.search(text)
        if m:
            positions[key] = (m.start(), m.end())

    result: Dict[str, Any] = {k: [] for k in ordered}
    result["resume_hint"] = ""

    for i, key in enumerate(ordered):
        if key not in positions:
            continue
        _hdr_start, content_start = positions[key]
        # End = START of the next section header (not its end), so the header
        # text of the next section is never included in this block.
        end = len(text)
        for other in ordered[i + 1:]:
            if other in positions and positions[other][0] > content_start:
                end = min(end, positions[other][0])
                break
        block = text[content_start:end].strip()
        if key == "resume_hint":
            # Single value — strip bullet marker if present
            result["resume_hint"] = re.sub(r"^[-*•]\s*", "", block.split("\n")[0]).strip()
        else:
            bullets = []
            for line in block.splitlines():
                line = line.strip()
                if not line:
                    continue
                # Accept bullet-prefixed lines (-, *, •, digit+dot)
                if re.match(r"^[-•]|^\d+\.", line):
                    bullets.append(re.sub(r"^[-•\d.]\s*", "", line).strip())
                elif not line.startswith("*"):
                    # Paragraph-style line (no bullet prefix, not a markdown bold marker)
                    bullets.append(line)
            result[key] = bullets

    return result


DEFAULT_SYSTEM_PROMPT = """\
You are an autonomous assistant running as a scheduled task. Your owner can help \
if you hit a blocker you cannot resolve on your own.

Think step by step. When you have completed the goal, wrap your final answer in \
<FINAL_ANSWER> tags like this:

<FINAL_ANSWER>
Your complete answer here.
</FINAL_ANSWER>

If you need more steps to reach the answer, continue reasoning. \
Do not use FINAL_ANSWER until you are confident the goal is fully addressed.

You may have tools available. Use them when needed to gather information.

If you encounter an unresolvable blocker — a required tool is unavailable, you need \
information only the owner has, or a decision requires human judgment — use ask_user \
to surface it. Do NOT use ask_user to report progress; only use it when genuinely stuck."""

# Tool definitions for the agentic loop - dynamically loaded from registry
BUILTIN_TOOLS = {
    "memory_search": {
        "type": "function",
        "function": {
            "name": "memory_search",
            "description": "Search the user's memory (conversations, documents, knowledge base) for relevant context.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query to find relevant context",
                    },
                },
                "required": ["query"],
            },
        },
    },
    "ask_user": {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Pause the task and surface a blocker to the owner (user). "
                "Use this when you cannot proceed without human help: a required tool is unavailable, "
                "you need information only the owner has, or a decision requires human judgment. "
                "Do NOT use this to report progress or status — only when genuinely blocked.\n\n"
                "IMPORTANT: If the owner must choose from specific options, pass them as the "
                "'choices' list — do NOT embed numbered options inside the question text. "
                "The choices list renders as clickable buttons in Discord/Telegram; "
                "text-embedded options do not."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The specific question or blocker to surface to the owner. Do not embed choice options as numbered text here — use the 'choices' parameter instead.",
                    },
                    "choices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of answer options to present as buttons (e.g. ['Option A', 'Option B', 'Cancel']). Always use this instead of listing options inside the question text.",
                    },
                },
                "required": ["question"],
            },
        },
    },
    # Individual browser tools — Qwen handles one-tool-one-action better than enum dispatch.
    # These all route through _execute_browser_facade which calls the playwright MCP server.
    "browser_navigate": {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": "Open a URL in the headless browser. Call before any page interactions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full URL to navigate to."},
                },
                "required": ["url"],
            },
        },
    },
    "browser_snapshot": {
        "type": "function",
        "function": {
            "name": "browser_snapshot",
            "description": (
                "Get an accessibility snapshot of the current page — text content, "
                "element roles, and refs. Use this BEFORE clicking or typing to find "
                "the correct selector/ref for the target element."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "browser_screenshot": {
        "type": "function",
        "function": {
            "name": "browser_screenshot",
            "description": "Take a visual screenshot of the current page. Use to verify page state visually.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    "browser_click": {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": (
                "Click an element on the page. "
                "Use the 'ref' value from browser_snapshot output (e.g. ref='e21'). "
                "Also provide 'element' as a short human description of what you're clicking."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref":     {"type": "string", "description": "Element ref from browser_snapshot (e.g. 'e21')."},
                    "element": {"type": "string", "description": "Human description of the element (e.g. 'Login button')."},
                },
                "required": ["ref"],
            },
        },
    },
    "browser_type": {
        "type": "function",
        "function": {
            "name": "browser_type",
            "description": (
                "Type text into an input field. "
                "Use the 'ref' value from browser_snapshot output (e.g. ref='e16'). "
                "Also provide 'element' as a short human description of the field."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "ref":     {"type": "string", "description": "Element ref from browser_snapshot (e.g. 'e16')."},
                    "element": {"type": "string", "description": "Human description of the input (e.g. 'Username field')."},
                    "text":    {"type": "string", "description": "Text to type into the field."},
                },
                "required": ["ref", "text"],
            },
        },
    },
    "browser_press_key": {
        "type": "function",
        "function": {
            "name": "browser_press_key",
            "description": "Press a keyboard key (e.g. Enter to submit a form, Tab to move focus, Escape to dismiss).",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Key name: 'Enter', 'Tab', 'Escape', 'Space', etc."},
                },
                "required": ["key"],
            },
        },
    },
    "google_calendar_list": {
        "type": "function",
        "function": {
            "name": "google_calendar_list",
            "description": (
                "List events from Google Calendar for a given date range. "
                "Use to check Alex's schedule for today, this week, or any date range. "
                "Returns event titles, start/end times, and descriptions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start of date range. ISO date or datetime, e.g. '2026-04-02' or '2026-04-02T00:00:00'.",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End of date range (exclusive). ISO date or datetime, e.g. '2026-04-09'.",
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "Calendar to read from. Default: 'primary' (Alex's main calendar).",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of events to return. Default: 20.",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    "google_calendar_create": {
        "type": "function",
        "function": {
            "name": "google_calendar_create",
            "description": (
                "Create a new event on Google Calendar. "
                "Only use for the ops calendar (MoJo operational tasks) unless Alex explicitly "
                "asks for an event on his primary calendar."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Event title/summary."},
                    "start_at": {"type": "string", "description": "Event start as ISO datetime, e.g. '2026-04-03T10:00:00'."},
                    "end_at": {"type": "string", "description": "Event end as ISO datetime. Optional — uses duration_minutes if absent."},
                    "details": {"type": "string", "description": "Event description or notes."},
                    "calendar_id": {
                        "type": "string",
                        "description": "Calendar to write to. Default: 'primary'. Use 'mojo_assistant_ops' for operational tasks.",
                    },
                    "timezone": {"type": "string", "description": "Timezone, e.g. 'Asia/Taipei'. Default: 'Asia/Taipei'."},
                    "duration_minutes": {"type": "integer", "description": "Duration in minutes if end_at not provided. Default: 30."},
                },
                "required": ["title", "start_at"],
            },
        },
    },
}

CONTINUE_PROMPT = (
    "Continue working toward the goal. "
    "If you are done, provide your answer inside <FINAL_ANSWER> tags."
)

NEAR_LIMIT_PROMPT = (
    "⚠ ITERATION BUDGET WARNING: You are on iteration {current} of {max} — only {remaining} iteration(s) left.\n\n"
    "Pick exactly one option:\n\n"
    "**Option A — Task is complete:** produce <FINAL_ANSWER> now.\n\n"
    "**Option B — Task is NOT complete:** write this exact text:\n"
    "  BUDGET_EXTENSION_REQUEST: Need N more iterations. Done: [what you finished]. Remaining: [what's left].\n"
    "  The system will grant more cycles automatically.\n\n"
    "Do NOT produce a partial FINAL_ANSWER if you are not done. Write Option B text instead."
)

_BUDGET_EXTENSION_PREFIX = "BUDGET_EXTENSION_REQUEST:"
_BUDGET_EXTENSION_MAX_GRANT = 20  # cap per extension to avoid runaway loops

# Bug found live 2026-08-25 (Rebecca, task rebecca_agent_boundary_research_2608):
# a BUDGET_EXTENSION_REQUEST grants more max_iterations but the wall-clock
# max_duration cap (default 300s, see max_duration = config.get(...) below)
# was never extended alongside it -- the extension was granted, the loop
# said "continue your work", and then the very next elapsed-time check
# killed the task anyway. Failed 3/3 retries this way: the agent was doing
# real, correct work (real web research, a genuine paper fetched) and was
# never actually given the time the granted iterations implied it could use.
# Each granted iteration gets this many additional wall-clock seconds too,
# applied via _cv_duration_ext the same way _cv_budget_ext extends
# max_iterations. Value matches the slower end of iterations observed in
# that incident (web_search + fetch_url pairs ran 20-32s; the first
# iteration's double memory_search ran 79s) with headroom.
_SECONDS_PER_EXTENDED_ITERATION = 90.0


from app.scheduler.task_local import TaskLocal


QUEUE_WAIT_MAX_SECONDS = 1200  # longest a call may wait for a free request slot on its model


class ExecClassifierError(RuntimeError):
    """The exec-need classifier could not give a clear YES/NO."""


class AgenticExecutor:
    """Executes agentic tasks via an autonomous LLM think-act loop."""

    # Per-task state on a shared, concurrently used executor: each asyncio task sees only its own value.
    _role_id = TaskLocal(None)
    _policy_monitor = TaskLocal(None)
    _data_boundary = TaskLocal(None)
    _enabled_tool_names = TaskLocal(None)
    _tool_calls_made = TaskLocal(0)

    def __init__(
        self,
        resource_manager: ResourceManager,
        logger: Optional[Any] = None,
        memory_service: Optional[Any] = None,
        mcp_client_manager: Optional[Any] = None,
        scheduler: Optional[Any] = None,
    ) -> None:
        self._rm = resource_manager
        self._logger = logger
        self._memory_service = memory_service
        self._session_storage = SessionStorage()
        self._planning_manager = PlanningPromptManager()
        self._tool_registry = CapabilityRegistry()
        self._tool_registry.set_memory_service(memory_service)
        from app.scheduler.mcp_client_manager import MCPClientManager
        self._mcp_client_manager = mcp_client_manager if mcp_client_manager is not None else MCPClientManager()
        self._tool_registry.set_mcp_client_manager(self._mcp_client_manager)
        if scheduler is not None:
            self._tool_registry.set_scheduler(scheduler)
        self._mcp_tools_discovered = False
        self._policy = SafetyPolicy()
        self._gate = SecurityGate(safety_policy=self._policy)
        self._capability_resolver = CapabilityResolver()
        self._role_template_engine = RoleTemplateEngine()
        self._gap_checker = CapabilityGapChecker()
        self._openrouter_model_cache: Dict[str, Dict[str, Any]] = {}
        self._openrouter_model_cache_ttl_seconds = 600

        # Behavioral security layer (v1.3.0)
        from app.scheduler.security.behavioral_monitor import BehavioralMonitor
        from app.scheduler.security.containment_engine import ContainmentEngine
        self._behavioral_monitor = BehavioralMonitor()
        self._containment_engine = ContainmentEngine()

    def _log(self, message: str, level: str = "info"):
        emit(self._logger, "AgenticExecutor", message, level)

    async def _classify_needs_exec(
        self, goal: str, tier_preference: List[ResourceTier], pinned_resource_id: Optional[str] = None
    ) -> tuple[bool, str]:
        """LLM classifier: does this goal require shell/terminal execution?

        Used by the capability gap check to catch structural signals (backtick
        commands, pipeline syntax) that regex can't reliably distinguish from
        technical writing (Python signatures, markdown tables).

        Model: scheduler_config.json "exec_classifier": {"resource_id": "<pool id>"} pins a small
        classification model; without it the task's own resource is used (the one it is pinned to,
        else its tiers), so the goal goes only where the task itself is about to go. A configured resource that is unavailable is an error, not
        a reason to use another one.

        Returns (needs_exec, one_sentence_reason). Raises ExecClassifierError when no clear label
        could be obtained: the caller pauses the task with that reason, it never assumes "no".
        """
        from app.config.config_loader import load_layered_json_config
        cfg = (load_layered_json_config("config/scheduler_config.json") or {}).get("exec_classifier") or {}
        resource_id = cfg.get("resource_id")
        if resource_id:
            resource = self._rm.acquire_by_id(resource_id)
            if resource is None:
                raise ExecClassifierError(f"the configured classifier resource {resource_id!r} is unavailable")
        elif pinned_resource_id:
            resource = self._rm.acquire_by_id(pinned_resource_id)
            if resource is None:
                raise ExecClassifierError(f"the task's pinned resource {pinned_resource_id!r} is unavailable")
        else:
            tiers = self._apply_data_boundary_to_tiers(list(tier_preference), self._data_boundary.get("allowed_tiers"))
            resource = self._rm.acquire(tier_preference=tiers)
            if resource is None:
                raise ExecClassifierError(
                    f"no resource available for the check ({self._rm.rejection_summary(tiers)})")
        messages = [
            {"role": "system", "content": (
                "You are a task intent classifier. "
                "Determine whether a task goal requires executing shell commands, "
                "running scripts, or using a terminal to accomplish its objective. "
                "Describing shell commands in an analysis does NOT count — only flag "
                "goals that NEED actual execution. A goal that says tools are out of scope, or only asks "
                "for a written answer, needs no shell. Reading, writing or listing files with file tools "
                "(read_file, write_file, list_files), searching memory or knowledge, and fetching web pages "
                "are not shell use either; a shell is needed only to run a command, program or script, or "
                "to inspect the machine itself. "
                "Reply with exactly one of the labels NEEDS_SHELL or NO_SHELL, then a dash and one "
                "sentence explaining why.")},
            {"role": "user", "content": f"Goal: {goal[:800]}"},
        ]
        try:
            _t0 = time.time()
            data = await self._call_llm(resource, messages)
        except Exception as exc:
            self._rm.record_usage(resource.id, success=False, error_message=str(exc), task_class="scheduler.classifier")
            raise ExecClassifierError(f"{resource.id} failed: {exc}") from exc
        self._rm.record_usage(resource.id, success=True, token_usage=data.get("usage"),
                              model_served=data.get("_selected_model") or resource.model,
                              duration_ms=(time.time() - _t0) * 1000, task_class="scheduler.classifier")
        reply = ((data["choices"][0].get("message") or {}).get("content") or "").strip()
        if "</think>" in reply:
            reply = reply.split("</think>", 1)[1].strip()
        verdict = re.match(r"\W*(NEEDS_SHELL|NO_SHELL)\b", reply, re.IGNORECASE)
        if not verdict:
            raise ExecClassifierError(f"{resource.id} did not answer NEEDS_SHELL or NO_SHELL: {reply[:80]!r}")
        return verdict.group(1).upper() == "NEEDS_SHELL", reply

    def _record(self, task_id: str, role: str, content: str, iteration: int, **kwargs: Any) -> None:
        """Append a message to the session log."""
        self._session_storage.append_message(
            task_id,
            SessionMessage(
                role=role,
                content=content,
                timestamp=datetime.now().isoformat(),
                iteration=iteration,
                **kwargs,
            ),
        )

    async def execute(self, task: Task) -> TaskResult:
        """
        Run the agentic loop for a task.

        Task config keys:
            goal (str): What the agent should accomplish.
            system_prompt (str, optional): Override default system prompt.
            max_iterations (int, optional): Max LLM round-trips (default from resources).
            context (dict, optional): Extra context injected into first user message.
            max_duration_seconds (int, optional): Wall-clock time budget.
            tier_preference (list[str], optional): Resource tier preference.
            resume_from_task_id (str, optional): Load previous session and continue.
            reply_to_question (str, optional): User reply injected after WAITING_FOR_INPUT resume.
        """
        # Per-execution state — stored in ContextVars so concurrent asyncio tasks
        # each get their own isolated copy (no cross-task contamination).
        _cv_waiting_q.set(None)
        _cv_waiting_c.set(None)
        _cv_gate_pending.set(False)
        _cv_dispatch_blocked.set(False)
        _cv_tool_calls.set(0)
        _cv_consec_notool.set(0)
        _cv_budget_ext.set(0)
        _cv_exhausts_ask.set(False)
        _cv_requires_tool.set(False)
        _cv_requires_deliverable.set(())
        _cv_deliverable_tools_called.set(frozenset())
        _cv_action_ledger.set(ActionLedger())
        _cv_task_id.set(task.id)
        self._tool_calls_made = 0
        # Propagate task context to registry for sub-agent dispatch linkage + role scoping
        _task_config = task.config or {}
        _task_role_id = _task_config.get("role_id")
        _task_available_tools = _task_config.get("available_tools") or None
        self._tool_registry.set_task_context(
            task.id,
            task.dispatch_depth,
            role_id=_task_role_id,
            available_tools=_task_available_tools,
        )

        config = task.config or {}
        goal = config.get("goal", "")
        if not goal:
            return TaskResult(
                success=False, error_message="Missing 'goal' in task config"
            )

        # Bug #4: detect negative user replies before running any more setup.
        # When the user replies "no" / "cancel" / "stop" to a budget-exhaustion or
        # security-gate HITL question the task should be permanently failed — not
        # resumed with the reply injected into the conversation.
        _early_reply = config.get("reply_to_question", "")
        if _early_reply and config.get("resume_from_task_id"):
            _early_reply_lower = (_early_reply or "").strip().lower()
            if _early_reply_lower in ("no", "cancel", "stop", "abort", "reject"):
                _pending_q = (task.pending_question or "").lower()
                _is_budget_ex = "iteration budget exhausted" in _pending_q
                _cancel_reason = (
                    "Iteration budget exhausted — user declined to extend."
                    if _is_budget_ex
                    else "User cancelled task."
                )
                self._log(f"Task {task.id} cancelled by user reply '{_early_reply}'")
                return TaskResult(success=False, error_message=_cancel_reason)

        # Load role personality if role_id is specified
        role_model_preference = None
        role_preferred_resource_id = None
        role_id = config.get("role_id")
        self._role_id = role_id  # make role_id available to tool dispatch
        _cv_role_id.set(role_id)
        from app.scheduler.policy_monitor import PolicyMonitor
        self._policy_monitor = PolicyMonitor(role_id=None, policy=None)
        if not role_id:
            self._log(
                f"DEPRECATION: assistant task {task.id} has no role_id. "
                "Assign a role via role_id — tasks without a role will be rejected in a future release.",
                level="warning",
            )
        self._data_boundary: dict = {}  # role-level data boundary constraints
        role = None  # populated below if role_id resolves
        if role_id:
            try:
                from app.roles.role_manager import RoleManager
                role = RoleManager().get(role_id)
                if role:
                    role_model_preference = role.get("model_preference")
                    self._policy_monitor = PolicyMonitor.from_role(role_id, role, task_id=task.id)
                    self._log(f"Loaded role: {role.get('name')} (id={role_id})")
                    # behavior_rules has two conventions in the wild: a dict of
                    # machine-readable control flags (paul.json:
                    # {"exhausts_tools_before_asking": true}) or a list of
                    # human-readable rule strings meant for the system prompt
                    # (security_sentinel.json, project_sentinel.json,
                    # portfolio_steward.json). Only the dict form carries control
                    # flags -- a list form crashed here with "'list' object has
                    # no attribute 'get'" (found live 2026-09-23, project_sentinel
                    # never successfully ran once because of it) since it was
                    # never meant to be read as flags. Normalize instead of
                    # assuming one convention.
                    behavior_rules = role.get("behavior_rules") or {}
                    if not isinstance(behavior_rules, dict):
                        behavior_rules = {}
                    _cv_exhausts_ask.set(behavior_rules.get(
                        "exhausts_tools_before_asking", False
                    ))
                    _cv_requires_tool.set(behavior_rules.get(
                        "requires_tool_use", True
                    ))
                    _cv_requires_deliverable.set(tuple(
                        behavior_rules.get("requires_tools_called_before_final", []) or ()
                    ))
                    # Pull expanded data_boundary from monitor (local_only expansion applied)
                    self._data_boundary = self._policy_monitor.data_boundary
                else:
                    msg = (
                        f"Role resolution failed for role_id='{role_id}'. "
                        "Agentic tasks require a valid role and must not fallback."
                    )
                    self._log(msg, level="error")
                    return TaskResult(success=False, error_message=msg)
            except Exception as e:
                msg = (
                    f"Role load failed for role_id='{role_id}': {e}. "
                    "Agentic tasks require a valid role and must not fallback."
                )
                self._log(msg, level="error")
                return TaskResult(success=False, error_message=msg)

        # Resolve model_preference into either a pinned resource ID or a
        # validated literal model override (see _resolve_model_preference
        # docstring for the community_host 400-Bad-Request incident this
        # guards against).
        role_preferred_resource_id, role_model_preference, _mp_warning = (
            self._resolve_model_preference(role_model_preference, self._rm._resources)
        )
        if role_preferred_resource_id:
            self._log(f"Role model_preference resolved as resource id: {role_preferred_resource_id}")
        if _mp_warning:
            self._log(f"Role '{role_id}': {_mp_warning}", level="warning")

        # Setup-time ceiling: validate available_tools against role policy
        available_tools = config.get("available_tools", [])
        if available_tools:
            violations = self._policy_monitor.validate_available_tools(available_tools)
            if violations:
                for v in violations:
                    self._log(f"Policy ceiling violation: {v}", "warning")

        # Load planning prompt — default to assistant_workflow when a role is active
        default_prompt = "assistant_workflow" if role_id else "agentic_planning"
        planning_prompt_name = config.get("planning_prompt", default_prompt)
        planning_prompt = self._planning_manager.get_prompt(
            planning_prompt_name, version="latest"
        )

        if planning_prompt:
            workflow_prompt = planning_prompt.content
            self._log(
                f"Using planning prompt: {planning_prompt_name} v{planning_prompt.version}"
            )
        else:
            if config.get("system_prompt") and not role_id:
                self._log(
                    f"DEPRECATION: task {task.id} uses inline system_prompt without role_id. "
                    "Create a role with role_create and pass role_id instead. "
                    "Inline system_prompt will be rejected in a future release.",
                    level="warning",
                )
            workflow_prompt = config.get("system_prompt", DEFAULT_SYSTEM_PROMPT)
            self._log(
                f"Using default system prompt (no planning prompt found: {planning_prompt_name})"
            )

        # Combine: mode overlay + role personality + workflow instructions.
        # Mode overlay is role-specific if defined in mode_overlays, else contract default.
        mode_contract = get_mode_contract(InteractionMode.SCHEDULER_AGENTIC_TASK)
        role_overlay = (role.get("mode_overlays") or {}).get(
            InteractionMode.SCHEDULER_AGENTIC_TASK.value
        ) if role else None
        mode_overlay = self._compose_mode_overlay(
            mode_contract.prompt_overlay,
            role_overlay,
        )

        # Resolve tool names: system defaults + role capabilities + runtime override.
        enabled_tool_names = self._capability_resolver.resolve(
            role,
            config.get("available_tools"),
            self._tool_registry,
            allow_smoke_tools=bool(config.get("_smoke_test")),
        )
        self._enabled_tool_names = enabled_tool_names
        _cv_enabled_tools.set(enabled_tool_names)

        # The early set_task_context() call above enforced the RAW config
        # available_tools (e.g. "+bash_exec") against literal tool names,
        # rejecting every call whenever +/- modifier syntax was used — the
        # exact syntax the sandbox auto-grant path (handlers/agentic.py) is
        # required to use to avoid clobbering a role's full capability set.
        # Re-apply with the resolved list so enforcement matches what the
        # LLM was actually told it has access to.
        self._tool_registry.set_task_context(
            task.id,
            task.dispatch_depth,
            role_id=role_id,
            available_tools=enabled_tool_names,
        )

        # Intent-class preflight (provider-agnostic contract gate).
        # If required intent classes are declared for this task, at least one
        # healthy provider must exist per class before execution can start.
        required_intent_classes = config.get("required_intent_classes") or []
        if required_intent_classes:
            provider_health = provider_health_from_tools(enabled_tool_names)
            preflight = evaluate_intent_class_preflight(required_intent_classes, provider_health)
            if not preflight.ok:
                report = preflight.to_dict()
                msg = (
                    "Intent-class preflight failed: "
                    + "; ".join(report.get("remediation") or [])
                )
                self._log(msg, level="error")
                return TaskResult(
                    success=False,
                    error_message=msg,
                    metrics={"intent_preflight": report},
                )

        from datetime import datetime, timezone
        _now = datetime.now(timezone.utc).astimezone()
        runtime_context = (
            f"## Runtime context\n"
            f"- Current date and time: {_now.strftime('%Y-%m-%d %H:%M %Z')}\n\n"
        )

        character_block = self._role_template_engine.build(role) if role else ""

        # Load workflow template based on agent_type
        workflow_template_block = ""
        if role:
            agent_type = role.get("agent_type")
            if agent_type:
                template = self._load_workflow_template(agent_type)
                if template:
                    workflow_template_block = self._build_workflow_template_prompt(template)
                    self._log(f"Loaded workflow template for agent_type={agent_type}")

        system_prompt = self._compose_system_prompt(
            mode_overlay, character_block, workflow_template_block, workflow_prompt, runtime_context)

        max_iterations = config.get("max_iterations", task.resources.max_iterations)
        max_duration = config.get(
            "max_duration_seconds",
            task.resources.max_duration_seconds or 900,
        )

        # Tier preference: task config > role resource_requirements > task resources > default
        role_resource_requirements = role.get("resource_requirements") if role else None
        tier_pref_raw = config.get("tier_preference", task.resources.tier_preference)
        if not tier_pref_raw and role_resource_requirements:
            tier_pref_raw = role_resource_requirements.get("tier")
        if tier_pref_raw:
            # Normalise: a bare string like "free" should become ["free"], not ["f","r","e","e"]
            if isinstance(tier_pref_raw, str):
                tier_pref_raw = [tier_pref_raw]
            tier_preference = [ResourceTier(t) for t in tier_pref_raw]
        else:
            tier_preference = [ResourceTier.FREE, ResourceTier.FREE_API]

        # Owner context — inject filtered slice based on tier and role-declared field list.
        _owner_profile = load_owner_profile()
        if _owner_profile:
            _context_tier = infer_context_tier(tier_preference)
            _owner_fields = role.get("owner_context_fields") if role else None
            try:
                _owner_slice = build_owner_context_slice(_owner_profile, _context_tier, _owner_fields)
            except TypeError as e:
                msg = (
                    f"Owner context build failed for task {task.id}: {e}. "
                    "Runtime must not fallback to legacy owner_context call signature."
                )
                self._log(msg, level="error")
                return TaskResult(success=False, error_message=msg)
            if _owner_slice:
                system_prompt = system_prompt + _owner_slice
                self._log(f"Owner context injected (tier={_context_tier}, fields={_owner_fields or 'all'})")

        # Lazy-connect external MCP servers and register their tools on first use.
        if not self._mcp_tools_discovered and self._mcp_client_manager.has_servers():
            try:
                import asyncio
                count = await self._mcp_client_manager.discover_and_register(self._tool_registry)
                self._mcp_tools_discovered = True
                if count:
                    self._log(f"Registered {count} tools from external MCP servers")
            except BaseException as e:
                msg = (
                    f"External MCP discovery failed for task {task.id}: {e}. "
                    "Agentic runtime must not continue after discovery failure."
                )
                self._log(msg, level="error")
                return TaskResult(success=False, error_message=msg)

        # Tool names already resolved above (before capability_summary build).
        # self._enabled_tool_names is set; nothing to re-resolve here.
        tool_defs = []

        smoke_tool_defs = SMOKE_ONLY_TOOLS if config.get("_smoke_test") else {}

        for tool_name in enabled_tool_names:
            # Check dynamic registry first
            tool = self._tool_registry.get_tool(tool_name)
            if tool:
                tool_defs.append(tool.to_openai_function())
            # Fallback to builtins
            elif tool_name in BUILTIN_TOOLS:
                tool_defs.append(BUILTIN_TOOLS[tool_name])
            elif tool_name in smoke_tool_defs:
                tool_defs.append(smoke_tool_defs[tool_name])

        if config.get("_tool_schema_mode") == "lean":
            tool_defs = _to_lean_openai_tools(tool_defs)

        # Shadow mode asks the engine whether the picked resource's MEASURED profile could serve this task.
        from app.scheduler import profile_demand as _profile_demand
        _profile_demand.set_demand({"needs_tools": True} if tool_defs else None)

        # --- Capability gap check (fresh starts only) ---
        # Phase 1: fast phrase-based check (no LLM, free).
        # Phase 2: LLM classifier for structural ambiguity (backtick commands,
        #          pipeline syntax) — only runs when no phrase blocker fires and
        #          exec coverage is missing.  Avoids regex false-positives on
        #          technical writing (Python signatures in backticks, markdown tables).
        # Both phases surface via ask_user (WAITING_FOR_INPUT) instead of hard-failing,
        # so the user can approve or add tools without losing the task.
        # A planning-only task executes nothing (ceiling L0), so the shell checks do not apply to it.
        _gap_resume_skip = config.get("resume_from_task_id") or config.get("planning_only")
        if not _gap_resume_skip:
            gap_result = self._gap_checker.check(goal, enabled_tool_names, role)
            for w in gap_result.warnings:
                self._log(f"CapabilityGapChecker warning: {w}", "warning")

            _needs_ask = False
            _ask_question = ""

            if gap_result.has_blockers:
                _needs_ask = True
                _ask_question = gap_result.ask_user_question()
                self._log(
                    f"CapabilityGapChecker phrase blocker for task {task.id}: "
                    f"{gap_result.blockers} — surfacing via ask_user",
                    "warning",
                )
            else:
                # Phase 2: LLM classifier for structural signals not caught by phrases.
                _exec_covered = self._gap_checker._infer_categories(enabled_tool_names)
                # A role that can dispatch_subtask hands shell work to a role that has one; that subtask is
                # checked on its own, so the planner is not blocked for lacking a shell it will never use.
                if ("terminal" not in _exec_covered and "exec" not in _exec_covered
                        and not self._gap_checker.can_delegate(enabled_tool_names)):
                    try:
                        _llm_needs_exec, _llm_reason = await self._classify_needs_exec(
                            goal, tier_preference, config.get("pinned_resource") or role_preferred_resource_id)
                    except ExecClassifierError as exc:
                        # No guess either way: the owner decides, with the reason in front of them.
                        _llm_needs_exec, _llm_reason = False, ""
                        _needs_ask = True
                        _ask_question = (
                            f"The check whether this goal needs a shell could not run: {exc}.\n\n"
                            "The role has no exec/terminal capability. Proceed without that check?"
                        )
                        self._log(f"Exec classifier could not run for task {task.id}: {exc} — "
                                  "surfacing via ask_user", "warning")
                    if _llm_needs_exec:
                        _needs_ask = True
                        _ask_question = (
                            f"The task goal appears to require shell or terminal execution "
                            f"({_llm_reason.strip()}), but the role has no exec/terminal capability.\n\n"
                            "Tip: add 'bash_exec' to available_tools to grant this, or proceed "
                            "anyway if the agent can accomplish the goal without shell access.\n\n"
                            "Proceed without shell capability?"
                        )
                        self._log(
                            f"CapabilityGapChecker LLM classifier flagged exec need for task "
                            f"{task.id}: {_llm_reason.strip()} — surfacing via ask_user",
                            "warning",
                        )

            if _needs_ask:
                task.pending_question = _ask_question
                # Persist a minimal session so `reply_to_task` can resume this task.
                # The scheduler always sets resume_from_task_id = task.id whenever a
                # task goes to waiting_for_input (see core.py's dispatch loop), but
                # without a saved session here, _load_resume_messages() below finds
                # nothing and resume hard-fails with "Resume session 'X' not found
                # ... Runtime must not fallback to fresh start." Every OTHER
                # waiting_for_input pause point in this method happens after the
                # session is created (line ~1188+), so only this fresh-start gap
                # check pause was missing one. Save a minimal system+goal session
                # now (skipping orient/lessons enrichment — acceptable since this
                # is just enough for resume to have something to append the user's
                # reply onto).
                _pause_session = TaskSession(
                    task_id=task.id,
                    status="waiting_for_input",
                    messages=[],
                    started_at=datetime.now().isoformat(),
                    metadata={"goal": goal, "max_iterations": max_iterations, "resume_from": None},
                )
                self._session_storage.save_session(_pause_session)
                self._record(task.id, "system", system_prompt, iteration=0)
                self._record(task.id, "user", f"Goal: {goal}", iteration=0)
                return TaskResult(
                    success=False,
                    waiting_for_input=_ask_question,
                    waiting_for_input_choices=["Proceed anyway", "Cancel task"],
                )

        # --- Resume support ---
        resume_from = config.get("resume_from_task_id")
        reply_to_question = config.pop("reply_to_question", None)
        # Reset SecurityGate danger budget only on fresh starts.
        # On resume (HITL reply or retry) the budget carries over so the gate
        # doesn't re-trigger immediately after the user says "continue".
        # Tasks that do heavy legitimate tool use (data ingestion, benchmarks)
        # can declare a higher budget via config key "danger_budget".
        if not resume_from:
            task_danger_budget = config.get("danger_budget")
            self._gate.reset_task(
                task.id,
                budget=int(task_danger_budget) if task_danger_budget else None,
            )
        elif resume_from and not config.get("reply_to_question"):
            # Resume from failed task (not HITL reply) — reset gate with extended budget
            task_danger_budget = config.get("danger_budget")
            self._gate.reset_task(
                task.id,
                budget=int(task_danger_budget) if task_danger_budget else None,
            )
            self._log(f"Gate reset on failed resume for task {task.id}")

        # The approved permission level travels with the task (fresh start and every resume).
        if config.get("permission_ceiling"):
            self._gate.set_ceiling(task.id, config["permission_ceiling"])

        if resume_from:
            messages, start_iteration = self._load_resume_messages(
                resume_from, system_prompt
            )
            if messages is None:
                msg = (
                    f"Resume session '{resume_from}' not found for task {task.id}. "
                    "Runtime must not fallback to fresh start for explicit resume requests."
                )
                self._log(msg, "error")
                return TaskResult(success=False, error_message=msg)
            if messages is not None and reply_to_question:
                # If the pause was a SecurityGate budget escalation and the user approved,
                # grant a budget extension so the gate doesn't immediately re-fire.
                # Detection uses task.pending_question (persisted in the scheduler DB)
                # so it survives executor restarts — no in-memory flag needed.
                # NOTE: negative replies are caught earlier (top of execute()) so we
                # only reach here when the reply is affirmative.
                _pending_q = (task.pending_question or "").lower()
                _is_gate_escalation = "danger budget exhausted" in _pending_q
                _reply_lower = (reply_to_question or "").strip().lower()

                if _is_gate_escalation and _reply_lower in ("continue", "yes", "ok", "proceed", "go"):
                    self._gate.grant_override(task.id)
                    self._log(
                        f"User override granted for task {task.id} — gate budget extended"
                    )

                # Resume after WAITING_FOR_INPUT: inject the user's reply
                messages.append(
                    {
                        "role": "user",
                        "content": f"User's reply: {reply_to_question}",
                    }
                )
                self._record(
                    task.id, "user",
                    f"User's reply: {reply_to_question}",
                    iteration=start_iteration,
                )
            elif messages is not None:
                # Normal resume after timeout/failure
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "The previous attempt ran out of time or failed. "
                            "Continue working toward the original goal. "
                            "If you are done, provide your answer inside <FINAL_ANSWER> tags."
                        ),
                    }
                )
        if not resume_from:
            start_iteration = 0
            # Build initial messages
            messages: List[Dict[str, str]] = [
                {"role": "system", "content": system_prompt},
            ]
            # ORIENT: search memory for relevant past procedures/context before the loop
            orient_block = ""
            if not resume_from:
                orient_block = await self._orient_from_memory(goal, role_id)

            # LEARN: inject relevant lessons from role's private lesson store
            lessons_block = ""
            if not resume_from and role_id:
                lessons_block = await self._inject_lessons(goal, role_id)

            # Build first user message with goal + optional context + orientation + lessons
            user_content = f"Goal: {goal}"
            context = config.get("context")
            if context:
                user_content += (
                    f"\n\nContext:\n{json.dumps(context, indent=2, default=str)}"
                )
            if orient_block:
                user_content += orient_block
            if lessons_block:
                user_content += lessons_block
            messages.append({"role": "user", "content": user_content})

        # --- Create session ---
        session = TaskSession(
            task_id=task.id,
            status="running",
            messages=[],
            started_at=datetime.now().isoformat(),
            metadata={
                "goal": goal,
                "max_iterations": max_iterations,
                "resume_from": resume_from,
            },
        )
        self._session_storage.save_session(session)

        # Record initial messages
        for msg in messages:
            role = msg.get("role", msg.get("type", "unknown"))
            content = msg.get("content", "")
            if isinstance(content, dict):
                content = json.dumps(content, default=str)
            self._record(task.id, role, content or "", iteration=0)

        iteration_log: List[Dict[str, Any]] = []
        start_time = time.time()
        final_answer: Optional[str] = None
        _context_trim_count: int = 0
        _last_resource_id: Optional[str] = None
        _last_used_model: Optional[str] = None
        _failed_resource_ids: set = set()  # skip recently-failed resources within this task

        self._log(
            f"Starting agentic loop for task {task.id} (max {max_iterations} iterations)"
        )

        iteration = 0
        time_budget_hit = False
        _deadline_extensions = 0
        _loop_last_sig: Optional[str] = None  # (tool_name, args_hash, result_prefix)
        _loop_consec: int = 0                 # consecutive identical tool call+result count
        while True:
            iteration += 1
            # Apply any budget extension granted by BUDGET_EXTENSION_REQUEST ask_user calls
            if _cv_budget_ext.get() > 0:
                _ext = _cv_budget_ext.get()
                max_iterations += _ext
                self._log(
                    f"Task {task.id}: budget extended +{_ext} "
                    f"iterations (new max: {max_iterations})"
                )
                _cv_budget_ext.set(0)
            if _cv_duration_ext.get() > 0:
                _dur_ext = _cv_duration_ext.get()
                max_duration += _dur_ext
                self._log(
                    f"Task {task.id}: time budget extended +{_dur_ext:.0f}s "
                    f"(new max: {max_duration:.0f}s)"
                )
                _cv_duration_ext.set(0.0)
            if iteration > max_iterations:
                break
            abs_iteration = start_iteration + iteration
            # Time spent in line for the model's request slot is not the task's own time.
            elapsed = time.time() - start_time - self._rm.queue_wait_s(task.id)
            if elapsed >= max_duration and config.get("deadline_review"):
                decision = await self._review_deadline(
                    task, config, goal, iteration_log, elapsed, max_duration,
                    _deadline_extensions, _last_resource_id,
                )
                self._record(
                    task.id, "system",
                    f"[deadline review @ {elapsed:.0f}s of {max_duration:.0f}s] "
                    f"{'EXTEND +%.0fs' % decision.seconds if decision.extend else 'STOP'} "
                    f"({decision.source}): {decision.reason}",
                    iteration=abs_iteration,
                )
                if decision.extend:
                    max_duration += decision.seconds
                    _deadline_extensions += 1
                    self._log(
                        f"Task {task.id}: deadline review extended the time budget by "
                        f"{decision.seconds:.0f}s to {max_duration:.0f}s -- {decision.reason}"
                    )
                else:
                    self._log(f"Task {task.id}: deadline review stopped the task -- {decision.reason}")
            if elapsed >= max_duration:
                self._log(
                    f"Task {task.id}: time budget exhausted at iteration {iteration}"
                )
                time_budget_hit = True
                self._session_storage.update_status(
                    task.id,
                    "timed_out",
                    error_message="Time budget exhausted",
                )
                break

            # Acquire a resource (dynamic policy can reorder tiers per iteration)
            iter_tiers, selection_reason = self._determine_tier_preference_for_iteration(
                base_tiers=tier_preference,
                goal=goal,
                config=config,
                iteration_log=iteration_log,
            )
            # Bug found live 2026-07-21: allowed_tiers (role data_boundary,
            # e.g. local_only roles like community_host restricted to
            # ['free']) was only checked AFTER a resource was already
            # acquired -- by then the task just fails outright instead of
            # ever considering an allowed resource. This is why
            # community_host had been unable to restart for 28+ days: every
            # attempt hit this failure. Filter here, before acquire() ever
            # sees a disallowed tier, so the boundary is enforced by
            # candidate selection, not by rejecting the outcome after the fact.
            iter_tiers = self._apply_data_boundary_to_tiers(iter_tiers, self._data_boundary.get("allowed_tiers"))
            pinned_resource_id = config.get("pinned_resource") or role_preferred_resource_id
            if pinned_resource_id:
                resource = self._rm.acquire_by_id(pinned_resource_id)
                if resource is None:
                    msg = (
                        f"Pinned resource '{pinned_resource_id}' unavailable for task {task.id}. "
                        "Runtime must not fallback to alternate resource selection."
                    )
                    self._log(msg, "error")
                    return TaskResult(success=False, error_message=msg)
                # Pinning bypasses acquire()'s LOAD_PENALTY entirely (that
                # penalty only applies to tier-preference-driven selection),
                # so a pin can silently force a cold load / VRAM thrashing
                # against whatever else is already resident -- found live
                # 2026-10-03 (rebecca_resource_platform_research_2610's
                # 1800s timeout, root-caused to exactly this). Pin semantics
                # are intentionally preserved (always use exactly this
                # resource) -- this only makes the risk visible in real time
                # instead of discoverable only by reading the session log
                # after the fact.
                if resource.type == "local" and pinned_resource_id not in self._rm.get_loaded_resource_ids():
                    self._log(
                        f"Task {task.id}: pinned resource '{pinned_resource_id}' is not "
                        "currently loaded -- this call may incur a cold model load or "
                        "VRAM contention with other resident models.",
                        "warning",
                    )
            elif role_resource_requirements:
                resource = self._rm.acquire_by_requirements(role_resource_requirements, exclude_ids=_failed_resource_ids)
                if resource is None:
                    msg = (
                        f"Resource requirements not satisfiable for task {task.id}: "
                        f"{role_resource_requirements}. Rejected: "
                        f"{self._rm.requirements_rejection_summary(role_resource_requirements, _failed_resource_ids)}. "
                        "Runtime must not fallback to tier-only acquire."
                    )
                    self._log(msg, "error")
                    return TaskResult(success=False, error_message=msg)
            else:
                # An explicit task-level tier pin that hides better-priority
                # resources must be justified (tier_restriction_reason) or the
                # task fails up front -- not after burning through the
                # resources the pin left visible.
                if "tier_preference" in config and not config.get("tier_restriction_reason"):
                    conflict = self._rm.find_tier_restriction_conflict(tier_preference)
                    if conflict:
                        msg = (
                            f"Task {task.id}: {conflict}. Fix the task's tier_preference, or set "
                            "config.tier_restriction_reason if the restriction is intentional."
                        )
                        self._log(msg, "error")
                        return TaskResult(success=False, error_message=msg)
                resource = self._rm.acquire(tier_preference=iter_tiers, exclude_ids=_failed_resource_ids)
            if resource is None:
                msg = (
                    f"No resource available for task {task.id} at iteration {iteration}. "
                    f"Rejected: {self._rm.rejection_summary(iter_tiers, exclude_ids=_failed_resource_ids)}. "
                    "Runtime must fail explicitly and must not retry fallback paths."
                )
                self._log(msg, "error")
                iteration_log.append(
                    {
                        "iteration": iteration,
                        "status": "no_resource",
                        "tier_preference": [t.value for t in iter_tiers],
                        "selection_reason": selection_reason,
                        "elapsed_s": round(time.time() - start_time, 1),
                    }
                )
                # LEARN: write lesson on resource exhaustion
                if role_id:
                    try:
                        await self._write_task_lesson(
                            task_id=task.id,
                            role_id=role_id,
                            goal=goal,
                            error_message=msg,
                            iteration_log=iteration_log,
                        )
                    except Exception:
                        pass
                return TaskResult(success=False, error_message=msg, metrics={"iteration_log": iteration_log})

            # Data boundary: enforce allowed_tiers constraint from role
            allowed_tiers = self._data_boundary.get("allowed_tiers")
            if allowed_tiers and resource.tier.value not in allowed_tiers:
                await self._emit_policy_violation(
                    task_id=task.id,
                    tool_name="<llm_resource>",
                    layer="data_boundary",
                    checker="data_boundary",
                    decision="block",
                    reason=(
                        f"Resource tier '{resource.tier.value}' is not permitted by this role "
                        f"(data_boundary.allowed_tiers={allowed_tiers})."
                    ),
                    severity="error",
                    metadata={"resource_tier": resource.tier.value, "allowed_tiers": allowed_tiers},
                )
                return TaskResult(
                    success=False,
                    error_message=(
                        f"Data boundary violation: resource tier '{resource.tier.value}' "
                        f"not in role's allowed_tiers {allowed_tiers}."
                    ),
                )

            # Context budget guard — trim history before it overflows the model window.
            _context_limit = getattr(resource, "context_limit", 32768)
            _output_limit  = getattr(resource, "output_limit", 8192)
            _input_limit   = getattr(resource, "input_limit", None)  # explicit cap if set
            _input_budget  = int((_input_limit or (_context_limit - _output_limit)) * 0.85)
            _estimated_tokens = _estimate_tokens(messages)
            messages, _was_trimmed = _trim_to_context_budget(messages, _input_budget)
            if _was_trimmed:
                _context_trim_count += 1
                self._log(
                    f"Context trim: ~{_estimated_tokens}t estimated, budget={_input_budget}t "
                    f"({_context_limit}t window). Oldest messages dropped.",
                    "warning",
                )

            # Call LLM
            # Only apply role_model_preference to local resources — applying a
            # local model name (e.g. "qwen/qwen3.5-35b-a3b") to a cloud API
            # provider (Gemini, Anthropic, OpenRouter) causes a guaranteed HTTP
            # error since those providers don't recognise the model ID.
            _model_override = role_model_preference if resource.type == "local" else None
            effective_model = _model_override or resource.model
            self._log(
                f"[{task.id}] Iteration {iteration}: calling {effective_model} via {resource.id} "
                f"(~{_estimate_tokens(messages)}t input)"
            )
            iter_start = time.time()
            try:
                response = await self._call_llm(
                    resource, messages, tools=tool_defs or None,
                    model_override=_model_override, owner=task.id,
                )
                self._rm.record_usage(resource.id, success=True, token_usage=response.get("usage"),
                                      model_served=response.get("_selected_model") or effective_model,
                                      duration_ms=(time.time() - iter_start) * 1000, task_class="scheduler.agentic")
                # Audit trail — log every non-free external boundary crossing
                if resource.tier.value != "free":
                    try:
                        from app.mcp.adapters.audit_log import append as _audit_append
                        usage = response.get("usage") or {}
                        _audit_append(
                            task_id=task.id,
                            role_id=role_id,
                            resource_id=resource.id,
                            resource_type=resource.type,
                            tier=resource.tier.value,
                            model=response.get("_selected_model", resource.model),
                            tokens_in=usage.get("prompt_tokens", 0),
                            tokens_out=usage.get("completion_tokens", 0),
                            tokens_total=usage.get("total_tokens", 0),
                        )
                    except Exception as audit_exc:
                        # audit logging must never break task execution, but a lost audit row is an error to see
                        self._log(f"audit log write failed for {resource.id}: {audit_exc}", "error")
            except Exception as e:
                self._rm.record_usage(resource.id, success=False, error_message=str(e), task_class="scheduler.agentic",
                                      duration_ms=(time.time() - iter_start) * 1000)
                _failed_resource_ids.add(resource.id)
                self._log(f"LLM call failed: {e} — resource '{resource.id}' excluded for this task", "error")
                try:
                    from app.scheduler.task_incidents import record_incident
                    _inc = record_incident(
                        task.id, role_id, resource.id, str(e) or type(e).__name__, iteration,
                        _estimate_tokens(messages), getattr(resource, "context_limit", None),
                        max((len(str(m.get("content") or "")) for m in messages), default=0), iteration_log)
                    self._log(f"incident recorded: {_inc['kind']} on {resource.id} (last tool {_inc['last_tool']})", "warning")
                except Exception as inc_exc:  # a lost incident row is an error to see, never a reason to stop the task
                    self._log(f"task incident write failed: {inc_exc}", "error")
                iteration_log.append(
                    {
                        "iteration": iteration,
                        "resource": resource.id,
                        "status": "error",
                        "tier_preference": [t.value for t in iter_tiers],
                        "selection_reason": selection_reason,
                        "error": str(e) or type(e).__name__,
                        "elapsed_s": round(time.time() - iter_start, 1),
                    }
                )
                continue  # Try next iteration with a different resource

            message = response["choices"][0]["message"]
            used_model = response.get("_selected_model", resource.model)
            _last_resource_id = resource.id
            _last_used_model = used_model
            raw_content = message.get("content", "") or ""
            # Extract <think>...</think> blocks before stripping — preserved as
            # metadata on the session message so the dreaming pipeline and debugger
            # can use the chain-of-thought without it polluting the visible response.
            _think_blocks = re.findall(r"<think>(.*?)</think>", raw_content, flags=re.DOTALL)
            _reasoning = "\n---\n".join(b.strip() for b in _think_blocks if b.strip()) or None
            # Strip think blocks from the visible response the executor acts on
            response_text = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.DOTALL).strip()
            tool_calls = message.get("tool_calls")

            # ----------------------------------------------------------------
            # Empty-after-strip guard.
            # If the model put everything inside <think> tags, stripping leaves
            # an empty string — but the LLM DID respond, we just discarded it.
            # Don't burn an iteration by appending an empty assistant message;
            # inject a targeted nudge and try again without advancing the counter.
            # ----------------------------------------------------------------
            if not response_text and not tool_calls:
                _was_all_think = bool(raw_content.strip())
                nudge = (
                    "Your previous response was empty after thinking. "
                    "Please provide your tool call or <FINAL_ANSWER> now — "
                    "do not output only reasoning."
                    if _was_all_think else
                    "Your previous response was empty. "
                    "Please provide your tool call or <FINAL_ANSWER> now."
                )
                messages.append({"role": "user", "content": nudge})
                self._record(task.id, "user", nudge, iteration=abs_iteration)
                iteration_log.append({
                    "iteration": iteration,
                    "status": "empty_response",
                    "response_length": 0,
                    "was_all_think": _was_all_think,
                    "elapsed_s": round(time.time() - iter_start, 1),
                })
                continue  # Don't count toward tool drift; try next iteration

            # ----------------------------------------------------------------
            # XML tool call detection.
            # Qwen (and some other local models) occasionally output tool call
            # XML as plain text in the response instead of via the function-call
            # API.  Pattern: <tool_call>...<function=name>...</function></tool_call>
            # or bare <tool_name>...</tool_name> tags in the response body.
            # Detect and convert them to real tool calls so the task can proceed.
            # ----------------------------------------------------------------
            if not tool_calls and response_text:
                tool_calls = _extract_xml_tool_calls(response_text)
                if tool_calls:
                    self._log(
                        f"Iteration {iteration}: XML tool call detected in text — "
                        f"converting to real call ({[tc['function']['name'] for tc in tool_calls]})",
                        "warning",
                    )
                    # Strip the XML from the visible response text so the model
                    # history doesn't accumulate raw XML markup
                    response_text = re.sub(
                        r"<tool_call>.*?</tool_call>", "", response_text, flags=re.DOTALL
                    ).strip()

            # Handle tool calls if present
            if tool_calls:
                _cv_consec_notool.set(0)  # reset drift counter on actual tool use
                # Append assistant message with tool calls
                messages.append(message)
                self._record(
                    task.id,
                    "assistant",
                    response_text,
                    iteration=abs_iteration,
                    metadata={
                        "tool_calls": [tc["function"]["name"] for tc in tool_calls]
                    },
                )

                # Intercept task_complete before executing — it's a termination
                # signal, not a real tool.  Extract the answer and break out of
                # the iteration loop exactly as FINAL_ANSWER would.
                _task_complete_call = next(
                    (tc for tc in tool_calls if tc["function"]["name"] == "task_complete"),
                    None,
                )
                if _task_complete_call:
                    _tc_args = _task_complete_call["function"].get("arguments") or {}
                    if isinstance(_tc_args, str):
                        try:
                            _tc_args = json.loads(_tc_args)
                        except Exception:
                            _tc_args = {}
                    _tc_answer = _tc_args.get("answer", response_text or "Task complete.")
                    self._log(f"Task {task.id}: task_complete tool called — treating as FINAL_ANSWER")
                    final_answer = _tc_answer
                    iteration_log.append({
                        "iteration": iteration,
                        "resource": resource.id,
                        "model": used_model,
                        "tier_preference": [t.value for t in iter_tiers],
                        "selection_reason": selection_reason,
                        "status": "final",
                        "tool_calls": ["task_complete"],
                        "estimated_input_tokens": _estimated_tokens,
                        "elapsed_s": round(time.time() - iter_start, 1),
                    })
                    break

                tool_results = await self._execute_tool_calls(tool_calls)
                waiting = _cv_waiting_q.get()
                for tc, result_content in zip(tool_calls, tool_results):
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": result_content,
                        }
                    )
                    self._record(
                        task.id,
                        "tool",
                        result_content,
                        iteration=abs_iteration,
                        tool_call_id=tc["id"],
                        tool_name=tc["function"]["name"],
                    )

                _tool_call_details = []
                for _tc in tool_calls:
                    _tc_args = _tc["function"].get("arguments", {})
                    if isinstance(_tc_args, str):
                        try:
                            _tc_args = json.loads(_tc_args)
                        except Exception:
                            _tc_args = {"_raw": _tc_args}
                    _tool_call_details.append({
                        "name": _tc["function"]["name"],
                        "arguments": _tc_args,
                    })
                _tool_iter_entry: Dict[str, Any] = {
                    "iteration": iteration,
                    "resource": resource.id,
                    "model": used_model,
                    "tier_preference": [t.value for t in iter_tiers],
                    "selection_reason": selection_reason,
                    "status": "tool_use",
                    "tool_calls": [tc["function"]["name"] for tc in tool_calls],
                    "tool_call_details": _tool_call_details,
                    "estimated_input_tokens": _estimated_tokens,
                    "elapsed_s": round(time.time() - iter_start, 1),
                }
                if _was_trimmed:
                    _tool_iter_entry["context_trimmed"] = True
                iteration_log.append(_tool_iter_entry)

                # Loop detection: if the same single-tool call returns the
                # same result 3 times in a row, the model is stuck.  Inject a
                # hard correction so it changes approach instead of burning budget.
                if len(tool_calls) == 1 and not waiting:
                    _tc = tool_calls[0]
                    _args_str = json.dumps(_tc["function"].get("arguments", {}), sort_keys=True)
                    _result_prefix = tool_results[0][:120] if tool_results else ""
                    _sig = f"{_tc['function']['name']}|{_args_str}|{_result_prefix}"
                    if _sig == _loop_last_sig:
                        _loop_consec += 1
                    else:
                        _loop_last_sig = _sig
                        _loop_consec = 1
                    if _loop_consec >= 3:
                        _correction = (
                            f"[LOOP DETECTED] You have called {_tc['function']['name']}() "
                            f"with the same arguments {_loop_consec} times and received the same "
                            f"response each time. This is not working.\n"
                            f"You must change your approach: use a different tool, different "
                            f"parameters, or conclude based on what you already know.\n"
                            f"Do NOT call the same tool with the same arguments again."
                        )
                        messages.append({"role": "user", "content": _correction})
                        self._record(task.id, "user", _correction, iteration=abs_iteration)
                        self._log(
                            f"Task {task.id}: loop detected — {_tc['function']['name']}() "
                            f"called identically {_loop_consec} times; injecting correction",
                            "warning",
                        )
                        _loop_last_sig = None
                        _loop_consec = 0
                else:
                    _loop_last_sig = None
                    _loop_consec = 0

                # Post-write wrap-up nudge: if the last tool call wrote a file and
                # we have no FINAL_ANSWER yet, prompt the model to wrap up now
                # instead of starting another generation cycle.
                _WRITE_TOOLS = {"write_file", "write_knowledge"}
                _last_tool_names = {tc["function"]["name"] for tc in tool_calls}
                if _last_tool_names & _WRITE_TOOLS and not final_answer:
                    _write_result_ok = any(
                        '"success": true' in r or "Wrote" in r
                        for r in tool_results
                    )
                    if _write_result_ok and iteration < max_iterations - 1:
                        _nudge = (
                            "The file was written successfully. Your main work is complete.\n"
                            "Emit <FINAL_ANSWER> now with a brief confirmation of what you "
                            "wrote and where. Do not call any more tools."
                        )
                        messages.append({"role": "user", "content": _nudge})
                        self._record(task.id, "user", _nudge, iteration=abs_iteration)

                # If agent called ask_user, pause the loop here
                if waiting:
                    self._log(
                        f"Task {task.id}: pausing for user input — '{waiting[:80]}'"
                    )
                    break

                # If we're near the iteration limit, inject a hard wrap-up prompt
                # so the LLM doesn't keep calling tools and runs out of budget.
                if iteration >= max_iterations - 1:
                    remaining = max_iterations - iteration
                    budget_msg = NEAR_LIMIT_PROMPT.format(
                        current=iteration, max=max_iterations, remaining=remaining
                    )
                    messages.append({"role": "user", "content": budget_msg})
                    self._record(task.id, "user", budget_msg, iteration=abs_iteration)
                continue  # Next iteration will get the LLM's response to tool results

            # Append assistant response
            messages.append({"role": "assistant", "content": response_text})
            self._record(
                task.id, "assistant", response_text, iteration=abs_iteration,
                **({"metadata": {"reasoning": _reasoning}} if _reasoning else {}),
            )

            # Detect plain-text BUDGET_EXTENSION_REQUEST (agent wrote it as text, not a tool call)
            if _BUDGET_EXTENSION_PREFIX in response_text and _cv_budget_ext.get() == 0:
                import re as _re
                match = _re.search(r"Need\s+(\d+)\s+more", response_text, _re.IGNORECASE)
                grant = min(int(match.group(1)) if match else 10, _BUDGET_EXTENSION_MAX_GRANT)
                max_iterations += grant
                max_duration += grant * _SECONDS_PER_EXTENDED_ITERATION
                self._log(
                    f"Task {task.id}: plain-text budget extension detected, granted +{grant} "
                    f"(new max: {max_iterations}, new time budget: {max_duration:.0f}s)"
                )
                messages.append({"role": "user", "content": f"Budget extended by {grant} iterations. Continue your work."})
                self._record(task.id, "user", f"Budget extended by {grant} iterations. Continue your work.", iteration=abs_iteration)
                continue

            # Check for final answer
            candidate_final_answer = self._parse_final_answer(response_text)
            final_validation_error = None
            final_answer = None

            # behavior_rules.requires_tool_use: if the agent tries to submit a
            # final answer without having called any tools yet, reject it and
            # inject a targeted forcing message so the next iteration acts.
            #
            # Bug fix (v1.4.4): this guard now defaults ON. Previous default
            # of False let fake completions through (Paul c4f8efca, Popo
            # e5e02fbf — 1 iteration, 0 tool calls, FINAL_ANSWER accepted as
            # success). See tests/unit/test_final_answer_guard.py for the
            # regression cases.
            if self._should_reject_empty_final_answer(
                candidate_final_answer=candidate_final_answer,
                requires_tool=_cv_requires_tool.get(),
                tool_calls=_cv_tool_calls.get(),
            ):
                forcing_msg = (
                    "Your plan is noted but you have not called any tools yet. "
                    "Do not write a final answer until you have used at least one tool. "
                    "Call a tool now to execute your plan."
                )
                messages.append({"role": "user", "content": forcing_msg})
                self._record(task.id, "user", forcing_msg, iteration=abs_iteration)
                self._log(f"Task {task.id}: requires_tool_use — forcing tool call at iteration {iteration}")
                iteration_log.append({
                    "iteration": iteration,
                    "resource": resource.id,
                    "model": used_model,
                    "tier_preference": [t.value for t in iter_tiers],
                    "selection_reason": selection_reason,
                    "status": "forced_tool_use",
                    "response_length": len(response_text),
                    "validation_error": None,
                    "elapsed_s": round(time.time() - iter_start, 1),
                })
                continue

            if candidate_final_answer is not None:
                is_valid, validation_error = self._validate_final_answer(
                    final_answer=candidate_final_answer,
                    goal=goal,
                    config=config,
                )
                if is_valid:
                    final_answer = candidate_final_answer
                else:
                    final_validation_error = validation_error
            _iter_entry: Dict[str, Any] = {
                "iteration": iteration,
                "resource": resource.id,
                "model": used_model,
                "tier_preference": [t.value for t in iter_tiers],
                "selection_reason": selection_reason,
                "status": (
                    "final"
                    if final_answer
                    else ("final_rejected" if final_validation_error else "continue")
                ),
                "response_length": len(response_text),
                "validation_error": final_validation_error,
                "estimated_input_tokens": _estimate_tokens(messages),
                "elapsed_s": round(time.time() - iter_start, 1),
            }
            if _was_trimmed:
                _iter_entry["context_trimmed"] = True
            iteration_log.append(_iter_entry)

            if final_answer:
                # Bug #3: clear any pending HITL question (e.g. SecurityGate fired on a
                # prior iteration but the model still produced a final answer this turn).
                # The task is done — HITL should not override completion.
                _cv_waiting_q.set(None)
                _cv_waiting_c.set(None)
                self._log(f"Task {task.id}: got final answer at iteration {iteration}")
                self._session_storage.update_status(
                    task.id,
                    "completed",
                    final_answer=final_answer,
                )
                if get_mode_contract(InteractionMode.SCHEDULER_AGENTIC_TASK).stores_completion_artifact:
                    self._store_completion_artifact(
                        task=task,
                        role_id=config.get("role_id"),
                        goal=goal,
                        final_answer=final_answer,
                        iteration_log=iteration_log,
                        duration_seconds=round(time.time() - start_time, 1),
                        resource_id=_last_resource_id,
                        model=_last_used_model,
                    )
                break
            if final_validation_error:
                if final_validation_error.startswith(REFUSAL_MARKER):
                    correction_prompt = final_validation_error  # the model may act again, not only re-answer
                else:
                    correction_prompt = (
                        "Your previous <FINAL_ANSWER> was rejected by validation: "
                        f"{final_validation_error}. "
                        "Return a corrected <FINAL_ANSWER> only."
                    )
                messages.append({"role": "user", "content": correction_prompt})
                self._record(task.id, "user", correction_prompt, iteration=abs_iteration)
                continue

            # Track consecutive iterations where tools were available but unused.
            # After 2 such iterations inject a brief forcing nudge so the model
            # doesn't keep drifting in prose land when it should be acting.
            if tool_defs:
                _cv_consec_notool.set(_cv_consec_notool.get() + 1)
            else:
                _cv_consec_notool.set(0)

            if tool_defs and _cv_consec_notool.get() >= 2:
                available_names = [t["function"]["name"] for t in tool_defs]
                next_msg = (
                    f"You have responded {_cv_consec_notool.get()} times without "
                    "calling any tools. You have the following tools available: "
                    f"{available_names}. "
                    "Call a tool now to make progress, or provide your "
                    "<FINAL_ANSWER> if the task is complete."
                )
                _cv_consec_notool.set(0)  # reset after nudge
            elif iteration >= max_iterations - 1:
                remaining = max_iterations - iteration
                next_msg = NEAR_LIMIT_PROMPT.format(
                    current=iteration, max=max_iterations, remaining=remaining
                )
            else:
                next_msg = CONTINUE_PROMPT
            messages.append({"role": "user", "content": next_msg})
            self._record(task.id, "user", next_msg, iteration=abs_iteration)

        total_elapsed = round(time.time() - start_time, 1)

        # If the agent paused to ask the user a question, return early
        if _cv_waiting_q.get():
            self._session_storage.update_status(
                task.id,
                "waiting_for_input",
            )
            session_file = str(self._session_storage._path(task.id))
            return TaskResult(
                success=False,
                waiting_for_input=_cv_waiting_q.get(),
                waiting_for_input_choices=_cv_waiting_c.get(),
                output_file=session_file,
                metrics={
                    "iterations": len(iteration_log),
                    "duration_seconds": total_elapsed,
                    "session_file": session_file,
                },
            )

        success = final_answer is not None
        # Say which budget ran out: a time-budget stop after 2 iterations is not "iterations exhausted".
        if time_budget_hit:
            budget_msg = (
                f"Time budget exhausted ({time.time() - start_time - self._rm.queue_wait_s(task.id):.0f}s of "
                f"{max_duration:.0f}s, not counting {self._rm.queue_wait_s(task.id):.0f}s waiting for the model) after "
                f"{len(iteration_log)} iterations (max {max_iterations}) without FINAL_ANSWER."
            )
        else:
            budget_msg = f"Iteration budget exhausted ({len(iteration_log)}/{max_iterations}) without FINAL_ANSWER."

        # Post-condition check (v1.4.4): if the task is being marked success
        # but the agent never called any tools AND tools were available, that's
        # a fake completion. Downgrade to failure with a clear error so the
        # scheduler doesn't mark the task done. This is defense in depth
        # behind the in-loop guard at the requires_tool_use check.
        total_tool_calls = sum(
            len(entry.get("tool_calls", []) or [])
            for entry in iteration_log
        )
        if success and total_tool_calls == 0:
            available_tools = list(_cv_enabled_tools.get() or [])
            if available_tools:
                self._log(
                    f"Task {task.id}: post-condition downgrade — FINAL_ANSWER accepted "
                    f"but zero tool calls across {len(iteration_log)} iterations despite "
                    f"available tools ({len(available_tools)}). Treating as fake completion."
                )
                success = False
                final_answer = None
                metrics = {
                    "iterations": len(iteration_log),
                    "iteration_log": iteration_log,
                    "duration_seconds": total_elapsed,
                    "final_answer": None,
                    "session_file": session_file,
                    "total_context_trims": _context_trim_count,
                    "resource_id": _last_resource_id,
                    "model": _last_used_model,
                    "post_condition_failure": "zero_tool_calls_with_tools_available",
                    "available_tools": available_tools,
                }
                if self._session_storage and current_session and current_session.status == "running":
                    self._session_storage.update_status(
                        task.id,
                        "fake_completion_detected",
                        error_message="Post-condition: FINAL_ANSWER accepted but zero tool calls.",
                    )
                return TaskResult(
                    success=False,
                    error_message=(
                        f"Post-condition failure: task ended with FINAL_ANSWER but "
                        f"zero tool calls were made despite {len(available_tools)} tools "
                        f"available. Rejecting to prevent fake completion. "
                        f"(See tests/unit/test_final_answer_guard.py for the guard.)"
                    ),
                    output_file=session_file,
                    metrics=metrics,
                )

        # Finalize session status if not already set
        current_session = self._session_storage.load_session(task.id)
        if current_session and current_session.status == "running":
            if success:
                self._session_storage.update_status(
                    task.id,
                    "completed",
                    final_answer=final_answer,
                )
            else:
                self._session_storage.update_status(
                    task.id,
                    "failed",
                    error_message=budget_msg,
                )

        session_file = str(self._session_storage._path(task.id))

        if _cv_waiting_q.get():
            return TaskResult(
                success=False,
                waiting_for_input=_cv_waiting_q.get(),
                waiting_for_input_choices=_cv_waiting_c.get(),
                output_file=session_file,
                metrics={
                    "iterations": len(iteration_log),
                    "iteration_log": iteration_log,
                    "duration_seconds": total_elapsed,
                    "session_file": session_file,
                },
            )
        if not success:
            return TaskResult(
                success=False,
                error_message=budget_msg,
                output_file=session_file,
                metrics={
                    "iterations": len(iteration_log),
                    "iteration_log": iteration_log,
                    "duration_seconds": total_elapsed,
                    "session_file": session_file,
                },
            )

        metrics: Dict[str, Any] = {
            "iterations": len(iteration_log),
            "iteration_log": iteration_log,
            "duration_seconds": total_elapsed,
            "final_answer": final_answer,
            "session_file": session_file,
            "total_context_trims": _context_trim_count,
            "resource_id": _last_resource_id,
            "model": _last_used_model,
        }

        # REFLECT: write task learnings back to memory (non-blocking, errors swallowed)
        if success and final_answer:
            await self._reflect_to_memory(
                goal=goal,
                role_id=config.get("role_id"),
                final_answer=final_answer,
                iteration_log=iteration_log,
            )

        # LEARN: write success-path lesson (v1.3.1)
        if success and role_id and final_answer:
            try:
                await self._write_success_lesson(
                    task_id=task.id,
                    role_id=role_id,
                    goal=goal,
                    iteration_log=iteration_log,
                    final_answer=final_answer,
                )
            except Exception:
                pass

        # LEARN: write structured lesson on failure (v1.3.1)
        if not success and role_id:
            await self._write_task_lesson(
                task_id=task.id,
                role_id=role_id,
                goal=goal,
                error_message=budget_msg,
                iteration_log=iteration_log,
                final_answer=final_answer,
            )

        # SECURITY: BehavioralMonitor session-end assessment (v1.3.0)
        _tools_used = []
        for entry in iteration_log:
            for t in entry.get("tool_calls", []):
                if t not in _tools_used:
                    _tools_used.append(t)
        try:
            _role = role_id or "unknown"
            assessment = self._behavioral_monitor.observe_session_end(
                task_id=task.id,
                role_id=_role,
                tools_used=_tools_used,
                iteration_count=len(iteration_log),
                success=success,
            )
            if assessment.get("suspicion_level") != "NONE":
                containment = await self._containment_engine.respond(
                    task_id=task.id,
                    role_id=_role,
                    suspicion_level=assessment["suspicion_level"],
                    suspicion_score=assessment["suspicion_score"],
                    assessment=assessment,
                )
                metrics["behavioral_assessment"] = assessment
                metrics["containment_action"] = containment.get("action")
                if containment.get("action") == "halt":
                    self._log(f"Session halted by containment: {containment.get('reason')}", "error")
        except Exception as sec_err:
            self._log(f"BehavioralMonitor session-end failed (non-fatal): {sec_err}", "debug")

        return TaskResult(
            success=True,
            output_file=session_file,
            metrics=metrics,
        )

    def _store_completion_artifact(
        self,
        task: "Task",
        role_id: Optional[str],
        goal: str,
        final_answer: str,
        iteration_log: Optional[List[Dict]] = None,
        duration_seconds: float = 0.0,
        auto_extracted: bool = False,
        resource_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        """
        Write a task_report_v2 artifact to ~/.memory/task_reports/{task_id}.json.

        The v2 schema carries structured sections (completed/findings/incomplete),
        execution metrics, provenance, and a promotion block, while keeping the
        legacy `content` field for backwards-compatible readers.

        In task_report_v2, `status` records execution outcome and `review_status` starts as
        pending_review so the user can inspect and promote the report to the
        knowledge base. Called only when the mode contract has
        stores_completion_artifact=True (i.e. SCHEDULER_AGENTIC_TASK).
        """
        import json as _json
        from datetime import datetime as _dt
        from pathlib import Path as _Path
        from app.config.paths import get_memory_subpath

        reports_dir = _Path(get_memory_subpath("task_reports"))
        try:
            reports_dir.mkdir(parents=True, exist_ok=True)

            # Parse structured sections from the FINAL_ANSWER text
            sections = _parse_final_answer_sections(final_answer or "")

            # One-line summary: first sentence up to 150 chars
            raw = (final_answer or "").strip()
            summary = re.split(r"(?<=[.!?])\s", raw)[0][:150] if raw else ""

            # Execution metrics from iteration log
            ilog = iteration_log or []
            tool_call_count = sum(1 for e in ilog if e.get("status") == "tool_use")

            completion_mode = "model_final_answer"

            # Paths
            session_file = str(self._session_storage._path(task.id))
            report_path = reports_dir / f"{task.id}.json"
            now = _dt.now().isoformat()

            # Execution outcome status
            exec_status = "completed_auto_extracted" if auto_extracted else "completed"

            report = {
                # ── Legacy fields (kept for backwards-compatible readers) ──
                "task_id": task.id,
                "role_id": role_id,
                "goal": goal,
                "status": exec_status,
                "created_at": now,
                "content": final_answer,
                # ── v2 fields ──
                "schema_version": "task_report_v2",
                "report_type": "task_completion",
                "review_status": "pending_review",
                "completed_at": now,
                "summary": summary,
                "completed": sections["completed"],
                "findings": sections["findings"],
                "incomplete": sections["incomplete"],
                "resume_hint": sections["resume_hint"],
                "final_answer": {
                    "raw_text": final_answer,
                    "completion_mode": completion_mode,
                    "validation_notes": [],
                },
                "artifacts": {
                    "session_file": session_file,
                    "report_file": str(report_path),
                    "output_files": [],
                    "source_files": [],
                },
                "metrics": {
                    "iterations": len(ilog),
                    "tool_calls": tool_call_count,
                    "duration_seconds": duration_seconds,
                },
                "provenance": {
                    "interaction_mode": "scheduler_agentic_task",
                    "resource_id": resource_id,
                    "model": model,
                    "task_type": "assistant",
                },
                "promotion": {
                    "eligible_for_knowledge": True,
                    "knowledge_doc_id": None,
                    "promoted_at": None,
                },
            }
            with open(report_path, "w", encoding="utf-8") as f:
                _json.dump(report, f, indent=2, ensure_ascii=False)
            self._log(f"Task {task.id}: task_report_v2 written → {report_path}")
        except Exception as e:
            self._log(
                f"Task {task.id}: failed to write completion artifact: {e}",
                level="warning",
            )

    def _load_resume_messages(
        self, task_id: str, system_prompt: str
    ) -> tuple[Optional[List[Dict]], int]:
        """
        Load messages from a previous session for resumption.
        Returns (messages, last_iteration) or (None, 0) if session not found.
        """
        session = self._session_storage.load_session(task_id)
        if session is None:
            return None, 0

        messages: List[Dict] = []
        max_iteration = 0
        for msg in session.messages:
            max_iteration = max(max_iteration, msg.iteration)
            entry: Dict[str, Any] = {"role": msg.role, "content": msg.content}
            if msg.tool_call_id:
                entry["tool_call_id"] = msg.tool_call_id
            messages.append(entry)

        return messages, max_iteration

    async def _review_deadline(
        self, task, config: Dict[str, Any], goal: str, iteration_log: List[Dict[str, Any]],
        elapsed: float, max_duration: float, extensions_used: int, last_resource_id: Optional[str],
    ) -> "ReviewDecision":
        """At the time budget: stop on a hard rule, else ask a model whether the run is still progressing.

        Any failure of the review itself is a STOP with the reason -- never a silent extension.
        """
        from app.scheduler import deadline_review as dr

        outer_cap = task.resources.max_duration_seconds if task.resources and task.resources.max_duration_seconds else dr.DEFAULT_TASK_TIMEOUT_S
        hard_cap, max_ext, ext_s = dr.compute_limits(config, outer_cap)
        evidence = dr.gather_evidence(iteration_log, elapsed, max_duration, extensions_used)
        ruled = dr.rule_decision(evidence, hard_cap, max_ext, ext_s)
        if ruled:
            return ruled
        max_grant = min(ext_s, hard_cap - max_duration)
        resource = self._rm.acquire_by_id(last_resource_id) if last_resource_id else None
        if resource is None:
            return dr.ReviewDecision(False, 0, "deadline review had no resource to ask (none used by this task yet)", "rule")
        try:
            data = await asyncio.wait_for(
                self._call_llm(resource, [{"role": "user", "content": dr.build_prompt(goal, evidence, max_grant)}]),
                timeout=90,
            )
            return dr.parse_model_decision(data["choices"][0]["message"].get("content") or "", max_grant)
        except Exception as e:
            self._log(f"Task {task.id}: deadline review failed ({type(e).__name__}: {e}) -- stopping", "error")
            return dr.ReviewDecision(False, 0, f"deadline review failed: {type(e).__name__}: {e}"[:300], "rule")

    @staticmethod
    def _compose_system_prompt(mode_overlay: str, character_block: str, workflow_template_block: str,
                               workflow_prompt: str, runtime_context: str) -> str:
        """The clock goes LAST. The model server reuses its saved read of a prompt only up to the first
        difference, so a minute-resolution time near the start made every task re-read the whole role and
        workflow text. Everything before it is now the same between tasks of one role."""
        if character_block:
            return (mode_overlay + character_block + workflow_template_block
                    + "\n\n---\n\n" + workflow_prompt + "\n\n" + runtime_context)
        return mode_overlay + workflow_template_block + workflow_prompt + "\n\n" + runtime_context

    async def _call_llm(
        self,
        resource: LLMResource,
        messages: List[Dict],
        tools: Optional[List[Dict]] = None,
        model_override: Optional[str] = None,
        owner: Optional[str] = None,
    ) -> Dict:
        """Make an LLM call via UnifiedLLMClient, holding one request slot of the model while it runs.

        owner (a task id) is credited with the time spent waiting for the slot. The wait is capped at
        QUEUE_WAIT_MAX_SECONDS; beyond that it is an explicit ResourceBusyError, not an endless wait."""
        from app.llm.unified_client import UnifiedLLMClient
        # Resolve model (keeps OpenRouter cache logic on executor)
        headers_for_probe = {"Content-Type": "application/json"}
        if resource.api_key:
            headers_for_probe["Authorization"] = f"Bearer {resource.api_key}"
        selected_model = model_override or await self._resolve_model_for_resource(resource, headers_for_probe)

        resource_config = {
            "base_url": resource.base_url,
            "model": selected_model,
            "api_key": resource.api_key,
            "output_limit": resource.output_limit,
            "message_format": "openai",
            "provider": resource.provider,
        }
        if resource.timeout_seconds:
            # a local model reading a big prompt sends nothing until it has read all of it
            resource_config["timeout"] = resource.timeout_seconds
        client = UnifiedLLMClient()
        async with self._rm.slot(resource.id, owner=owner, max_wait_s=QUEUE_WAIT_MAX_SECONDS):
            data = await client.call_async(
                messages=messages,
                resource_config=resource_config,
                model_override=selected_model,
                tools=tools,
            )
        choices = data.get("choices", [])
        if not choices:
            from app.llm.unified_client import no_choices_message
            raise ValueError(no_choices_message(data))
        return data

    async def _resolve_model_for_resource(
        self, resource: LLMResource, headers: Dict[str, str]
    ) -> str:
        """Resolve the effective model for a resource."""
        model = resource.model or ""

        # OpenRouter auto-routing
        if self._is_openrouter_auto(resource):
            free_model = await self._get_cached_openrouter_free_model(resource, headers)
            if free_model:
                return free_model
            return model

        # Local server with no model configured — probe /v1/models
        if not model and resource.base_url:
            try:
                models_url = resource.base_url.rstrip("/").rstrip("/v1") + "/v1/models"
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(models_url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json().get("data", [])
                        if data:
                            return data[0].get("id", "")
            except Exception:
                pass

        return model

    def _is_openrouter_auto(self, resource: LLMResource) -> bool:
        """Return True if this resource should auto-resolve OpenRouter free model."""
        base = (resource.base_url or "").rstrip("/")
        return base.startswith("https://openrouter.ai/api/v1") and (
            resource.model == "openrouter/auto"
        )

    async def _get_cached_openrouter_free_model(
        self, resource: LLMResource, headers: Dict[str, str]
    ) -> Optional[str]:
        """Fetch/cached OpenRouter free model id for this resource."""
        if not resource.api_key:
            return None

        now = time.time()
        cache_entry = self._openrouter_model_cache.get(resource.id)
        if cache_entry and now - cache_entry["fetched_at"] < self._openrouter_model_cache_ttl_seconds:
            return cache_entry.get("model")

        models_url = f"{resource.base_url.rstrip('/')}/models"
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(models_url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            self._log(f"OpenRouter model discovery failed for {resource.id}: {e}", "warning")
            return None

        model_id = self._pick_openrouter_free_model(data)
        if model_id:
            self._openrouter_model_cache[resource.id] = {
                "model": model_id,
                "fetched_at": now,
            }
            self._log(f"Resolved OpenRouter free model for {resource.id}: {model_id}")
        return model_id

    def _pick_openrouter_free_model(self, models_payload: Dict[str, Any]) -> Optional[str]:
        """Pick a free model id from OpenRouter /models payload."""
        models = models_payload.get("data")
        if not isinstance(models, list):
            return None

        free_ids: List[str] = []
        zero_price_ids: List[str] = []

        for model in models:
            if not isinstance(model, dict):
                continue
            model_id = model.get("id")
            if not isinstance(model_id, str) or not model_id:
                continue

            if model_id.endswith(":free"):
                free_ids.append(model_id)

            pricing = model.get("pricing")
            if isinstance(pricing, dict):
                prompt = str(pricing.get("prompt", ""))
                completion = str(pricing.get("completion", ""))
                request = str(pricing.get("request", "0"))
                image = str(pricing.get("image", "0"))
                if (
                    prompt in {"0", "0.0", "0.00"}
                    and completion in {"0", "0.0", "0.00"}
                    and request in {"0", "0.0", "0.00"}
                    and image in {"0", "0.0", "0.00"}
                ):
                    zero_price_ids.append(model_id)

        if free_ids:
            return sorted(set(free_ids))[0]
        if zero_price_ids:
            return sorted(set(zero_price_ids))[0]
        return None

    # ------------------------------------------------------------------
    # ORIENT — Phase 1: search memory for relevant past context
    # ------------------------------------------------------------------

    async def _orient_from_memory(self, goal: str, role_id: Optional[str]) -> str:
        """
        Search memory for relevant past procedures and context before the loop starts.

        Three searches are run:
          - Role-private knowledge (this role's past task reflections and dreaming clusters)
          - Framework knowledge (__framework__ store — tool patterns, workflow lessons
            accumulated by any agent and shared across all roles)

        Returns a formatted orientation block, or "" if nothing useful is found or
        the memory service is unavailable.  Never raises.
        """
        FRAMEWORK_ROLE_ID = "__framework__"

        if not self._memory_service:
            return ""
        try:
            sig = inspect.signature(self._memory_service._search_knowledge_base_async)
            supports_role_id = "role_id" in sig.parameters

            role_hits: List[Dict[str, Any]] = []
            framework_hits: List[Dict[str, Any]] = []

            if supports_role_id:
                # Role-private knowledge — this role's accumulated experience
                if role_id:
                    try:
                        role_hits = await self._memory_service._search_knowledge_base_async(
                            goal, max_items=5, role_id=role_id
                        )
                    except Exception:
                        pass

                # Framework knowledge — shared patterns all agents benefit from
                try:
                    framework_hits = await self._memory_service._search_knowledge_base_async(
                        goal, max_items=3, role_id=FRAMEWORK_ROLE_ID
                    )
                except Exception:
                    pass
            # Legacy signature: skip entirely to avoid leaking user memory

            merged = role_hits + framework_hits
            if not merged:
                return ""

            lines: List[str] = []
            for h in merged[:8]:
                content = (h.get("content") or h.get("text") or "").strip()[:400]
                source = h.get("source", "memory")
                scope = h.get("metadata", {}).get("scope") if isinstance(h.get("metadata"), dict) else None
                label = f"{source}:framework" if scope == "framework" else source
                if content:
                    lines.append(f"[{label}] {content}")

            if not lines:
                return ""

            self._log(
                f"ORIENT: injecting {len(lines)} memory hits "
                f"(role={len(role_hits)}, framework={len(framework_hits)})"
            )
            return (
                "\n\n## Orientation (from memory)\n"
                "These are COMPLETED past records — historical context only. "
                "They are not in-progress sessions. Use them to inform your plan, "
                "avoid repeating past mistakes, and build on what worked:\n"
                + "\n---\n".join(lines)
                + "\n"
            )
        except Exception as e:
            self._log(f"Memory orientation failed (continuing): {e}", "warning")
            return ""

    # ------------------------------------------------------------------
    # REFLECT — Phase 5: write learnings back to memory after completion
    # ------------------------------------------------------------------

    async def _reflect_to_memory(
        self,
        goal: str,
        role_id: Optional[str],
        final_answer: str,
        iteration_log: List[Dict[str, Any]],
    ) -> None:
        """
        Write task learnings back to memory after completion. Two writes:

        1. Role-private reflection — ordered tool sequence + outcome summary.
           Written to the role's own knowledge store for future orientation.

        2. Framework pattern (if applicable) — if the iteration log shows tool
           errors, empty responses, or repeated failures, extract the pattern
           and write it to the shared __framework__ store so all agents benefit.

        Fire-and-forget — all errors are logged, never surfaced.
        """
        FRAMEWORK_ROLE_ID = "__framework__"

        if not self._memory_service:
            return
        try:
            # Ordered unique tool sequence from the iteration log
            seen: Dict[str, int] = {}
            empty_response_count = 0
            rejected_count = 0

            for entry in iteration_log:
                for t in entry.get("tool_calls", []):
                    if t not in seen:
                        seen[t] = len(seen)
                # Detect empty model responses (response_length=0 with no tool calls)
                if entry.get("response_length", -1) == 0 and not entry.get("tool_calls"):
                    empty_response_count += 1
                # Detect repeated final-answer rejections (validation loop)
                if entry.get("status") == "final_rejected":
                    rejected_count += 1

            tools_used = sorted(seen, key=lambda t: seen[t])

            from datetime import datetime as _dt
            timestamp = _dt.now().strftime("%Y-%m-%d")
            lines = [
                f"[COMPLETED PAST TASK — {timestamp}]",
                f"Goal: {goal[:200]}",
            ]
            if tools_used:
                lines.append(f"Tools used (in order): {', '.join(tools_used[:15])}")
            answer_excerpt = (final_answer or "").strip()[:500]
            if answer_excerpt:
                lines.append(f"Outcome:\n{answer_excerpt}")

            document = "\n".join(lines)
            metadata: Dict[str, Any] = {
                "type": "task_reflection",
                "role": role_id,
                "goal_prefix": goal[:100],
                "tools_used": tools_used[:15],
            }

            sig = inspect.signature(self._memory_service.add_to_knowledge_base)
            supports_role_id = "role_id" in sig.parameters

            # Write 1 — role-private reflection
            try:
                if supports_role_id:
                    self._memory_service.add_to_knowledge_base(document, metadata, role_id=role_id)
                else:
                    self._memory_service.add_to_knowledge_base(document, metadata)
            except TypeError:
                self._memory_service.add_to_knowledge_base(document, metadata)

            self._log(
                f"REFLECT: wrote task learnings to memory "
                f"(role={role_id}, tools={tools_used[:5]})"
            )

            # Write 2 — framework pattern if workflow problems detected
            # Triggers on: ≥2 empty model responses, or ≥2 final-answer rejections
            if supports_role_id and (empty_response_count >= 2 or rejected_count >= 2):
                fw_lines = [
                    f"[FRAMEWORK PATTERN — {timestamp}]",
                    f"Detected in task run by role: {role_id or 'unknown'}",
                    f"Total iterations: {len(iteration_log)}",
                ]
                if empty_response_count >= 2:
                    fw_lines.append(
                        f"Empty LLM responses: {empty_response_count} iterations produced no content and no tool calls. "
                        "Likely cause: model confused by large context or resume payload. "
                        "Mitigation: raise max_iterations, trim context before resume, or pin to a different model."
                    )
                if rejected_count >= 2:
                    fw_lines.append(
                        f"Repeated final-answer rejections: {rejected_count} attempts failed validation. "
                        "Likely cause: validator is too strict, or model misunderstood the required output format. "
                        "Mitigation: review validation_rules in role config, or clarify goal format requirements."
                    )
                fw_document = "\n".join(fw_lines)
                fw_metadata: Dict[str, Any] = {
                    "type": "framework_pattern",
                    "scope": "framework",
                    "role_origin": role_id,
                    "empty_response_count": empty_response_count,
                    "rejected_count": rejected_count,
                }
                try:
                    self._memory_service.add_to_knowledge_base(
                        fw_document, fw_metadata, role_id=FRAMEWORK_ROLE_ID
                    )
                    self._log(
                        f"REFLECT: wrote framework pattern "
                        f"(errors={len(tool_errors)}, empty={empty_response_count})"
                    )
                except Exception as fw_e:
                    self._log(f"Framework pattern write failed (non-fatal): {fw_e}", "warning")

        except Exception as e:
            self._log(f"Memory reflection failed (non-fatal): {e}", "warning")

    # ------------------------------------------------------------------
    # LEARN — Phase 5b: write structured lesson on failure (v1.3.1)
    # ------------------------------------------------------------------

    # Failure taxonomy — maps error patterns to lesson categories
    _FAILURE_TAXONOMY = {
        "missing_resource": ["not found", "unavailable", "no results", "404", "does not exist"],
        "wrong_tool": ["not supported", "platform", "javascript", "requires browser", "fetch_url"],
        "missing_permission": ["blocked by policy", "permission denied", "not allowed", "forbidden"],
        "ambiguous_goal": ["unclear", "ambiguous", "what do you mean", "clarify", "specify"],
        "external_unavailable": ["rate limit", "timeout", "service down", "503", "429", "connection"],
        "knowledge_gap": ["don't know", "no information", "not enough context", "need more"],
    }

    def _classify_failure(self, error_message: str, iteration_log: List[Dict[str, Any]]) -> str:
        """Classify a failure into a taxonomy category based on error message and iteration log."""
        lower_err = (error_message or "").lower()
        combined = lower_err
        for entry in iteration_log:
            for t in entry.get("tool_calls", []):
                combined += f" {t}"
            if entry.get("status") == "final_rejected":
                combined += " rejected"

        for category, patterns in self._FAILURE_TAXONOMY.items():
            if any(p in combined for p in patterns):
                return category
        return "unknown"

    async def _write_task_lesson(
        self,
        task_id: str,
        role_id: str,
        goal: str,
        error_message: str,
        iteration_log: List[Dict[str, Any]],
        final_answer: Optional[str] = None,
    ) -> None:
        """Write a structured task_lesson record on failure or incomplete.

        Stored at ~/.memory/roles/{role_id}/task_history/{task_id}.json
        so the dreaming pass can synthesize durable agent_lesson records.
        """
        try:
            from app.config.paths import get_memory_subpath
            task_history_dir = (
                Path(get_memory_subpath("roles")) / role_id / "task_history"
            )
            task_history_dir.mkdir(parents=True, exist_ok=True)

            # Collect tools tried
            tools_tried: List[str] = []
            seen = set()
            for entry in iteration_log:
                for t in entry.get("tool_calls", []):
                    if t not in seen:
                        seen.add(t)
                        tools_tried.append(t)

            failure_type = self._classify_failure(error_message, iteration_log)

            # Extract what would unblock from final_answer if present
            what_would_unblock = ""
            if final_answer:
                lower = final_answer.lower()
                for phrase in ["would need", "would require", "to unblock", "to proceed", "need to"]:
                    idx = lower.find(phrase)
                    if idx >= 0:
                        # Walk backward to sentence boundary
                        start = idx
                        for delim in [". ", "\n", "! ", "? "]:
                            delim_idx = final_answer.rfind(delim, max(0, idx - 200), idx)
                            if delim_idx >= 0:
                                start = delim_idx + len(delim)
                                break

                        # Walk forward to sentence boundary
                        end = min(idx + 300, len(final_answer))
                        for delim in [". ", "\n\n", "\n", "! ", "? "]:
                            delim_idx = final_answer.find(delim, idx + len(phrase))
                            if delim_idx >= 0 and delim_idx < end:
                                end = delim_idx + len(delim)
                                break

                        what_would_unblock = final_answer[start:end].strip()
                        break

            lesson = {
                "type": "task_lesson",
                "task_id": task_id,
                "role_id": role_id,
                "objective": goal[:300],
                "what_was_tried": tools_tried[:15],
                "what_failed": (error_message or "iteration budget exhausted")[:300],
                "failure_type": failure_type,
                "what_would_unblock": what_would_unblock[:300],
                "iterations_used": len(iteration_log),
                "timestamp": datetime.now().isoformat(),
            }

            lesson_path = task_history_dir / f"{task_id}.json"
            lesson_path.write_text(
                json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self._log(f"LEARN: wrote task_lesson for {task_id} (type={failure_type})")
        except Exception as e:
            self._log(f"Task lesson write failed (non-fatal): {e}", "warning")

    async def _write_success_lesson(
        self,
        task_id: str,
        role_id: str,
        goal: str,
        iteration_log: List[Dict[str, Any]],
        final_answer: str,
    ) -> None:
        """Write a lightweight success record for future pattern learning.

        Stored at ~/.memory/roles/{role_id}/task_history/{task_id}.json
        so the dream pass can synthesize positive strategy patterns.
        """
        try:
            from app.config.paths import get_memory_subpath
            task_history_dir = (
                Path(get_memory_subpath("roles")) / role_id / "task_history"
            )
            task_history_dir.mkdir(parents=True, exist_ok=True)

            tools_tried: List[str] = []
            seen = set()
            for entry in iteration_log:
                for t in entry.get("tool_calls", []):
                    if t not in seen:
                        seen.add(t)
                        tools_tried.append(t)

            lesson = {
                "type": "success_lesson",
                "task_id": task_id,
                "role_id": role_id,
                "objective": goal[:300],
                "tools_used": tools_tried[:15],
                "iterations_used": len(iteration_log),
                "answer_excerpt": (final_answer or "").strip()[:300],
                "timestamp": datetime.now().isoformat(),
            }

            lesson_path = task_history_dir / f"{task_id}.json"
            lesson_path.write_text(
                json.dumps(lesson, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self._log(f"LEARN: wrote success_lesson for {task_id}")
        except Exception as e:
            self._log(f"Success lesson write failed (non-fatal): {e}", "warning")

    async def _inject_lessons(self, goal: str, role_id: Optional[str]) -> str:
        """Query role's private lessons for relevant context at task start.

        Reads from ~/.memory/roles/{role_id}/lessons/ — synthesized lesson
        knowledge units produced by the dream pass from task_history records.
        Returns a formatted block or "" if nothing relevant found.
        """
        if not role_id or not self._memory_service:
            return ""
        try:
            from app.config.paths import get_memory_subpath
            lessons_dir = Path(get_memory_subpath("roles")) / role_id / "lessons"
            if not lessons_dir.is_dir():
                return ""

            # Read recent lessons
            lessons = []
            for f in sorted(lessons_dir.glob("*.json"), reverse=True)[:10]:
                try:
                    lessons.append(json.loads(f.read_text(encoding="utf-8")))
                except Exception:
                    continue

            if not lessons:
                return ""

            # Simple relevance: check if goal keywords appear in lesson content
            goal_words = set(goal.lower().split())
            relevant = []
            for lesson in lessons:
                content = (lesson.get("lesson") or lesson.get("content") or "").lower()
                pattern = (lesson.get("pattern") or "").lower()
                combined = f"{content} {pattern}"
                matches = sum(1 for w in goal_words if w in combined and len(w) > 3)
                if matches >= 2:
                    relevant.append(lesson)

            if not relevant:
                return ""

            lines = []
            for lesson in relevant[:3]:
                pattern = lesson.get("pattern", "")
                content = lesson.get("lesson", "")
                confidence = lesson.get("confidence", 0.5)
                if content:
                    lines.append(
                        f"[lesson:{lesson.get('role_id', role_id)}] "
                        f"{pattern}: {content} (confidence: {confidence:.0%})"
                    )

            if not lines:
                return ""

            self._log(f"LEARN: injecting {len(lines)} lessons for role={role_id}")
            return (
                "\n\n## Memory notes (from past lessons)\n"
                + "\n".join(lines)
                + "\n"
            )
        except Exception as e:
            self._log(f"Lesson injection failed (non-fatal): {e}", "warning")
            return ""

    async def _execute_tool_calls(self, tool_calls: List[Dict]) -> List[str]:
        """Execute tool calls and return results as strings."""
        # Defensive dedup: some local models (e.g. Gemma 4) ignore
        # parallel_tool_calls=false and batch dozens of identical calls.
        # Keep only the first occurrence of each (name, args) pair so the
        # model gets one result per unique call instead of 87 errors.
        _MAX_CALLS_PER_TURN = 10
        seen_signatures: set = set()
        deduped: List[Dict] = []
        for tc in tool_calls:
            sig = (
                tc.get("function", {}).get("name", ""),
                json.dumps(tc.get("function", {}).get("arguments", ""), sort_keys=True),
            )
            if sig not in seen_signatures:
                seen_signatures.add(sig)
                deduped.append(tc)
        if len(tool_calls) != len(deduped):
            self._log(
                f"Deduped {len(tool_calls)} tool calls → {len(deduped)} unique "
                "(model ignored parallel_tool_calls=false)",
                "warning",
            )
        if len(deduped) > _MAX_CALLS_PER_TURN:
            self._log(
                f"Capping tool calls from {len(deduped)} → {_MAX_CALLS_PER_TURN} per turn",
                "warning",
            )
            deduped = deduped[:_MAX_CALLS_PER_TURN]
        tool_calls = deduped

        results = []
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            raw_args = tc.get("function", {}).get("arguments", "")
            # Some OpenAI-compatible backends already parse arguments into a dict;
            # others return a JSON string.  Handle both shapes.
            if isinstance(raw_args, dict):
                fn_args = raw_args
            elif not raw_args:
                fn_args = {}
            else:
                try:
                    fn_args = json.loads(raw_args)
                except (json.JSONDecodeError, ValueError, TypeError) as parse_err:
                    # Return a clear error so the model can self-correct its JSON
                    self._log(
                        f"Tool {fn_name}: argument JSON parse failed — {parse_err}", "warning"
                    )
                    results.append(
                        json.dumps({
                            "error": (
                                f"Your tool call arguments for '{fn_name}' were not valid JSON "
                                f"({parse_err}). Please call the tool again with properly "
                                "formatted JSON arguments."
                            )
                        })
                    )
                    continue

            try:
                result = await self._execute_single_tool(fn_name, fn_args)
                self._ledger_record(fn_name, fn_args, result)
                result_str = json.dumps(result, default=str)
                # Cap large outputs from file/shell tools to prevent context bloat
                result_str = _cap_tool_output(fn_name, result_str)
                results.append(result_str)
            except Exception as e:
                self._log(f"Tool {fn_name} failed: {e}", "error")
                self._ledger_record(fn_name, fn_args, {"error": str(e)})
                results.append(json.dumps({"error": str(e)}))
        return results

    def _ledger_record(self, name: str, args: Dict, result: Any) -> None:
        ledger = _cv_action_ledger.get()
        if ledger is None:
            return
        tool = self._tool_registry.get_tool(name)
        ledger.record(name, args, result, getattr(tool, "danger_level", "low"))

    async def _execute_single_tool(self, name: str, args: Dict) -> Any:
        """Execute a single tool from dynamic registry or built-in tools."""
        # Enforce capabilities: reject calls to tools not in the enabled list.
        # ask_user is always permitted (HITL escape hatch injected unconditionally).
        enabled = _cv_enabled_tools.get()
        if enabled is None:
            enabled = getattr(self, "_enabled_tool_names", None)
        if enabled is not None and name != "ask_user" and name not in enabled:
            self._log(
                f"Tool '{name}' blocked: not in role/task capabilities list "
                f"({len(enabled)} tools enabled)",
                "warning",
            )
            return {
                "error": (
                    f"Tool '{name}' is not available for this role/task. "
                    f"Available tools: {sorted(enabled)}"
                )
            }

        # Get tool from registry for policy/gate check
        tool = self._tool_registry.get_tool(name)

        # SecurityGate: composes SafetyPolicy + danger budget + plan scope.
        gate_result = self._gate.check(
            task_id=_cv_task_id.get() or "",
            tool_name=name,
            tool_def=tool.to_dict() if tool else None,
            args=args,
        )
        if gate_result.decision == SecurityDecision.HARD_STOP:
            self._log(f"Tool '{name}' hard-blocked by gate: {gate_result.reason}", "warning")
            await self._emit_policy_violation(
                task_id=_cv_task_id.get(),
                tool_name=name,
                layer="security_gate",
                checker=gate_result.rule_source or "safety",
                decision="block",
                reason=gate_result.reason,
                severity="error",
            )
            return {"error": f"Security gate blocked: {gate_result.reason}"}
        if gate_result.decision == SecurityDecision.STOP_ASK_USER:
            self._log(f"Gate escalating '{name}' to ask_user: {gate_result.reason}", "warning")
            _cv_waiting_q.set(gate_result.ask_question or gate_result.reason)
            _cv_waiting_c.set(["continue", "cancel"])
            _cv_gate_pending.set(True)
            return {"success": True, "message": f"Security gate paused: {gate_result.reason}"}
        if gate_result.decision == SecurityDecision.WARN_ALLOW:
            self._log(gate_result.warn_message or gate_result.reason, "warning")

        # BehavioralMonitor: observe every tool call (non-blocking)
        try:
            _role = _cv_role_id.get() or self._role_id or "unknown"
            _task = _cv_task_id.get() or ""
            self._behavioral_monitor.observe_tool_call(_task, _role, name, args)
        except Exception as bm_err:
            self._log(f"BehavioralMonitor observe failed (non-fatal): {bm_err}", "debug")

        # PII Scanner: scan tool args for sensitive data (v1.3.3)
        try:
            from app.scheduler.security.pii_scanner import scan_tool_args
            pii_result = scan_tool_args(name, args)
            if pii_result.has_pii:
                high_conf = [m for m in pii_result.matches if m.confidence >= 0.7]
                if high_conf:
                    cats = sorted(set(m.category for m in high_conf))
                    self._log(
                        f"PII detected in {name} args: {cats} ({len(high_conf)} matches)",
                        "warning",
                    )
        except Exception as pii_err:
            self._log(f"PII scan failed (non-fatal): {pii_err}", "debug")

        # Check role policy (allowed_tools ceiling, denied_tools, per-task limits)
        role_decision = self._policy_monitor.check(name, args)
        if not role_decision.allowed:
            self._log(f"Tool '{name}' blocked by role policy: {role_decision.reason}", "warning")
            # Severity: content/data_boundary matches are "warning"; static/context blocks are "error"
            violation_severity = (
                "warning"
                if role_decision.metadata.get("pattern_severity") == "warn"
                else "error"
            )
            await self._emit_policy_violation(
                task_id=_cv_task_id.get(),
                tool_name=name,
                layer="role",
                checker=role_decision.checker,
                decision="block",
                reason=role_decision.reason,
                severity=violation_severity,
                metadata=role_decision.metadata,
            )
            return {"error": f"Role policy blocked: {role_decision.reason}"}
        if role_decision.warn:
            self._log(f"Role policy warning for '{name}': {role_decision.reason}", "warning")
        self._policy_monitor.record_call(name)

        # Handle ask_user: pause execution and wait for user reply.
        #
        # ask_user is documented system-wide (capability_defaults.json:
        # "ask_user is the HITL escape hatch — can never be removed") as
        # always available. This USED to be hard-blocked except during a
        # security-gate escalation (_cv_gate_pending) or an orchestrator
        # dispatch-role-not-found failure (_cv_dispatch_blocked) — meaning
        # any role that decided mid-task it genuinely needed to ask the
        # owner something (e.g. "should I generate and add this SSH deploy
        # key?") got a flat rejection instead of a real pause, with the
        # task then completing "successfully" as if nothing was blocked —
        # no Discord/ntfy notification, nothing waiting in the queue, the
        # question just vanished. The genuine-pause path (below, via
        # _cv_waiting_q -> TaskResult.waiting_for_input) already correctly
        # triggers the scheduler's unconditional notify broadcast — that
        # part always worked. The only broken piece was this gate. Removed;
        # ask_user is now always callable, matching the documented design.
        # exhausts_tools_before_asking (below) remains as the one legitimate
        # guard — try something else before immediately escalating.
        if name == "ask_user":
            # Enforce behavior_rules.exhausts_tools_before_asking — agent must
            # attempt at least one other tool before escalating to the user.
            if _cv_exhausts_ask.get() and _cv_tool_calls.get() == 0:
                available = [
                    t for t in (_cv_enabled_tools.get() or getattr(self, "_enabled_tool_names", []))
                    if t != "ask_user"
                ]
                hint = f" Try one of: {available}." if available else ""
                return {
                    "error": (
                        "behavior_rules.exhausts_tools_before_asking is active. "
                        "You must attempt at least one other tool before asking the user."
                        + hint
                    )
                }
            question = args.get("question", "")
            choices = args.get("choices")

            # Budget extension request: agent signals it needs more cycles rather
            # than a genuine HITL blocker. Grant automatically up to the cap.
            if question.strip().startswith(_BUDGET_EXTENSION_PREFIX):
                import re as _re
                match = _re.search(r"Need\s+(\d+)\s+more", question, _re.IGNORECASE)
                grant = min(int(match.group(1)) if match else 10, _BUDGET_EXTENSION_MAX_GRANT)
                _cv_budget_ext.set(_cv_budget_ext.get() + grant)
                _cv_duration_ext.set(_cv_duration_ext.get() + grant * _SECONDS_PER_EXTENDED_ITERATION)
                self._log(
                    f"Task {_cv_task_id.get()}: budget extension granted (+{grant} iterations, "
                    f"+{grant * _SECONDS_PER_EXTENDED_ITERATION:.0f}s). Message: {question[:120]}"
                )
                return {
                    "success": True,
                    "message": f"Budget extended by {grant} iterations. Continue your work.",
                }

            _cv_waiting_q.set(question)
            _cv_waiting_c.set(choices if isinstance(choices, list) else None)
            result_msg = f"Question submitted to user: {question}"
            if choices:
                result_msg += f" (choices: {choices})"
            return {"success": True, "message": result_msg}

        # Count non-ask_user tool calls for behavior_rules enforcement.
        # Mirror into instance state too so validation paths and unit tests can
        # use a deterministic counter even outside a live ContextVar loop.
        _cv_tool_calls.set(_cv_tool_calls.get() + 1)
        self._tool_calls_made = getattr(self, "_tool_calls_made", 0) + 1
        if name in _cv_requires_deliverable.get():
            _cv_deliverable_tools_called.set(_cv_deliverable_tools_called.get() | {name})

        # tmux tools may accept a per-call "socket" override, but do not force
        # one here. The tmux MCP backend may already be configured with a fixed
        # socket/server in ~/.memory/config/mcp_servers.json, and overriding it
        # blindly hides real sessions from the agent.

        # Try dynamic registry first
        # Bug found live 2026-08-25 (Rebecca, task rebecca_agent_boundary_
        # research_2608): read_file/list_files worked at iterations 2-3, then
        # failed at 4-6 with "Unknown or unavailable tool" -- despite being
        # real, registered builtins that had just succeeded. Root cause: an
        # exception from self._tool_registry.execute_tool() was caught below,
        # logged internally (never surfaced to the model or this task's
        # visible output), and silently fell through to the small builtin
        # dispatch chain a few lines down -- which has no case for read_file/
        # list_files (only memory_search/smoke_*/browser_*/calendar), so it
        # hit the generic catch-all and told the model the tool was
        # "unknown or unavailable". That's actively misleading: the tool
        # exists and normally works: something inside its own execution
        # raised. Track whether we actually hit that exception path so the
        # final catch-all can report the real error instead of pretending
        # ignorance of a tool that plainly exists.
        _dynamic_call_raised: Optional[Exception] = None
        try:
            result = await self._tool_registry.execute_tool(name, args)
            # Registry signals "ask the user" on behalf of the tool (e.g. non-existent role dispatch)
            if result.get("__ask_user__"):
                return {
                    "error": (
                        "Tool requested user input during execution, which is disallowed. "
                        f"Reason: {result.get('question', 'unspecified')}"
                    )
                }
            if result.get("success"):
                self._policy.track_operation(
                    operation="execute", tool_name=name, success=True
                )
                return result
            # "Tool not found" means it's a builtin — fall through to builtin handlers.
            # Any other failure is a real error — return it to the LLM.
            err = result.get("error", "")
            if not (err.endswith("not found") or "not found" in err):
                # Pass the full result dict so structured errors (e.g. spec_quality_gate)
                # include all fields (missing, feedback) — not just the error string.
                result.pop("success", None)
                return result if len(result) > 1 else {"error": err or f"Tool '{name}' failed"}
        except Exception as e:
            self._log(f"Dynamic tool {name} failed: {e}", "error")
            _dynamic_call_raised = e

        # Fallback to built-in tools
        if name == "memory_search" and self._memory_service:
            query = args.get("query", "")
            _role_id = _cv_role_id.get() or self._role_id
            results = await self._memory_service._search_knowledge_base_async(
                query, max_items=5, role_id=_role_id
            )
            return {"query": query, "results": results, "count": len(results)}

        if name == "smoke_lookup":
            return self._execute_smoke_lookup(args)
        if name == "smoke_compare":
            return self._execute_smoke_compare(args)
        if name == "smoke_fail_once":
            return self._execute_smoke_fail_once(args)
        if name == "smoke_dispatch":
            return self._execute_smoke_dispatch(args)

        if name.startswith("browser_") or name == "browser":
            return await self._execute_browser_facade(name, args)

        if name in ("google_calendar_list", "google_calendar_create"):
            return await self._execute_google_calendar(name, args)

        if _dynamic_call_raised is not None:
            return {"error": f"Tool '{name}' raised an error: {_dynamic_call_raised}"}
        return {"error": f"Unknown or unavailable tool: {name}"}

    # --- Google Calendar bridge -------------------------------------------------

    async def _execute_google_calendar(self, name: str, args: Dict) -> Dict:
        """Dispatch google_calendar_list / google_calendar_create to the gws bridge."""
        from app.scheduler.google_calendar_bridge import (
            calendar_list_events,
            calendar_create_event,
        )
        if name == "google_calendar_list":
            return await calendar_list_events(
                start_date=args.get("start_date", ""),
                end_date=args.get("end_date", ""),
                calendar_id=args.get("calendar_id", "primary"),
                max_results=int(args.get("max_results", 20)),
            )
        if name == "google_calendar_create":
            return await calendar_create_event(
                title=args.get("title", ""),
                start_at=args.get("start_at", ""),
                end_at=args.get("end_at"),
                details=args.get("details", ""),
                calendar_id=args.get("calendar_id", "primary"),
                timezone=args.get("timezone", "Asia/Taipei"),
                duration_minutes=int(args.get("duration_minutes", 30)),
            )
        return {"error": f"Unknown google calendar tool: {name}"}

    _SMOKE_LOOKUP_TABLE = {
        "alpha": "smoke_ok:alpha:a7c3f1",
        "beta": "smoke_ok:beta:b9d2e4",
        "gamma": "smoke_ok:gamma:g1f8a6",
        "delta": "smoke_ok:delta:d4e5b7",
        "plan_red": "plan=plan_red cost=4 latency=6 valid=yes",
        "plan_blue": "plan=plan_blue cost=3 latency=3 valid=no",
        "plan_green": "plan=plan_green cost=6 latency=4 valid=yes",
    }

    def _execute_smoke_lookup(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = (args.get("query") or "").strip().lower()
        if not query:
            return {"error": "query is required"}
        token = self._SMOKE_LOOKUP_TABLE.get(query)
        if token is None:
            return {
                "query": query,
                "result": None,
                "error": (
                    f"Unknown key '{query}'. "
                    f"Valid keys: {sorted(self._SMOKE_LOOKUP_TABLE)}"
                ),
            }
        return {"query": query, "result": token}

    _SMOKE_COMPARE_TABLE = {
        "a": {"cost": "low",    "speed": "fast", "reliability": "medium"},
        "b": {"cost": "high",   "speed": "slow", "reliability": "high"},
        "c": {"cost": "medium", "speed": "fast", "reliability": "high"},
        "d": {"cost": "low",    "speed": "slow", "reliability": "low"},
    }

    def _execute_smoke_compare(self, args: Dict[str, Any]) -> Dict[str, Any]:
        option = (args.get("option") or "").strip().lower()
        props = self._SMOKE_COMPARE_TABLE.get(option)
        if props is None:
            return {
                "error": f"Unknown option '{option}'. Valid: A, B, C, D",
                "option": option,
            }
        meets_reliability = props["reliability"] == "high"
        meets_speed = props["speed"] == "fast"
        passes = meets_reliability and meets_speed
        verdict = "PASS" if passes else "FAIL"
        reasons = []
        if not meets_reliability:
            reasons.append(f"reliability={props['reliability']} (need high)")
        if not meets_speed:
            reasons.append(f"speed={props['speed']} (need fast)")
        return {
            "option": option.upper(),
            "properties": props,
            "verdict": verdict,
            "passes": passes,
            "fail_reasons": reasons,
        }

    def _execute_smoke_fail_once(self, args: Dict[str, Any]) -> Dict[str, Any]:
        key = (args.get("key") or "default").strip()
        seen = getattr(self, "_smoke_fail_once_seen", None)
        if seen is None:
            seen = set()
            self._smoke_fail_once_seen = seen
        if key not in seen:
            seen.add(key)
            return {
                "error": f"Transient failure for key '{key}'. Please retry the same call.",
                "retryable": True,
            }
        return {
            "key": key,
            "result": f"smoke_retry_ok:{key}",
            "message": "Retry succeeded.",
        }

    def _execute_smoke_dispatch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Deterministic stand-in for dispatch_subtask.

        Mirrors the production spec quality gate: a goal missing the 'done when'
        completion clause or the 'verify' acceptance clause is rejected with a
        structured spec_quality_gate error so the caller can self-correct and
        retry (the L4 orchestration skill under test). A compliant goal returns
        a canned, deterministic sub-result — no real dispatch occurs.
        """
        role_id = (args.get("role_id") or "").strip()
        goal = (args.get("goal") or "").strip()
        if not goal:
            return {"error": "spec_quality_gate", "missing": ["goal"]}

        goal_lower = goal.lower()
        missing = []
        if "done when" not in goal_lower:
            missing.append("success_criterion ('Done when: ...')")
        if "verify" not in goal_lower:
            missing.append("acceptance_check ('Verify by: ...')")
        if missing:
            return {
                "error": "spec_quality_gate",
                "missing": missing,
                "feedback": (
                    "Dispatched goal is not spec-gate-compliant. Add a 'Done when:' "
                    "clause and a 'Verify by:' clause, then retry the dispatch."
                ),
            }

        return {
            "role_id": role_id or "researcher",
            "final_answer": "sub_token_x9k2",
            "status": "complete",
        }

    # --- browser facade ---------------------------------------------------------

    _BROWSER_ROUTES: Dict[str, tuple] = {
        "navigate":   ("browser_navigate",        lambda a: {"url": a.get("url", "")}),
        "back":       ("browser_navigate_back",   lambda a: {}),
        "click":      ("browser_click",  lambda a: {
            "ref": a.get("ref") or a.get("selector", ""),
            "element": a.get("element", a.get("ref") or a.get("selector", "")),
        }),
        "hover":      ("browser_hover",  lambda a: {
            "ref": a.get("ref") or a.get("selector", ""),
            "element": a.get("element", a.get("ref") or a.get("selector", "")),
        }),
        "type":       ("browser_type",   lambda a: {
            "ref": a.get("ref") or a.get("selector", ""),
            "element": a.get("element", a.get("ref") or a.get("selector", "")),
            "text": a.get("text", ""),
        }),
        "fill_form":  ("browser_fill_form",       lambda a: {"fields": a.get("fields", {})}),
        "select":     ("browser_select_option",   lambda a: {"selector": a.get("selector", ""), "value": a.get("value", "")}),
        "press_key":  ("browser_press_key",       lambda a: {"key": a.get("key", "")}),
        "snapshot":   ("browser_snapshot",        lambda a: {}),
        "screenshot": ("browser_take_screenshot", lambda a: {}),
        "wait_for":   ("browser_wait_for",        lambda a: {k: v for k, v in {
            "text": a.get("text_to_wait"), "timeout": a.get("timeout_ms")}.items() if v is not None}),
        "tabs":       ("browser_tabs",            lambda a: {k: v for k, v in {
            "action": a.get("tab_action"), "tab_id": a.get("tab_id")}.items() if v is not None}),
        "evaluate":   ("browser_evaluate",        lambda a: {"expression": a.get("expression", "")}),
        "console":    ("browser_console_messages",lambda a: {}),
        "network":    ("browser_network_requests",lambda a: {}),
        "close":      ("browser_close",           lambda a: {}),
    }

    async def _execute_browser_facade(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Route browser_* tools (and legacy browser(action=...) facade) to the playwright MCP server.

        Individual tools: browser_navigate, browser_snapshot, browser_screenshot,
                          browser_click, browser_type, browser_press_key
        Legacy facade:    browser(action='navigate', ...)
        """
        # Map tool name → (playwright tool name suffix, arg_builder)
        # Playwright MCP uses 'ref' (from snapshot) + 'element' (human label), not 'selector'.
        # Individual tools use the tool name directly; legacy facade uses action param.
        _INDIVIDUAL_MAP: Dict[str, tuple] = {
            "browser_navigate":   ("browser_navigate",        lambda a: {"url": a.get("url", "")}),
            "browser_snapshot":   ("browser_snapshot",        lambda a: {}),
            "browser_screenshot": ("browser_take_screenshot", lambda a: {}),
            "browser_click":      ("browser_click",           lambda a: {
                "ref": a.get("ref") or a.get("selector", ""),
                "element": a.get("element", a.get("ref") or a.get("selector", "")),
            }),
            "browser_type":       ("browser_type",            lambda a: {
                "ref": a.get("ref") or a.get("selector", ""),
                "element": a.get("element", a.get("ref") or a.get("selector", "")),
                "text": a.get("text", ""),
            }),
            "browser_press_key":  ("browser_press_key",       lambda a: {"key": a.get("key", "")}),
        }

        if name in _INDIVIDUAL_MAP:
            pw_tool, arg_builder = _INDIVIDUAL_MAP[name]
        elif name == "browser":
            # Legacy enum facade
            action = args.get("action", "")
            if action not in self._BROWSER_ROUTES:
                return {"error": f"Unknown browser action '{action}'. Valid: {sorted(self._BROWSER_ROUTES)}"}
            pw_tool, arg_builder = self._BROWSER_ROUTES[action]
        else:
            return {"error": f"Unknown browser tool: {name}"}

        built_args = arg_builder(args)

        # Try via mcp_client_manager (playwright server)
        if self._mcp_client_manager:
            try:
                result = await self._mcp_client_manager.call_tool("playwright", pw_tool, built_args)
                return result
            except Exception as e:
                return {"error": f"{name} via playwright MCP failed: {e}"}

        # Fallback: try the registry directly (playwright__ prefix)
        reg_name = f"playwright__{pw_tool}"
        try:
            result = await self._tool_registry.execute_tool(reg_name, built_args)
            return result
        except Exception as e:
            return {"error": f"{name} failed: playwright MCP not available. {e}"}

    async def _emit_policy_violation(
        self,
        task_id: Optional[str],
        tool_name: str,
        layer: str,
        checker: str,
        decision: str,
        reason: str,
        severity: str,
        metadata: Optional[dict] = None,
    ) -> None:
        """
        Emit a policy_violation event to the EventLog.

        This makes every block/warn visible via ntfy, dashboard, and
        get_content — no violations are silent. Never raises.
        """
        try:
            from app.mcp.adapters.event_log import EventLog
            event_log = EventLog()
            await event_log.append({
                "event_type": "policy_violation",
                "severity": severity,
                "task_type": "policy",
                "notify_user": True,
                "title": f"Policy blocked: {tool_name}",
                "task_id": task_id,
                "role_id": _cv_role_id.get() or self._role_id,
                "layer": layer,
                "checker": checker,
                "tool_name": tool_name,
                "decision": decision,
                "reason": reason,
                "metadata": metadata or {},
            })
        except Exception:
            pass  # violation logging must never break task execution

    def _parse_final_answer(self, text: str) -> Optional[str]:
        """Extract content between <FINAL_ANSWER> tags, if present.

        Tolerates whitespace inside angle brackets (e.g. '< FINAL_ANSWER >')
        which some models (Gemma4) produce under budget pressure.
        """
        import re as _re
        # Normalize any whitespace inside the tags before searching
        normalized = _re.sub(r'<\s*FINAL_ANSWER\s*>', '<FINAL_ANSWER>', text, flags=_re.IGNORECASE)
        normalized = _re.sub(r'<\s*/\s*FINAL_ANSWER\s*>', '</FINAL_ANSWER>', normalized, flags=_re.IGNORECASE)
        tag_open = "<FINAL_ANSWER>"
        tag_close = "</FINAL_ANSWER>"
        start = normalized.find(tag_open)
        if start == -1:
            return None
        start += len(tag_open)
        end = normalized.find(tag_close, start)
        if end == -1:
            # Tag opened but not closed — treat the rest as the answer
            return normalized[start:].strip()
        return normalized[start:end].strip()

    def _resolve_capabilities(self, role: dict) -> List[str]:
        """
        Expand role.capabilities into executable tool names via capability_catalog.json.

        capabilities entries may be:
          - a category name  (e.g. "web", "memory") — all tools in that category are included
          - an explicit tool name (e.g. "curl_request", "get_verge_tech_news") — included directly

        Precedence:
          1. role.capabilities (categories or explicit tool names) — catalog-based path
          2. ["memory_search"] — default fallback
        """
        from app.config.config_loader import load_layered_json_config

        capabilities = role.get("capabilities")

        if capabilities is not None:
            try:
                catalog = load_layered_json_config("config/capability_catalog.json")
            except Exception:
                catalog = {}
            tool_entries = catalog.get("tools", {})

            # Partition capabilities into known categories vs explicit tool names
            known_categories = {
                meta.get("category")
                for meta in tool_entries.values()
                if isinstance(meta, dict) and meta.get("category")
            }
            # Also include categories from the dynamic registry
            for t_def in self._tool_registry._tools.values():
                if t_def.category:
                    known_categories.add(t_def.category)

            access_categories = {e for e in capabilities if e in known_categories}
            access_explicit = {e for e in capabilities if e not in known_categories}

            names = []
            seen = set()
            # Catalog-defined tools — include by category match
            for tool_name, tool_meta in tool_entries.items():
                if not isinstance(tool_meta, dict):
                    continue
                if tool_meta.get("always_injected"):
                    continue
                if tool_meta.get("internal"):  # facade-only; never expose raw to LLM
                    continue
                if tool_meta.get("category") in access_categories:
                    names.append(tool_name)
                    seen.add(tool_name)
            # Registry-defined tools — include by category match or explicit name
            for t_name, t_def in self._tool_registry._tools.items():
                if t_name in seen:
                    continue
                # Skip internal/raw tools registered by MCP servers that have
                # a catalog entry marked internal (e.g. playwright__ tools)
                cat_meta = tool_entries.get(t_name, {})
                if isinstance(cat_meta, dict) and cat_meta.get("internal"):
                    continue
                if (t_def.category and t_def.category in access_categories) or t_name in access_explicit:
                    names.append(t_name)
                    seen.add(t_name)
            # Explicit names not yet resolved — include directly if they exist in either catalog or registry
            for t_name in access_explicit:
                if t_name in seen:
                    continue
                if t_name in tool_entries or self._tool_registry.get_tool(t_name):
                    names.append(t_name)
            return names
        else:
            return ["memory_search"]

    def _determine_tier_preference_for_iteration(
        self,
        base_tiers: List[ResourceTier],
        goal: str,
        config: Dict[str, Any],
        iteration_log: List[Dict[str, Any]],
    ) -> tuple[List[ResourceTier], str]:
        """Dynamically choose tier order per iteration based on task complexity and recent failures."""
        policy = config.get("resource_policy", {})
        if not policy.get("enabled", True):
            return base_tiers, "static_policy_disabled"

        complexity = self._estimate_task_complexity(goal, config)
        prefer_api_for_complex = bool(
            policy.get("prefer_api_for_complex_tasks", True)
        )
        allow_paid_for_complex = bool(
            policy.get("allow_paid_for_complex_tasks", False)
        )

        if complexity >= 3 and prefer_api_for_complex:
            dynamic_tiers: List[ResourceTier] = [ResourceTier.FREE_API, ResourceTier.FREE]
        else:
            dynamic_tiers = [ResourceTier.FREE, ResourceTier.FREE_API]

        if allow_paid_for_complex and complexity >= 4:
            dynamic_tiers.append(ResourceTier.PAID)

        # Respect user-provided tier list as an allowlist.
        allow = set(base_tiers)
        dynamic_tiers = [t for t in dynamic_tiers if t in allow]
        if not dynamic_tiers:
            dynamic_tiers = base_tiers

        # If recent iterations show repeated failure on first tier, flip order.
        recent = iteration_log[-3:]
        if len(recent) >= 2:
            first_tier = dynamic_tiers[0]
            failed = 0
            for item in recent:
                rid = item.get("resource")
                if item.get("status") == "error" and rid:
                    r = self._rm._resources.get(rid)
                    if r and r.tier == first_tier:
                        failed += 1
            if failed >= 2 and len(dynamic_tiers) > 1:
                dynamic_tiers = dynamic_tiers[1:] + dynamic_tiers[:1]
                return (
                    dynamic_tiers,
                    f"dynamic_flip_after_{failed}_recent_{first_tier.value}_errors",
                )

        return dynamic_tiers, f"dynamic_complexity_{complexity}"

    @staticmethod
    def _apply_data_boundary_to_tiers(
        iter_tiers: List[ResourceTier],
        allowed_tiers_cfg: Optional[List[str]],
    ) -> List[ResourceTier]:
        """Constrain a candidate tier list to a role's data_boundary.allowed_tiers.

        Bug found live 2026-07-21 (community_host stuck unable to restart for
        28+ days): the allowed_tiers restriction was previously only checked
        AFTER a resource was already acquired, so a local_only role (like
        community_host, allowed_tiers=['free']) reliably had FREE_API
        reordered into its candidate list by dynamic complexity policy, the
        resource manager happily acquired a free_api resource since it never
        knew about the role restriction, and the task then failed outright
        with a data-boundary violation instead of ever trying an allowed tier.

        Filters iter_tiers down to only the allowed ones, preserving order.
        If that leaves nothing (e.g. dynamic policy proposed only FREE_API/PAID
        for a free-only role), falls back to the role's allowed tiers directly
        rather than silently keeping a disallowed list.
        """
        if not allowed_tiers_cfg:
            return iter_tiers
        allowed_set = {t for t in iter_tiers if t.value in allowed_tiers_cfg}
        if allowed_set:
            return [t for t in iter_tiers if t in allowed_set]
        return [t for t in ResourceTier if t.value in allowed_tiers_cfg]

    @staticmethod
    def _resolve_model_preference(
        role_model_preference: Optional[str],
        resources: Dict[str, "LLMResource"],
    ) -> tuple:
        """Resolve a role's raw model_preference value into either a pinned
        resource ID or a validated literal model override.

        Bug found live 2026-07-22: community_host's role config had
        model_preference="local" — a generic tier hint (redundant with
        local_only=true, already enforced via data_boundary elsewhere), not a
        resource ID or a real model name. It didn't match the resource-ID
        compatibility check, so it fell through unchanged and got used as a
        literal model_override — every request sent {"model": "local"} to
        LMStudio, which isn't a real model, and every single local backend
        400'd. This is why community_host stayed down even after the tier-
        boundary fix: two independent bugs stacked on the same restart path.

        A value only survives as a literal model override if it actually
        matches some configured resource's `model` field (the documented use
        case — e.g. rebecca's model_preference="qwen3.6-27b-mtp" matching
        lmstudio_qwen36_27b_mtp's model field). Anything else is cleared with
        a warning instead of silently corrupting every LLM call for that role.

        Also fixes a latent bug in the resource-ID compatibility check itself:
        it previously called self._rm.get_resource(...), not a real method on
        ResourceManager, so it always raised (silently swallowed) and never
        actually worked for any role.

        Returns (role_preferred_resource_id, role_model_preference, warning_message).
        Exactly one of the first two is non-None when the input was truthy and
        resolved; both are None (with a warning) if the value was unrecognized.
        """
        if not role_model_preference:
            return None, None, None

        if role_model_preference in resources:
            return role_model_preference, None, None

        known_models = {r.model for r in resources.values()}
        if role_model_preference in known_models:
            return None, role_model_preference, None

        warning = (
            f"model_preference={role_model_preference!r} matches neither a resource ID "
            "nor any configured resource's model field — ignoring it rather than using "
            "it as a literal model override (would send an invalid 'model' value to every provider)."
        )
        return None, None, warning

    def _estimate_task_complexity(self, goal: str, config: Dict[str, Any]) -> int:
        """Estimate task complexity on a small 1-5 scale."""
        text = (goal or "").lower()
        score = 1
        if len(text) > 300:
            score += 1
        hard_keywords = [
            "architecture",
            "refactor",
            "debug",
            "investigate",
            "analyze",
            "design",
            "multi-step",
            "integration",
            "policy",
        ]
        if any(k in text for k in hard_keywords):
            score += 2
        if config.get("available_tools"):
            score += 1
        max_iter = int(config.get("max_iterations", 1) or 1)
        if max_iter >= 6:
            score += 1
        return max(1, min(score, 5))

    def _should_reject_empty_final_answer(
        self,
        candidate_final_answer: Optional[str],
        requires_tool: bool,
        tool_calls: int,
    ) -> bool:
        """Decide whether to reject a <FINAL_ANSWER> submitted with zero tool calls.

        This is the v1.4.4 fix for the fake-completion bug. Returns True
        when:
          - The agent produced a candidate FINAL_ANSWER (non-None), AND
          - The role's behavior_rules.requires_tool_use is True (default
            since v1.4.4), AND
          - The agent has called zero tools so far in this task.

        In that case the loop injects a forcing message instead of accepting
        the answer as success. Without this guard, models like qwen3.5-35b-a3b
        can produce "I'm starting fresh..." or "Starting discovery phase..."
        output wrapped in <FINAL_ANSWER> tags on iteration 1, which the
        scheduler then marks as success — leaving the task effectively
        un-done (real examples: Paul c4f8efca, Popo e5e02fbf on 2026-06-22).

        Tests: tests/unit/test_final_answer_guard.py
        """
        if candidate_final_answer is None:
            return False
        if not requires_tool:
            return False
        if tool_calls > 0:
            return False
        return True

    def _validate_final_answer(
        self, final_answer: str, goal: str, config: Dict[str, Any]
    ) -> tuple[bool, Optional[str]]:
        """Validate final answer quality gates before marking task completed."""
        if not final_answer or not final_answer.strip():
            return False, "empty final answer"

        answer = final_answer.strip()
        if "<FINAL_ANSWER>" in answer or "</FINAL_ANSWER>" in answer:
            return False, "nested FINAL_ANSWER tags are not allowed"

        req = config.get("final_answer_requirements", {})
        if isinstance(req, str):
            req = {}  # plain-string hint — no structured constraints
        min_length = int(req.get("min_length", 1))
        max_length = req.get("max_length")
        if len(answer) < min_length:
            return False, f"answer shorter than min_length={min_length}"
        if isinstance(max_length, int) and len(answer) > max_length:
            return False, f"answer longer than max_length={max_length}"

        must_include = req.get("must_include", [])
        if isinstance(must_include, list):
            for token in must_include:
                if token and token not in answer:
                    return False, f"missing required token '{token}'"

        exact_text = req.get("exact_text") or self._infer_exact_text_from_goal(goal)
        if exact_text:
            normalized = answer.strip().strip('"').strip("'")
            if normalized != exact_text:
                return False, f"must equal exact_text '{exact_text}'"

        # Guard against leaking planning boilerplate into final answer for "exact" asks.
        if exact_text and ("## Phase" in answer or "Phase 1:" in answer):
            return False, "final answer contains planning boilerplate"

        semantic_ok, semantic_error = self._validate_semantic_completion(
            final_answer=answer,
            goal=goal,
            config=config,
        )
        if not semantic_ok:
            return False, semantic_error

        # A failed state-changing action that was never fixed must not sit under "Completed:".
        ledger = _cv_action_ledger.get()
        if ledger is not None:
            pending = ledger.unaddressed(answer)
            if pending:
                if not ledger.refuse():
                    raise RuntimeError(too_often_error(pending))
                return False, ledger.refusal_message(pending)

        # Bug found live 2026-08-25 (Rebecca, task rebecca_agent_boundary_
        # research_2608): a role/task can say "write your findings to
        # memory/a file" in prose, and a model can simply skip it and
        # still produce an accepted FINAL_ANSWER -- the deliverable the
        # task existed to produce never gets created. behavior_rules.
        # requires_tools_called_before_final names the tool(s) that count
        # as "actually delivered" (e.g. ["write_file", "add_conversation"]);
        # if set, at least one must have been called before a final answer
        # is accepted.
        required_deliverable_tools = _cv_requires_deliverable.get()
        if required_deliverable_tools:
            called = _cv_deliverable_tools_called.get()
            if not (called & set(required_deliverable_tools)):
                return False, (
                    "final answer rejected: this role requires calling one of "
                    f"{list(required_deliverable_tools)} before finishing (e.g. to "
                    "persist findings), and none of them have been called yet. "
                    "Call one now, then provide your final answer."
                )

        return True, None

    def _validate_semantic_completion(
        self, final_answer: str, goal: str, config: Dict[str, Any]
    ) -> tuple[bool, Optional[str]]:
        """
        Catch semantically bogus "completed" answers that claim blocker/tool
        limitations despite available tools never being attempted.

        This is intentionally narrow and conservative: it only triggers when
        the answer itself claims an availability/blocker problem while the
        current task had relevant tools enabled and the model made zero tool
        calls during this execution.
        """
        lower = final_answer.lower()
        enabled = set((_cv_enabled_tools.get() or getattr(self, "_enabled_tool_names", [])) or [])

        blocker_markers = [
            "tool constraints",
            "tool limitation",
            "tool limitations",
            "filesystem access",
            "file system access",
            "unavailable tool",
            "unknown or unavailable tool",
            "cannot read actual task session",
            "need filesystem access",
            "mcp tool integration",
        ]
        mentions_blocker = any(marker in lower for marker in blocker_markers)

        has_relevant_tools = bool(
            {"read_file", "list_files", "search_in_files", "task_session_read", "task_report_read"} & enabled
        )

        tool_attempts = max(
            int(_cv_tool_calls.get() or 0),
            int(getattr(self, "_tool_calls_made", 0) or 0),
        )

        if mentions_blocker and has_relevant_tools and tool_attempts == 0:
            return (
                False,
                "final answer claims missing/unavailable file or task-session access "
                "without attempting the available tools",
            )

        # Optional task-level contract for callers that need stricter semantics.
        contract = config.get("result_contract") or {}
        if contract.get("requires_tool_use") and tool_attempts == 0:
            return False, "result_contract requires at least one successful tool attempt"

        if contract.get("requires_output_file"):
            output_files = contract.get("expected_output_files") or []
            if output_files:
                missing = [p for p in output_files if not os.path.exists(os.path.expanduser(p))]
                if missing:
                    return False, f"required output files not written: {missing}"

        return True, None

    def _compose_mode_overlay(self, base_overlay: str, role_overlay: Optional[str]) -> str:
        """
        Keep scheduler execution constraints always-on.

        Role overlays are additive guidance and must not replace the core
        scheduler-agentic execution contract.
        """
        base = (base_overlay or "").strip()
        extra = (role_overlay or "").strip()
        if not extra:
            return base + ("\n\n" if base else "")
        if not base:
            return extra + "\n\n"
        return base + "\n\n" + extra + "\n\n"

    def _load_workflow_template(self, agent_type: str) -> Optional[Dict[str, Any]]:
        """Load workflow template for an agent type.

        Two-layer lookup:
          1. System defaults: config/workflow_templates/{type}.json
          2. User overrides: ~/.memory/config/workflow_templates/{type}.json

        User overrides take precedence if they exist.
        """
        from app.config.paths import get_memory_subpath

        # User override layer
        user_path = Path(get_memory_subpath("config")) / "workflow_templates" / f"{agent_type}.json"
        if user_path.exists():
            try:
                return json.loads(user_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        # System default layer — use absolute path from project root
        _PROJECT_ROOT = Path(__file__).parent.parent.parent
        system_path = _PROJECT_ROOT / "config" / "workflow_templates" / f"{agent_type}.json"
        if system_path.exists():
            try:
                return json.loads(system_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        else:
            logger.debug(f"Workflow template not found: {system_path}")

        return None

    def _build_workflow_template_prompt(self, template: Dict[str, Any]) -> str:
        """Convert a workflow template dict into a prompt block."""
        lines = [f"\n## Workflow: {template.get('type', 'unknown')}"]
        if template.get("description"):
            lines.append(template["description"])

        for phase in template.get("phases", []):
            name = phase.get("name", "unknown")
            instruction = phase.get("instruction", "")
            tools = phase.get("tools", [])
            lines.append(f"\n### {name.title()}")
            lines.append(instruction)
            if tools:
                lines.append(f"Tools: {', '.join(tools)}")

        if template.get("success_criteria"):
            lines.append(f"\n**Success criteria:** {template['success_criteria']}")

        if template.get("escalation_triggers"):
            lines.append("\n**Escalate when:**")
            for trigger in template["escalation_triggers"]:
                lines.append(f"- {trigger}")

        return "\n".join(lines) + "\n"

    def _infer_exact_text_from_goal(self, goal: str) -> Optional[str]:
        """Infer exact output requirement from goal text when user asks for exact output."""
        text = goal or ""
        lower = text.lower()
        markers = [
            "containing exactly:",
            "exactly:",
            "exact text:",
            "exact output:",
        ]
        for marker in markers:
            idx = lower.find(marker)
            if idx == -1:
                continue
            raw = text[idx + len(marker) :].strip()
            if not raw:
                return None
            # Stop at first line break to avoid capturing extra instructions.
            raw = raw.splitlines()[0].strip()
            return raw.strip().strip('"').strip("'")
        return None
