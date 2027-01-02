"""Dynamic Tool Registry with Sandbox Security."""
# [mojo-integration]

import asyncio
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from app.config.paths import get_memory_path
from app.scheduler.exec_context import (
    cv_task_id as _cv_task_id,
    cv_dispatch_depth as _cv_dispatch_depth,
    cv_role_id as _cv_role_id,
    cv_enabled_tools as _cv_enabled_tools,
)


def _get_agent_workdir() -> str:
    """Return the configured agent working directory, creating it if needed.

    Reads `agent_workdir` from ~/.memory/config/infra_context.json.
    Falls back to ~/.memory/sandboxes if not set.
    """
    fallback = Path.home() / ".memory" / "sandboxes"
    try:
        infra_path = Path(get_memory_path()) / "config" / "infra_context.json"
        data = json.loads(infra_path.read_text(encoding="utf-8"))
        raw = data.get("agent_workdir", "")
        workdir = Path(raw).expanduser() if raw else fallback
    except Exception:
        workdir = fallback
    workdir.mkdir(parents=True, exist_ok=True)
    return str(workdir)


class SandboxSecurity:
    """Enforces sandbox security boundaries for tools.

    Write operations are restricted to the memory path.
    Read operations additionally allow the project working directory.
    """

    def __init__(self, allowed_paths: List[str] = None, max_file_size_mb: int = 10):
        self.allowed_paths = allowed_paths or []
        self.max_file_size_bytes = max_file_size_mb * 1024 * 1024

    def _write_roots(self) -> List[str]:
        """Absolute paths where writes are permitted."""
        roots = [str(Path(get_memory_path()).resolve())]
        for p in self.allowed_paths:
            roots.append(str(Path(p).expanduser().resolve()))
        return roots

    def _read_roots(self) -> List[str]:
        """Absolute paths where reads are permitted (writes + cwd)."""
        return self._write_roots() + [str(Path.cwd().resolve())]

    def is_path_allowed(self, path: str, write: bool = False) -> bool:
        """Check if path is within allowed sandbox directories."""
        path_abs = str(Path(path).expanduser().resolve())
        roots = self._write_roots() if write else self._read_roots()
        return any(path_abs.startswith(r) for r in roots)

    def is_write_allowed(self, path: str) -> bool:
        return self.is_path_allowed(path, write=True)

    def is_file_size_allowed(self, size: int) -> bool:
        """Check if file size is within limits."""
        return size <= self.max_file_size_bytes

    def is_file_size_allowed(self, size: int) -> bool:
        """Check if file size is within limits."""
        return size <= self.max_file_size_bytes


class CapabilityDefinition:
    """
    Defines a tool with metadata, execution logic, and security levels.

    The `executor` field controls how the tool is run:
      {"type": "builtin"}                                — hardcoded handler (default)
      {"type": "shell", "command": "python3 /path/script.py"}  — subprocess, JSON on stdin/stdout
      {"type": "python", "module": "my.module", "function": "run"} — importlib + call
      {"type": "mcp_proxy", "tool": "mcp__Server__tool_name"}     — proxy to MCP tool
    """

    def __init__(
        self,
        name: str,
        description: str,
        danger_level: str = "low",
        version: str = "1.0.0",
        requires_auth: bool = False,
        created_at: str = None,
        created_by: str = "system",
        parameters: Dict[str, Any] = None,
        executor: Dict[str, Any] = None,
        category: str = "",
    ):
        self.name = name
        self.description = description
        self.danger_level = danger_level  # low, medium, high, critical
        self.version = version
        self.requires_auth = requires_auth
        self.created_at = created_at or datetime.now().isoformat()
        self.created_by = created_by
        # JSON schema for the tool's arguments (OpenAI function-calling format)
        self.parameters = parameters or {"type": "object", "properties": {}, "required": []}
        # How to run the tool — defaults to builtin (hardcoded handler lookup)
        self.executor: Dict[str, Any] = executor or {"type": "builtin"}
        # Tool catalog category (memory, file, web, exec, comms, browser, terminal, ...)
        self.category = category

    def to_openai_function(self) -> Dict[str, Any]:
        """Return the OpenAI-compatible function definition for LLM tool calling."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "name": self.name,
            "description": self.description,
            "danger_level": self.danger_level,
            "version": self.version,
            "requires_auth": self.requires_auth,
            "created_at": self.created_at,
            "created_by": self.created_by,
            "parameters": self.parameters,
            "executor": self.executor,
        }
        if self.category:
            d["category"] = self.category
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CapabilityDefinition":
        return cls(
            name=data["name"],
            description=data["description"],
            danger_level=data.get("danger_level", "low"),
            version=data.get("version", "1.0.0"),
            requires_auth=data.get("requires_auth", False),
            created_at=data.get("created_at"),
            created_by=data.get("created_by", "system"),
            parameters=data.get("parameters"),
            executor=data.get("executor"),
            category=data.get("category", ""),
        )


class CapabilityRegistry:
    """Dynamic tool registry that can be updated at runtime.

    Two-layer loading — system layer first, personal layer second (wins on conflict):
      1. config/dynamic_tools.json          — system defaults (repo, read-only)
      2. ~/.memory/config/dynamic_tools.json — user custom tools (personal, writable)

    add_tool() / remove_tool() always write to the personal layer so user changes
    survive git pulls and are never mixed into the repo.
    """

    def __init__(self, registry_path: str = None):
        config_dir = os.path.join(os.path.dirname(__file__), "..", "..", "config")
        self.registry_path = registry_path or os.path.join(config_dir, "dynamic_tools.json")
        self.personal_registry_path = os.path.join(
            get_memory_path(), "config", "dynamic_tools.json"
        )
        self.memory_path = get_memory_path()
        self.example_registry_path = os.path.join(
            config_dir, "examples", "dynamic_tools.example.json"
        )
        self.sandbox = SandboxSecurity(allowed_paths=self._load_sandbox_allowed_paths())
        self._memory_service = None
        self._mcp_registry = None
        self._mcp_client_manager = None
        self._scheduler = None
        # task_id/dispatch_depth/role_id/available_tools are NOT instance
        # attributes -- they live in the shared ContextVars imported above
        # (cv_task_id etc.), set via set_task_context() below. A plain
        # instance attribute here would be shared mutable state across every
        # concurrently-running asyncio task that touches this (singleton)
        # registry -- see set_task_context()'s docstring and
        # ~/.memory/research/scheduler_concurrency_context_race_2607.md.
        self._tools: Dict[str, CapabilityDefinition] = {}
        self._ensure_registry_seeded()
        self._load_registry()
        self._register_builtins()

    def _load_sandbox_allowed_paths(self) -> List[str]:
        """Load additional allowed paths from policy config."""
        try:
            import json
            policy_path = Path(get_memory_path()) / "config" / "safety_policy.json"
            if policy_path.exists():
                data = json.loads(policy_path.read_text())
                paths = data.get("sandbox_policy", {}).get("allowed_paths", [])
                return [p for p in paths if p != "~/.memory/"]  # memory path is already included
        except Exception:
            pass
        return []

    def _ensure_registry_seeded(self):
        """Seed runtime registry from example template if runtime file is missing."""
        if os.path.exists(self.registry_path):
            return
        try:
            os.makedirs(os.path.dirname(self.registry_path), exist_ok=True)
            if os.path.exists(self.example_registry_path):
                with open(self.example_registry_path, "r", encoding="utf-8") as src:
                    data = json.load(src)
                with open(self.registry_path, "w", encoding="utf-8") as dst:
                    json.dump(data, dst, indent=2)
        except Exception as e:
            print(f"Failed to seed tool registry from template: {e}")

    def _load_registry(self):
        """Load tools from system layer then personal layer (personal wins on conflict).

        Tools with enabled=false are skipped — they remain in the file for
        documentation and can be re-enabled by setting enabled=true.
        """
        # Layer 1: system defaults
        if os.path.exists(self.registry_path):
            try:
                with open(self.registry_path, "r") as f:
                    data = json.load(f)
                    for tool_data in data.get("tools", []):
                        if tool_data.get("enabled", True) is False:
                            continue
                        tool = CapabilityDefinition.from_dict(tool_data)
                        self._tools[tool.name] = tool
            except Exception as e:
                print(f"Failed to load system tool registry: {e}")

        # Layer 2: personal user tools (~/.memory/config/dynamic_tools.json)
        if os.path.exists(self.personal_registry_path):
            try:
                with open(self.personal_registry_path, "r") as f:
                    data = json.load(f)
                    for tool_data in data.get("tools", []):
                        if tool_data.get("enabled", True) is False:
                            continue
                        tool = CapabilityDefinition.from_dict(tool_data)
                        tool.created_by = tool_data.get("created_by", "user")
                        self._tools[tool.name] = tool  # overrides system if same name
            except Exception as e:
                print(f"Failed to load personal tool registry: {e}")

    def _save_registry(self):
        """Save user-created tools to the personal layer only.

        System tools (created_by='system') are never written back — they live
        in config/dynamic_tools.json and are managed via git.
        """
        try:
            os.makedirs(os.path.dirname(self.personal_registry_path), exist_ok=True)
            user_tools = [
                t.to_dict() for t in self._tools.values()
                if t.created_by != "system"
            ]
            data = {
                "last_updated": datetime.now().isoformat(),
                "tools": user_tools,
            }
            with open(self.personal_registry_path, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"Failed to save personal tool registry: {e}")

    def _register_builtins(self):
        """Register built-in tools."""
        builtins = [
            CapabilityDefinition(
                name="read_file",
                description="Read the full contents of a file. Returns raw text plus line_count and size_bytes. Always read a file before editing it.",
                danger_level="low",
                category="file",
                parameters={"type": "object", "properties": {
                    "path": {"type": "string", "description": "Absolute path or ~/… path to read"},
                }, "required": ["path"]},
            ),
            CapabilityDefinition(
                name="write_file",
                description="Write or overwrite a file. Only paths inside ~/.memory/ are allowed — writes elsewhere are blocked by sandbox policy. Creates parent directories automatically.",
                danger_level="medium",
                category="file",
                parameters={"type": "object", "properties": {
                    "path": {"type": "string", "description": "Destination path (must be under ~/.memory/)"},
                    "content": {"type": "string", "description": "Full file content to write"},
                }, "required": ["path", "content"]},
            ),
            CapabilityDefinition(
                name="list_files",
                description="List files and directories in a path.",
                danger_level="low",
                category="file",
                parameters={"type": "object", "properties": {
                    "path": {"type": "string", "description": "Directory path to list"},
                }, "required": ["path"]},
            ),
            CapabilityDefinition(
                name="search_in_files",
                description="Search for text across files using grep/ripgrep.",
                danger_level="low",
                category="file",
                parameters={"type": "object", "properties": {
                    "query": {"type": "string", "description": "Text or regex query to search for"},
                    "path": {"type": "string", "description": "Directory or file to search in"},
                }, "required": ["query"]},
            ),
            CapabilityDefinition(
                name="task_complete",
                description=(
                    "Signal that your task is fully done and provide your final answer. "
                    "Call this instead of writing <FINAL_ANSWER> tags. "
                    "Use 'answer' for a concise summary of what was accomplished. "
                    "Do NOT call this until the work is genuinely complete — "
                    "all required files written, all required actions taken."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "answer": {
                        "type": "string",
                        "description": "Summary of what was accomplished and any key results.",
                    },
                }, "required": ["answer"]},
            ),
            CapabilityDefinition(
                name="bash_exec",
                description=(
                    "Run shell commands on this machine. Accepts a single command string "
                    "or a list of commands to execute sequentially. Destructive and "
                    "privileged commands remain blocked by the sandbox policy."
                ),
                danger_level="high",
                requires_auth=True,
                category="exec",
                parameters={"type": "object", "properties": {
                    "commands": {
                        "description": "Shell command or list of shell commands to run sequentially",
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "command": {
                        "type": "string",
                        "description": "Backward-compatible alias for a single shell command",
                    },
                }, "required": []},
            ),
            CapabilityDefinition(
                name="scheduler_add_task",
                description=(
                    "Schedule a new task for another agent. Use this to hand off work to a "
                    "specialist role after completing your own step — e.g. a provisioner queuing "
                    "a reviewer, or a researcher queuing a code reviewer. "
                    "The new task runs asynchronously; this tool returns immediately."
                ),
                danger_level="medium",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "task_id":    {"type": "string", "description": "Unique task identifier (snake_case)"},
                    "role_id":    {"type": "string", "description": "Role to run the task as (e.g. 'researcher', 'reviewer')"},
                    "goal":       {"type": "string", "description": "Full goal/instructions for the new task"},
                    "available_tools": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Tools the new task may use. Defaults to role's capabilities."
                    },
                    "max_iterations": {"type": "integer", "description": "Max iterations (default 10)"},
                    "priority":   {"type": "string", "enum": ["low", "normal", "high"], "description": "Task priority"},
                }, "required": ["task_id", "role_id", "goal"]},
            ),
            CapabilityDefinition(
                name="coding_job_launch",
                description=(
                    "Start a supervised long-running coding job and return at once. A third-party coding agent "
                    "(OpenCode) works alone in its own sandbox clone of the repo on branch wip_<job_id>, a checker "
                    "watches it every 5 minutes and the PM (Paul) steps in when it stalls. The job ends at an open "
                    "pull request, never a merge. The goal MUST carry done_when, out_of_scope and verify_by. "
                    "Use this instead of driving the coding agent turn by turn when the work will take more than "
                    "one task's worth of steps."
                ),
                danger_level="medium",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "job_id": {"type": "string", "description": "3-40 chars, a-z 0-9 _"},
                    "repo": {"type": "string", "description": "git URL to clone, e.g. git@github.com:AvengerMoJo/MoJoAssistant.git"},
                    "goal": {"type": "string"},
                    "done_when": {"type": "string", "description": "Observable completion condition"},
                    "out_of_scope": {"type": "string"},
                    "verify_by": {"type": "string", "description": "How the result is checked"},
                    "category": {"type": "string", "description": "Kind of work (docs, tests, feature, bugfix...); Bonsai calibrates the budget per category"},
                    "budget": {"type": "object", "description": "Optional {max_hours, max_steps}; omit to use Bonsai's calibrated budget"},
                }, "required": ["job_id", "repo", "goal", "done_when", "out_of_scope", "verify_by"]},
            ),
            CapabilityDefinition(
                name="coding_job_status",
                description=(
                    "Status of supervised coding jobs: state, branch, steps, last check, PM decisions, budget and "
                    "where the budget came from. Give job_id for one job; omit it to list all jobs."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "job_id": {"type": "string"},
                }, "required": []},
            ),
            CapabilityDefinition(
                name="list_roles",
                description=(
                    "List all available agent roles that can be used with dispatch_subtask or "
                    "scheduler_add_task. Returns role IDs, names, capabilities, and whether each "
                    "role is valid (has a loadable definition). Always call this before dispatching "
                    "to verify the target role exists."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "capability": {
                        "type": "string",
                        "description": "Filter by capability (e.g. 'web', 'file', 'exec'). Omit to list all.",
                    },
                }, "required": []},
            ),
            CapabilityDefinition(
                name="project_list",
                description=(
                    "List every tracked Project as a compact index row (id, name, status, "
                    "category, owner_role_id, current_state, items_done) -- NOT full item/note "
                    "detail, that would be huge across many projects. Distinct from a scheduler "
                    "Task: a Project is not closed by one Done-when clause, it accumulates "
                    "feature/bug/update items over time, each independently tracked. Call this "
                    "before project_add_item/project_update_item_status to see what already "
                    "exists, then project_get for one project's full detail."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {}, "required": []},
            ),
            CapabilityDefinition(
                name="project_get",
                description=(
                    "Full detail for ONE project -- goal, current_state, and every checklist "
                    "item with its notes. Use this (not project_list) when you need to read "
                    "what's actually been done/decided on a specific project."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string"},
                }, "required": ["project_id"]},
            ),
            CapabilityDefinition(
                name="project_create",
                description=(
                    "Create a new Project — a persistent checklist for ongoing, multi-feature work "
                    "that doesn't fit a single bounded Task. Fails if project_id already exists — "
                    "call project_list first to check."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string", "description": "Unique, stable snake_case id"},
                    "name":       {"type": "string", "description": "Human-readable project name"},
                    "goal":       {"type": "string", "description": "What 'done' looks like for the project as a whole"},
                    "owner_role_id": {"type": "string", "description": "Role accountable for gaps found on this project (e.g. 'paul')"},
                }, "required": ["project_id", "name", "goal"]},
            ),
            CapabilityDefinition(
                name="project_add_item",
                description=(
                    "Add a feature/bug/update checklist item to an existing project. Fails if the "
                    "project doesn't exist (call project_create first) or the item_id is already "
                    "used on that project."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string"},
                    "item_id":    {"type": "string", "description": "Unique, stable snake_case id within this project"},
                    "kind":       {"type": "string", "enum": ["feature", "bug", "update"]},
                    "title":      {"type": "string"},
                    "status":     {"type": "string", "enum": ["todo", "in_progress", "done", "blocked"], "description": "Defaults to 'todo'"},
                    "notes":      {"type": "string", "description": "Scope, boundaries, acceptance criteria — whatever context future readers need"},
                }, "required": ["project_id", "item_id", "kind", "title"]},
            ),
            CapabilityDefinition(
                name="project_update_item_status",
                description=(
                    "Update a checklist item's status, notes, and/or link a Task id to it. Use "
                    "task_id to roll a scheduler Task's work up into this item (e.g. after "
                    "dispatch_subtask returns a task id for work on this item). This is the only "
                    "way item status should change — do not edit ~/.memory/projects/*.json directly."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string"},
                    "item_id":    {"type": "string"},
                    "status":     {"type": "string", "enum": ["todo", "in_progress", "done", "blocked"]},
                    "notes":      {"type": "string", "description": "Replaces existing notes if provided"},
                    "task_id":    {"type": "string", "description": "Scheduler Task id to append to this item's linked task_ids"},
                }, "required": ["project_id", "item_id", "status"]},
            ),
            CapabilityDefinition(
                name="project_set_workspace",
                description=(
                    "Link a project to the shared coding-agent workspace (git repo + "
                    "project_label) that any role/agent dispatched under this project_id "
                    "should resolve into. Once set, pass project_id (instead of project_label/"
                    "server_id) to dispatch_subtask and it auto-fills the right target -- no "
                    "need to remember or guess the label. Does NOT bootstrap the backend "
                    "itself; confirm project_label resolves (e.g. via sandbox_status) or "
                    "bootstrap it first (sandbox_request(kind='project', ...))."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id":     {"type": "string"},
                    "git_url":        {"type": "string", "description": "e.g. 'git@github.com:AvengerMoJo/MoJoAssistant.git'"},
                    "project_label":  {"type": "string", "description": "e.g. 'opencode+MoJoAssistant'"},
                }, "required": ["project_id", "git_url", "project_label"]},
            ),
            CapabilityDefinition(
                name="project_set_category",
                description=(
                    "Set a project's portfolio-level classification -- a holistic judgment "
                    "call (what kind of project is this, who does it serve), not a mechanical "
                    "status. Starting vocabulary: 'private' | 'public' | 'business' | "
                    "'goodwill' | 'optional', but any string is accepted -- the judgment about "
                    "what fits belongs to you, this just records it."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string"},
                    "category":   {"type": "string", "description": "e.g. 'private', 'public', 'business', 'goodwill', 'optional'"},
                }, "required": ["project_id", "category"]},
            ),
            CapabilityDefinition(
                name="project_archive",
                description=(
                    "Mark a project archived -- kept for history, not deleted, hidden from "
                    "the dashboard's active project list. Use when a project is finished, "
                    "abandoned, or merged into another project (state that in reason)."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "project_id": {"type": "string"},
                    "reason":     {"type": "string", "description": "Why it's being archived, e.g. 'merged into project X'"},
                }, "required": ["project_id"]},
            ),
            CapabilityDefinition(
                name="lm_status",
                description=("Read the LM Studio state of a host (local or evo-x3): CLI version, server, loaded models, installed and selected engines, hardware survey. Read-only."),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="lm_check_updates",
                description=("List the LM Studio runtime engines on a host with the installed and newest available version. Read-only."),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="lm_engine_plan",
                description=("Read-only plan for an engine update on a host: what is selected now and which new build would be installed and selected. Call this before lm_engine_apply and show it to the owner."),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="lm_smoke_test",
                description=("Load the host's small smoke-test model under the selected engine, run one chat and one tool call, and unload it. Uses GPU memory for a minute."),
                danger_level="medium",
                category="exec",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="lm_engine_apply",
                description=("Install the newest LM Studio engine for the selected engine family on a host, select it, verify with a fresh-load smoke test, and restore the previous selection automatically if verification fails. Loaded models keep running on the old engine until reloaded. Needs the owner's approval of the plan first."),
                danger_level="high",
                category="exec",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="lm_engine_rollback",
                description=("Restore the engine selection recorded before the last lm_engine_apply on a host and verify it with the smoke test."),
                danger_level="high",
                category="exec",
                parameters={"type": "object", "properties": {
                    "host": {"type": "string", "description": "Host name from config lmstudio_admin hosts, e.g. local or evo-x3"},
                }, "required": ["host"]},
            ),
            CapabilityDefinition(
                name="submit_plan",
                description=(
                    "Submit the plan for the owner request you are planning (planning tasks only). Give a one-sentence "
                    "summary and the steps; each step has id, role_id (an assistant that can execute it), goal (with "
                    "'Done when:', 'Out of scope:' and 'Verify by:' lines), level (L0 read-only, L1 drafts and notes, "
                    "L2 code/config/scheduled jobs, L3 shell/credentials/spend/outward-facing/irreversible) and "
                    "depends_on (earlier step ids). The plan is checked immediately: if it is rejected you get the "
                    "reason, fix it and submit again. Nothing runs until the owner approves."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "summary": {"type": "string", "description": "One sentence the owner can read on a phone"},
                    "steps": {"type": "array", "description": "The steps, in order", "items": {"type": "object", "properties": {
                        "id": {"type": "string"}, "role_id": {"type": "string"}, "goal": {"type": "string"},
                        "level": {"type": "string", "enum": ["L0", "L1", "L2", "L3"]},
                        "depends_on": {"type": "array", "items": {"type": "string"}}},
                        "required": ["id", "role_id", "goal", "level"]}},
                }, "required": ["summary", "steps"]},
            ),
            CapabilityDefinition(
                name="dispatch_subtask",
                description=(
                    "Dispatch a task to another agent role and WAIT for its result before continuing. "
                    "Use when you need a specialist to do work that you cannot do yourself — e.g. "
                    "a researcher dispatches to a provisioner to clone a repo, then reads the report. "
                    "The sub-task runs as a full agentic session; its final answer is returned here. "
                    "Max dispatch depth: 2 (sub-tasks cannot themselves dispatch further sub-tasks). "
                    "Prefer this over scheduler_add_task when you need the result in the current task. "
                    "Call list_roles first to verify the target role_id exists. "
                    "If the role needs a coding sandbox (executor='coding_agent', e.g. popo) or an "
                    "isolated bash_exec environment, set project_label instead of guessing a git_url or "
                    "relying on the role's default — that default caused a week-long outage when it was "
                    "pinned to a non-git_url server_id that could never auto-start. If the work belongs "
                    "to a tracked Project (see project_list), pass project_id instead — it auto-resolves "
                    "project_label/git_url from that project's linked workspace (set via "
                    "project_set_workspace) and rolls this sub-task into the project's checklist "
                    "automatically. Explicit project_label/git_url/server_id always win if both given."
                ),
                danger_level="medium",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "role_id":         {"type": "string", "description": "Role ID to run the sub-task as (must exist in ~/.memory/roles/ — call list_roles to check)"},
                    "goal":            {"type": "string", "description": "Full goal/instructions for the sub-task"},
                    "available_tools": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Tools the sub-task may use. Defaults to role's capabilities."
                    },
                    "max_iterations":  {"type": "integer", "description": "Max iterations for sub-task (default 10)"},
                    "timeout_s":       {"type": "integer", "description": "Seconds to wait for result (default 900)"},
                    "force":           {"type": "boolean", "description": "Bypass spec quality gate. Only use when the calling AI has already validated the spec with the user."},
                    "project_id":      {"type": "string", "description": "A tracked Project id (see project_list) to auto-resolve project_label/git_url from its linked workspace, and roll this sub-task into its checklist."},
                    "project_label":   {
                        "type": "string",
                        "description": (
                            "Preferred way to target a coding sandbox: 'agent+stack+repo' or 'agent+repo' "
                            "(e.g. 'opencode+python+mcp-buffer'). Resolved via the project registry to a "
                            "real git_url and used as the sub-task's server_id/backend automatically. If "
                            "the repo isn't registered yet, also pass git_url the first time. Call "
                            "sandbox_status first to see already-registered projects."
                        ),
                    },
                    "git_url":         {"type": "string", "description": "Git URL to register/use for project_label's repo, or to clone into a named_sandbox. Required the first time a new repo is referenced via project_label."},
                    "sandbox_name":    {"type": "string", "description": "For LLM-loop tasks (not coding_agent-executor roles): reuse a named sandbox created via sandbox_request(kind='named_sandbox')."},
                    "sandbox_required": {"type": "boolean", "description": "For LLM-loop tasks: force an isolated container even without a git_url."},
                    "working_dir":     {"type": "string", "description": "Initial working directory inside the sub-task's sandbox."},
                }, "required": ["role_id", "goal"]},
            ),
            CapabilityDefinition(
                name="sandbox_status",
                description=(
                    "See what sandbox/coding-agent backend options exist and whether they are live. "
                    "Returns three lists: 'known_projects' (registered repo labels like "
                    "'opencode+python+mcp-buffer' — pass the 'label' field as project_label in "
                    "dispatch_subtask/scheduler_add_task and it resolves + auto-starts automatically, "
                    "this is the preferred lookup), 'named_sandboxes' (LLM-loop isolated environments "
                    "created via sandbox_request, reusable across tasks by name), and "
                    "'coding_agent_servers' (the raw OpenCode project list known_projects resolves "
                    "against). Call this BEFORE dispatching work to a role that needs bash_exec "
                    "isolation or runs via a coding agent — if a prior dispatch to that role reported "
                    "its backend unreachable, check here to see what is actually available rather than "
                    "re-dispatching the identical task and hoping it works."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {}, "required": []},
            ),
            CapabilityDefinition(
                name="sandbox_request",
                description=(
                    "Create/reuse a named sandbox, register+start a coding project by label, or "
                    "auto-start an OpenCode project directly by git_url. "
                    "kind='project' (RECOMMENDED for coding work): resolves/registers a human label "
                    "like 'opencode+python+mcp-buffer' (agent+stack+repo, stack optional) via the "
                    "project registry and auto-starts it — pass git_url the first time a repo is "
                    "referenced. Returns the project_label to use in future dispatch_subtask calls. "
                    "prepare_hook on a project only affects the LLM-loop sandbox path "
                    "(project_label on a non-coding_agent role/dispatch) — it does NOT yet change how "
                    "OpenCode bootstraps a coding_agent-executor role's project (that still uses "
                    "OpenCodeManager's own SSH-deploy-key flow; see sandbox/hooks.py for the current "
                    "seam and known follow-up). "
                    "kind='named_sandbox': provisions or resumes an isolated container/host sandbox "
                    "under 'name' — pass the same name as sandbox_name in a subtask's config to make "
                    "that subtask reuse this exact environment instead of getting a fresh one. "
                    "kind='coding_agent_server': starts (or confirms running) an OpenCode project by "
                    "its raw git_url directly — lower-level than kind='project'; a role's server_id "
                    "must itself BE a git_url for auto-start to ever succeed, an arbitrary non-git_url "
                    "server_id can never be auto-started this way — that mismatch is what caused the "
                    "Popo/mcp-buffer-opencode incident. Prefer kind='project' unless you already have "
                    "an exact git_url in hand."
                ),
                danger_level="medium",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "kind": {
                        "type": "string", "enum": ["named_sandbox", "coding_agent_server", "project"],
                        "description": "Which kind of backend to request.",
                    },
                    "name": {
                        "type": "string",
                        "description": "For named_sandbox: the stable name to create/reuse. For coding_agent_server: the project's git_url (must be a real git URL). For project: the label 'agent+stack+repo' or 'agent+repo' (e.g. 'opencode+python+mcp-buffer'), or just the repo key if already registered.",
                    },
                    "backend": {
                        "type": "string", "enum": ["host", "docker", "cube"],
                        "description": "named_sandbox only: which backend to use. Defaults to sandbox.json default_backend.",
                    },
                    "git_url": {
                        "type": "string",
                        "description": "named_sandbox/project: optionally clone this repo into the sandbox on creation.",
                    },
                    "prepare_hook": {
                        "type": "string",
                        "description": (
                            "named_sandbox/project: which pluggable hook checks out git_url. Default "
                            "'git_clone_default'. Use 'git_clone_public_https' for a public repo (no "
                            "credentials needed) or 'git_clone_ssh_existing_key' with hook_params={"
                            "'ssh_key_path': ...} for a private repo with an existing deploy key. "
                            "For kind='project' this is saved with the registration and reused by "
                            "future project_label references. Call sandbox_status to list registered "
                            "hooks. Only affects the LLM-loop sandbox path, not OpenCode bootstrap."
                        ),
                    },
                    "hook_params": {
                        "type": "object",
                        "description": "named_sandbox only: extra params for prepare_hook.",
                    },
                }, "required": ["kind", "name"]},
            ),
            CapabilityDefinition(
                name="add_conversation",
                description=(
                    "Save a dialog exchange or key finding to this role's own private knowledge store. "
                    "Use to preserve important task context, decisions, or insights so they can be "
                    "recalled in future sessions via memory_search. "
                    "The dreaming pipeline will consolidate this later. "
                    "This writes to your own role-private store — not the user's personal memory."
                ),
                danger_level="low",
                category="knowledge",
                parameters={"type": "object", "properties": {
                    "user_message": {
                        "type": "string",
                        "description": "The user-side content of the exchange or the context/question",
                    },
                    "assistant_message": {
                        "type": "string",
                        "description": "The assistant-side content — findings, decisions, or response worth preserving",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["role", "framework"],
                        "default": "role",
                        "description": (
                            "'role' (default) — saved to your own private store, only you can retrieve it. "
                            "'framework' — saved to the shared framework store, all agents can retrieve it. "
                            "Use 'framework' only for tool bugs, workflow failures, or patterns every agent should know."
                        ),
                    },
                }, "required": ["user_message", "assistant_message"]},
            ),
            CapabilityDefinition(
                name="memory_search",
                description="Search your own role-scoped knowledge base (past task reflections, procedures, findings). This is your memory — not the user's personal conversations.",
                danger_level="low",
                category="knowledge",
                parameters={"type": "object", "properties": {
                    "query": {"type": "string", "description": "Search query to find relevant context"},
                    "max_items": {"type": "integer", "description": "Maximum results to return (default: 5, max: 20).", "default": 5},
                }, "required": ["query"]},
            ),
            CapabilityDefinition(
                name="task_session_read",
                description=(
                    "Read a scheduler task session from ~/.memory/task_sessions by task_id. "
                    "Use this instead of raw filesystem probing when you need iteration logs, "
                    "tool usage, or final answers from prior assistant tasks."
                ),
                danger_level="low",
                category="knowledge",
                parameters={"type": "object", "properties": {
                    "task_id": {"type": "string", "description": "Task id whose session should be loaded"},
                    "include_metadata": {
                        "type": "boolean",
                        "description": "Include per-message metadata when true",
                        "default": False,
                    },
                }, "required": ["task_id"]},
            ),
            CapabilityDefinition(
                name="task_report_read",
                description=(
                    "Read a normalized task report from ~/.memory/task_reports by task_id. "
                    "Use this when you need the structured completion record instead of the "
                    "full session transcript."
                ),
                danger_level="low",
                category="knowledge",
                parameters={"type": "object", "properties": {
                    "task_id": {"type": "string", "description": "Task id whose report should be loaded"},
                }, "required": ["task_id"]},
            ),
            CapabilityDefinition(
                name="ask_user",
                description=(
                    "Pause the task and ask the user a question. "
                    "Use when you need information only the user can provide. "
                    "The task will wait in WAITING_FOR_INPUT state until the user replies. "
                    "Do not use this for information you can gather with other tools.\n\n"
                    "IMPORTANT: If the user must pick from a fixed set of options, pass them "
                    "as the 'choices' list — do NOT embed numbered options in the question text. "
                    "Choices render as clickable buttons in Discord/Telegram; text-embedded "
                    "options do not."
                ),
                danger_level="low",
                category="comms",
                parameters={"type": "object", "properties": {
                    "question": {"type": "string", "description": "The question to ask the user. Do not embed options as numbered text — use the 'choices' parameter instead."},
                    "choices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of answer options to present as buttons (e.g. ['Option A', 'Option B', 'Cancel']). Always use this instead of listing options in the question text.",
                    },
                }, "required": ["question"]},
            ),
            CapabilityDefinition(
                name="web_search",
                description=(
                    "Search the web using Google Custom Search. "
                    "Returns titles, snippets, and URLs. "
                    "Requires GOOGLE_API_KEY and GOOGLE_SEARCH_ENGINE_ID environment variables."
                ),
                danger_level="low",
                category="web",
                parameters={"type": "object", "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "limit": {
                        "type": "integer",
                        "description": "Number of results to return (max 10, default 5)",
                        "default": 5,
                    },
                }, "required": ["query"]},
            ),
            CapabilityDefinition(
                name="fetch_url",
                description=(
                    "Fetch and return the plain-text content of a specific web page. "
                    "Strips HTML tags and returns readable text. "
                    "Only use on specific article or document URLs — NOT on site homepages, "
                    "section index pages, or search result pages. Those pages are mostly "
                    "navigation HTML and return thousands of tokens of unusable content. "
                    "Typical use: call web_search first, then fetch_url on a specific article "
                    "URL from the results when you need the full text."
                ),
                danger_level="low",
                category="web",
                parameters={"type": "object", "properties": {
                    "url": {"type": "string", "description": "URL to fetch"},
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters to return (default 8000)",
                        "default": 8000,
                    },
                }, "required": ["url"]},
            ),
            CapabilityDefinition(
                name="reason_tree_audit",
                description=(
                    "Audit multiple reviewer reports for conflicts before synthesizing.\n\n"
                    "WHEN TO USE: After dispatching 2 or more roles (e.g. carl + rebecca) to review\n"
                    "the same artifact. Call this tool with all final_answers BEFORE writing your\n"
                    "own synthesis. It will:\n"
                    "  1. Split each report into individual claims\n"
                    "  2. Group claims by subject across all reports\n"
                    "  3. Detect Conflict/Divergence Points (CDPs) — where reviewers contradict each other\n"
                    "  4. Return a structured summary: AGREEMENTS (safe to include) + CDPs (resolve first)\n\n"
                    "WHY: Majority vote silently buries minority-correct findings. If Carl and Popo say\n"
                    "'looks fine' but Rebecca found a line-level bug, naive synthesis sides with the\n"
                    "majority. This tool surfaces the conflict so you can apply the resolution rule:\n"
                    "specific line-number evidence beats generic 'looks fine' responses.\n\n"
                    "ALWAYS call this when you have 2+ reviewer reports. Never skip it to save time —\n"
                    "a buried CDP will cause the same bug to re-surface later."
                ),
                danger_level="low",
                category="orchestration",
                parameters={"type": "object", "properties": {
                    "reports": {
                        "type": "array",
                        "description": (
                            "List of reviewer reports to audit. Each entry must have:\n"
                            "  role_id: the reviewer's role name (e.g. 'carl', 'rebecca')\n"
                            "  final_answer: the full text of their report/final answer"
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "role_id":      {"type": "string", "description": "Reviewer role id"},
                                "final_answer": {"type": "string", "description": "Full report text"},
                            },
                            "required": ["role_id", "final_answer"],
                        },
                    },
                }, "required": ["reports"]},
            ),
        ]
        for tool in builtins:
            # Always overwrite builtins — code definition (including parameters schema)
            # must take precedence over any stale on-disk registry entry.
            self._tools[tool.name] = tool

        self._save_registry()

    def list_tools(self) -> Dict[str, Dict[str, Any]]:
        """List all tools with metadata."""
        return {name: tool.to_dict() for name, tool in self._tools.items()}

    def get_tool(self, name: str) -> Optional[CapabilityDefinition]:
        """Get tool definition by name."""
        return self._tools.get(name)

    def add_tool(self, tool: CapabilityDefinition) -> bool:
        """Add or update a user tool. Always saved to the personal layer."""
        if tool.created_by == "system":
            tool.created_by = "user"  # user-added tools are never system tools
        self._tools[tool.name] = tool
        self._save_registry()
        return True

    def remove_tool(self, name: str) -> bool:
        """Remove a user tool. System built-in tools cannot be removed."""
        tool = self._tools.get(name)
        if not tool:
            return False
        if tool.created_by == "system":
            return False  # system tools are protected; disable via role capabilities instead
        del self._tools[name]
        self._save_registry()
        return True

    def list_user_tools(self) -> List[CapabilityDefinition]:
        """Return only user-created tools (personal layer)."""
        return [t for t in self._tools.values() if t.created_by != "system"]

    def list_all_tools(self) -> List[CapabilityDefinition]:
        """Return all tools (system + user)."""
        return list(self._tools.values())

    async def execute_tool(
        self,
        name: str,
        args: Dict[str, Any],
        user_id: str = None,
    ) -> Dict[str, Any]:
        """Execute a tool, dispatching on executor type."""
        # Enforce available_tools allowlist set by the current task context.
        _enabled = _cv_enabled_tools.get()
        if _enabled is not None and name not in _enabled:
            return {
                "success": False,
                "error": (
                    f"Tool '{name}' is not in this task's available_tools list "
                    f"({', '.join(_enabled)}). "
                    "Remove it from your plan."
                ),
            }

        tool = self.get_tool(name)
        if not tool:
            return {"success": False, "error": f"Tool '{name}' not found"}

        if tool.danger_level == "critical" and not user_id:
            return {"success": False, "error": "Critical tools require authentication"}

        executor_type = tool.executor.get("type", "builtin")

        try:
            if executor_type == "shell":
                return await self._run_shell_executor(tool, args)
            elif executor_type == "python":
                return await self._run_python_executor(tool, args)
            elif executor_type == "mcp_proxy":
                return await self._run_mcp_proxy_executor(tool, args)
            elif executor_type == "external_mcp":
                return await self._run_external_mcp_executor(tool, args)
            else:
                # builtin: dispatch on tool name
                if name == "read_file":
                    return await self._read_file(args)
                elif name == "write_file":
                    return await self._write_file(args)
                elif name == "list_files":
                    return await self._list_files(args)
                elif name == "search_in_files":
                    return await self._search_in_files(args)
                elif name == "bash_exec":
                    return await self._bash_exec(args)
                elif name == "task_session_read":
                    return await self._task_session_read(args)
                elif name == "task_report_read":
                    return await self._task_report_read(args)
                elif name == "scheduler_add_task":
                    return await self._scheduler_add_task(args)
                elif name == "coding_job_launch":
                    return await self._coding_job_launch(args)
                elif name == "coding_job_status":
                    return await self._coding_job_status(args)
                elif name == "list_roles":
                    return await self._list_roles(args)
                elif name == "project_list":
                    return await self._project_list(args)
                elif name == "project_get":
                    return await self._project_get(args)
                elif name == "project_create":
                    return await self._project_create(args)
                elif name == "project_add_item":
                    return await self._project_add_item(args)
                elif name == "project_update_item_status":
                    return await self._project_update_item_status(args)
                elif name == "project_set_workspace":
                    return await self._project_set_workspace(args)
                elif name == "project_set_category":
                    return await self._project_set_category(args)
                elif name == "project_archive":
                    return await self._project_archive(args)
                elif name == "dispatch_subtask":
                    return await self._dispatch_subtask(args)
                elif name == "lm_status":
                    return await self._lm_admin("lm_status", args)
                elif name == "lm_check_updates":
                    return await self._lm_admin("lm_check_updates", args)
                elif name == "lm_engine_plan":
                    return await self._lm_admin("lm_engine_plan", args)
                elif name == "lm_smoke_test":
                    return await self._lm_admin("lm_smoke_test", args)
                elif name == "lm_engine_apply":
                    return await self._lm_admin("lm_engine_apply", args)
                elif name == "lm_engine_rollback":
                    return await self._lm_admin("lm_engine_rollback", args)
                elif name == "submit_plan":
                    return self._submit_plan(args)
                elif name == "reason_tree_audit":
                    return self._reason_tree_audit(args)
                elif name == "add_conversation":
                    return await self._add_conversation(args)
                elif name == "memory_search":
                    return await self._memory_search(args)
                elif name == "web_search":
                    return await self._web_search(args)
                elif name == "fetch_url":
                    return await self._fetch_url(args)
                elif name == "sandbox_status":
                    return await self._sandbox_status(args)
                elif name == "sandbox_request":
                    return await self._sandbox_request(args)
                else:
                    return {
                        "success": False,
                        "error": f"Tool '{name}' has no builtin handler",
                    }
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _read_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Read file contents."""
        path = args.get("path")
        if not path:
            return {"success": False, "error": "Missing 'path' parameter"}

        # Route through sandbox container when active
        try:
            from app.scheduler.sandbox.context import _cv_sandbox_handle
            sandbox_handle = _cv_sandbox_handle.get()
        except Exception:
            sandbox_handle = None

        if sandbox_handle is not None:
            try:
                from app.scheduler.sandbox.manager import SandboxManager
                content = await SandboxManager.load().read_file(sandbox_handle, path)
                lines = content.splitlines(keepends=True)
                return {
                    "success": True,
                    "content": content,
                    "line_count": len(lines),
                    "size_bytes": len(content.encode()),
                }
            except FileNotFoundError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"sandbox read_file: {e}"}

        if not self.sandbox.is_path_allowed(path):
            return {"success": False, "error": f"Path '{path}' not in sandbox"}

        path = os.path.expanduser(path)
        if not os.path.exists(path):
            return {"success": False, "error": f"File '{path}' not found"}

        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
                content = "".join(lines)
                return {
                    "success": True,
                    "content": content,
                    "line_count": len(lines),
                    "size_bytes": len(content.encode()),
                }
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _write_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Write content to file."""
        path = args.get("path")
        content = args.get("content")
        if not path or content is None:
            return {"success": False, "error": "Missing 'path' or 'content' parameter"}

        # Route through sandbox container when active
        try:
            from app.scheduler.sandbox.context import _cv_sandbox_handle
            sandbox_handle = _cv_sandbox_handle.get()
        except Exception:
            sandbox_handle = None

        if sandbox_handle is not None:
            try:
                from app.scheduler.sandbox.manager import SandboxManager
                await SandboxManager.load().write_file(sandbox_handle, path, content)
                return {"success": True, "message": f"Wrote {len(content)} bytes to {path}"}
            except Exception as e:
                return {"success": False, "error": f"sandbox write_file: {e}"}

        if not self.sandbox.is_write_allowed(path):
            return {"success": False, "error": f"Path '{path}' not in write sandbox (only ~/.memory/ allowed)"}

        path = os.path.expanduser(path)
        content_size = len(content.encode())
        if not self.sandbox.is_file_size_allowed(content_size):
            return {
                "success": False,
                "error": f"File size {content_size} exceeds limit",
            }

        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            return {
                "success": True,
                "message": f"Wrote {len(content)} bytes to {path}",
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _list_files(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List files and directories."""
        path = args.get("path", ".")

        # Route through sandbox container when active
        try:
            from app.scheduler.sandbox.context import _cv_sandbox_handle
            sandbox_handle = _cv_sandbox_handle.get()
        except Exception:
            sandbox_handle = None

        if sandbox_handle is not None:
            try:
                from app.scheduler.sandbox.manager import SandboxManager
                entries = await SandboxManager.load().list_files(sandbox_handle, path)
                return {"success": True, "path": path, "entries": entries, "count": len(entries)}
            except Exception as e:
                return {"success": False, "error": f"sandbox list_files: {e}"}

        if not self.sandbox.is_path_allowed(path):
            return {"success": False, "error": f"Path '{path}' not in sandbox"}

        path = os.path.expanduser(path)
        if not os.path.exists(path):
            return {"success": False, "error": f"Path '{path}' not found"}

        try:
            entries = []
            for entry in os.listdir(path):
                full_path = os.path.join(path, entry)
                stat = os.stat(full_path)
                entries.append(
                    {
                        "name": entry,
                        "is_dir": os.path.isdir(full_path),
                        "size": stat.st_size,
                        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    }
                )
            return {"success": True, "entries": entries, "path": path}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _search_in_files(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Search for text in files."""
        # Backward-compatible alias: older schemas/prompts used "pattern".
        # Canonical model-facing schema is now "query" so capability->tool
        # translation matches the runtime handler.
        query = args.get("query") or args.get("pattern")
        path = args.get("path", ".")
        if not query:
            return {"success": False, "error": "Missing 'query' parameter"}

        if not self.sandbox.is_path_allowed(path):
            return {"success": False, "error": f"Path '{path}' not in sandbox"}

        path = os.path.expanduser(path)
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["rg", "--json", query, path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                return {"success": True, "matches": [], "count": 0}

            matches = []
            for line in result.stdout.split("\n"):
                if line:
                    try:
                        data = json.loads(line)
                        if data.get("type") == "match":
                            matches.append(
                                {
                                    "path": data.get("data", {})
                                    .get("path", {})
                                    .get("text"),
                                    "line": data.get("data", {}).get("line_number"),
                                    "content": data.get("data", {})
                                    .get("lines", {})
                                    .get("text"),
                                }
                            )
                    except json.JSONDecodeError:
                        continue

            return {"success": True, "matches": matches, "count": len(matches)}
        except FileNotFoundError:
            return {"success": False, "error": "ripgrep (rg) not installed"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _task_session_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Read a task session by task_id."""
        try:
            from app.scheduler.session_storage import SessionStorage

            task_id = args.get("task_id")
            include_metadata = bool(args.get("include_metadata", False))
            if not task_id:
                return {"success": False, "error": "Missing 'task_id' parameter"}

            storage = SessionStorage()
            session = storage.load_session(task_id)
            if session is None:
                return {"success": False, "error": f"No session found for task '{task_id}'"}

            messages = []
            for msg in session.messages:
                entry = {
                    "role": msg.role,
                    "content": msg.content,
                    "timestamp": msg.timestamp,
                    "iteration": msg.iteration,
                }
                if msg.tool_call_id:
                    entry["tool_call_id"] = msg.tool_call_id
                if msg.tool_name:
                    entry["tool_name"] = msg.tool_name
                if include_metadata and msg.metadata:
                    entry["metadata"] = msg.metadata
                messages.append(entry)

            return {
                "success": True,
                "task_id": session.task_id,
                "session_status": session.status,
                "started_at": session.started_at,
                "completed_at": session.completed_at,
                "final_answer": session.final_answer,
                "error_message": session.error_message,
                "message_count": len(messages),
                "messages": messages,
                "metadata": session.metadata,
            }
        except Exception as e:
            return {"success": False, "error": f"Failed to read task session: {e}"}

    async def _task_report_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Read a task report by task_id."""
        try:
            task_id = args.get("task_id")
            if not task_id:
                return {"success": False, "error": "Missing 'task_id' parameter"}

            report_path = Path(self.memory_path) / "task_reports" / f"{task_id}.json"
            if not report_path.exists():
                return {"success": False, "error": f"No report found for task '{task_id}'"}

            with open(report_path, encoding="utf-8") as f:
                report = json.load(f)

            return {"success": True, "task_id": task_id, "report": report}
        except Exception as e:
            return {"success": False, "error": f"Failed to read task report: {e}"}

    async def _lm_admin(self, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch an lm_* tool to app.scheduler.lmstudio_admin (blocking work runs in a thread)."""
        import asyncio
        from app.scheduler import lmstudio_admin as lm
        host = str(args.get("host") or "").strip()
        ops = {"lm_status": lm.status, "lm_check_updates": lm.check_updates, "lm_engine_plan": lm.plan_engine_update,
               "lm_smoke_test": lm.smoke_test, "lm_engine_apply": lm.apply_engine_update, "lm_engine_rollback": lm.rollback}
        try:
            cfg = lm.load_config()
            result = await asyncio.to_thread(ops[tool], cfg, host)
            return {"success": True, **result}
        except lm.LmAdminError as exc:
            return {"success": False, "error": str(exc)}

    def _submit_plan(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Planner tool: validate the plan now and attach it to the request. Only a planning task of an open request."""
        from app.roles.role_manager import RoleManager as _RM
        from app.scheduler import intake
        task_id = _cv_task_id.get()
        task = self._scheduler.get_task(task_id) if (self._scheduler and task_id) else None
        origin = ((task.config if task else None) or {}).get("origin") or {}
        if origin.get("channel") != "intake" or origin.get("phase") != "plan":
            return {"success": False, "error": "submit_plan works only inside the planning task of an owner request"}
        req = intake.load_request(origin.get("request_id", ""))
        if req is None or req["status"] != "planning":
            return {"success": False, "error": "this request is no longer being planned"}
        try:
            plan = intake.validate_plan({"summary": args.get("summary"), "steps": args.get("steps")},
                                        intake.load_config(), lambda r: _RM().get(r) is not None)
        except intake.PlanError as exc:
            intake.ledger_append("plan_rejected", req["id"], reason=str(exc))
            return {"success": False, "error": f"plan rejected: {exc}. Fix it and call submit_plan again."}
        req["plan_candidate"] = plan
        intake.save_request(req)
        return {"success": True, "level": plan["level"], "steps": len(plan["steps"]), "hash": plan["hash"],
                "next": "The plan is recorded. Finish with a one-sentence answer. Do not submit again unless rejected."}

    def _inherited_ceiling(self) -> Optional[str]:
        """The permission ceiling of the task now calling a tool that creates tasks; its children may not exceed it."""
        task_id = _cv_task_id.get()
        parent = self._scheduler.get_task(task_id) if (self._scheduler and task_id) else None
        return (parent.config or {}).get("permission_ceiling") if parent is not None else None

    async def _scheduler_add_task(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Schedule a new task for another agent role."""
        if not self._scheduler:
            return {"success": False, "error": "Scheduler not available in this context"}

        from app.scheduler.models import Task, TaskResources
        import uuid

        task_id = args.get("task_id") or f"agent_task_{uuid.uuid4().hex[:8]}"
        role_id = args.get("role_id")
        goal = args.get("goal")

        if not role_id or not goal:
            return {"success": False, "error": "role_id and goal are required"}

        from app.roles.role_manager import RoleManager as _RM
        if _RM().get(role_id) is None:
            available = [r.get("id") for r in (_RM().list() or [])]
            return {
                "success": False,
                "__ask_user__": True,
                "question": (
                    f"I tried to dispatch a sub-task to role '{role_id}' but that role does not exist. "
                    f"Which role should handle this task instead?\n\n"
                    f"Task goal: {goal}\n\n"
                    f"Available roles: {available}"
                ),
                "choices": available,
            }

        config: Dict[str, Any] = {"goal": goal, "role_id": role_id}
        if args.get("available_tools"):
            config["available_tools"] = args["available_tools"]
        if self._inherited_ceiling():
            config["permission_ceiling"] = self._inherited_ceiling()
        for _key in ("project_label", "repo", "git_url", "server_id",
                     "sandbox_required", "sandbox_name", "working_dir",
                     "prepare_hook", "hook_params", "post_task_hook", "post_task_hook_params"):
            if args.get(_key) is not None:
                config[_key] = args[_key]

        resources = TaskResources(
            max_iterations=int(args.get("max_iterations", 10))
        )

        from app.scheduler.models import TaskPriority, TaskType
        priority_str = args.get("priority", "normal")
        # Map "normal" → "medium" for backwards compat; convert string → enum
        priority_str = "medium" if priority_str == "normal" else priority_str
        try:
            priority_enum = TaskPriority(priority_str.lower())
        except ValueError:
            priority_enum = TaskPriority.MEDIUM

        task = Task(
            id=task_id,
            type=TaskType.INTERNAL_ASSIGNMENT,
            priority=priority_enum,
            config=config,
            resources=resources,
            created_by="agent",
        )

        success = self._scheduler.add_task(task)
        if success:
            return {"success": True, "task_id": task_id, "message": f"Task '{task_id}' scheduled for role '{role_id}'"}
        return {"success": False, "error": f"Failed to schedule task '{task_id}' — may already exist"}

    MAX_DISPATCH_DEPTH = 2
    DISPATCH_POLL_INTERVAL_S = 3
    DISPATCH_DEFAULT_TIMEOUT_S = 900

    async def _list_roles(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List all valid agent roles available for dispatch."""
        import json as _json
        from app.config.paths import get_memory_subpath
        from pathlib import Path as _Path

        roles_dir = _Path(get_memory_subpath("roles"))
        capability_filter = args.get("capability")
        roles = []

        if roles_dir.exists():
            for entry in sorted(roles_dir.iterdir()):
                # Roles are defined by a JSON file: <role_id>.json
                json_file = roles_dir / f"{entry.name}.json"
                if entry.is_dir() and json_file.exists():
                    try:
                        data = _json.loads(json_file.read_text(encoding="utf-8"))
                        caps = data.get("capabilities", [])
                        if capability_filter and capability_filter not in caps:
                            continue
                        roles.append({
                            "role_id":      entry.name,
                            "name":         data.get("name", entry.name),
                            "capabilities": caps,
                            "purpose":      data.get("purpose", "")[:120],
                            "valid":        True,
                        })
                    except Exception as e:
                        roles.append({
                            "role_id": entry.name,
                            "name":    entry.name,
                            "valid":   False,
                            "error":   str(e),
                        })
                elif entry.suffix == ".json":
                    # Standalone JSON without a dir — also valid
                    role_id = entry.stem
                    try:
                        data = _json.loads(entry.read_text(encoding="utf-8"))
                        caps = data.get("capabilities", [])
                        if capability_filter and capability_filter not in caps:
                            continue
                        if not any(r["role_id"] == role_id for r in roles):
                            roles.append({
                                "role_id":      role_id,
                                "name":         data.get("name", role_id),
                                "capabilities": caps,
                                "purpose":      data.get("purpose", "")[:120],
                                "valid":        True,
                            })
                    except Exception:
                        pass

        return {
            "success": True,
            "count": len(roles),
            "roles": roles,
            "tip": (
                "Use dispatch_subtask(role_id=...) with any role where valid=True. "
                "If none match your need, use ask_user to request a new role."
            ),
        }

    async def _project_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List every tracked Project as a compact index row (id, name,
        status, category, owner, current_state, items_done) -- not full
        to_dict() per project. Found live 2026-10-03: full detail (every
        item, every note) hit 100K+ chars with ~10 real projects, and a
        role calling this as its FIRST tool call in a fresh dispatch
        contributed directly to exhausting its iteration budget before any
        real work happened. Use project_get-shaped access (or the project()
        MCP hub's action='get') for one project's full detail."""
        from app.scheduler.project_tracker import list_projects

        try:
            projects = list_projects()
        except Exception as e:
            return {"success": False, "error": str(e)}

        rows = []
        for p in projects:
            total = len(p.items)
            done = sum(1 for it in p.items if it.status == "done")
            rows.append({
                "id": p.id, "name": p.name, "status": p.status,
                "category": p.category, "owner_role_id": p.owner_role_id,
                "current_state": p.current_state,
                "items_done": f"{done}/{total}",
            })

        return {
            "success": True,
            "count": len(projects),
            "projects": rows,
        }

    async def _project_get(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Full detail for one project -- goal, current_state, every item+notes."""
        from app.scheduler.project_tracker import load_project

        project_id = args.get("project_id")
        if not project_id:
            return {"success": False, "error": "project_id is required"}

        try:
            project = load_project(project_id)
        except Exception as e:
            return {"success": False, "error": str(e)}
        if project is None:
            return {"success": False, "error": f"Project {project_id!r} not found"}

        return {"success": True, "project": project.to_dict()}

    async def _project_create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Create a new Project checklist."""
        from app.scheduler.project_tracker import create_project

        project_id = args.get("project_id")
        name = args.get("name")
        goal = args.get("goal")
        if not project_id or not name or not goal:
            return {"success": False, "error": "project_id, name, and goal are all required"}

        try:
            project = create_project(
                project_id=project_id,
                name=name,
                goal=goal,
                owner_role_id=args.get("owner_role_id"),
            )
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    async def _project_add_item(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Add a checklist item to an existing Project."""
        from app.scheduler.project_tracker import add_item

        try:
            project = add_item(
                project_id=args.get("project_id"),
                item_id=args.get("item_id"),
                kind=args.get("kind"),
                title=args.get("title"),
                status=args.get("status", "todo"),
                notes=args.get("notes"),
            )
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    async def _project_update_item_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Update a checklist item's status/notes/linked task_id."""
        from app.scheduler.project_tracker import update_item_status

        try:
            project = update_item_status(
                project_id=args.get("project_id"),
                item_id=args.get("item_id"),
                status=args.get("status"),
                notes=args.get("notes"),
                task_id=args.get("task_id"),
            )
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    async def _project_set_workspace(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Link a project to its shared coding-agent workspace."""
        from app.scheduler.project_tracker import set_workspace

        project_id = args.get("project_id")
        git_url = args.get("git_url")
        project_label = args.get("project_label")
        if not project_id or not git_url or not project_label:
            return {"success": False, "error": "project_id, git_url, and project_label are all required"}

        try:
            project = set_workspace(project_id, git_url, project_label)
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    async def _project_set_category(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Set a project's portfolio-level classification."""
        from app.scheduler.project_tracker import set_category

        project_id = args.get("project_id")
        category = args.get("category")
        if not project_id or not category:
            return {"success": False, "error": "project_id and category are both required"}

        try:
            project = set_category(project_id, category)
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    async def _project_archive(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Mark a project archived."""
        from app.scheduler.project_tracker import archive_project

        project_id = args.get("project_id")
        if not project_id:
            return {"success": False, "error": "project_id is required"}

        try:
            project = archive_project(project_id, reason=args.get("reason"))
        except ValueError as e:
            return {"success": False, "error": str(e)}

        return {"success": True, "project": project.to_dict()}

    def _reason_tree_audit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Audit multiple reviewer reports for Conflict/Divergence Points.

        HOW IT WORKS
        ─────────────
        1. ATOMIZE — each final_answer is split into individual claim sentences/bullets.
        2. GROUP — claims are clustered by their subject (file, function, concept).
        3. DETECT CDPs — where one role says "positive/ok" and another says
           "negative/broken" about the same subject, that's a CDP.
        4. SUMMARIZE — returns AGREEMENTS (safe to use) + CDPs (must resolve first)
           with a resolution guide: specific line-number evidence wins over generic
           "looks fine" or "blocked by env" responses.

        WHY NOT MAJORITY VOTE
        ──────────────────────
        If 2 roles say "ok" and 1 says "bug on line 29", majority vote silently
        drops the correct finding. CDP detection surfaces it so the LLM can apply
        the resolution guide and side with the specific evidence.
        """
        from app.scheduler.evals.reasoning_tree import reason_tree_audit

        reports = args.get("reports", [])
        if not reports:
            return {"success": False, "error": "No reports provided"}

        result = reason_tree_audit(reports)
        return {
            "success": True,
            "reports_audited": len(reports),
            "cdps_found": len(result.cdps),
            "agreements_found": len(result.convergences),
            "token_savings_estimate": result.token_savings_estimate,
            "audit_summary": result.summary_text,
            "next_step": (
                "Read the AGREEMENTS and CDPs above carefully. "
                "For each CDP, apply the resolution guide (specific evidence beats generic). "
                "Then write your synthesis using confirmed + resolved findings."
            ),
        }

    def _check_protected_paths(self, goal: str) -> List[str]:
        """Return protected paths mentioned in goal text, or empty list if none."""
        try:
            from app.config.paths import get_memory_path
            infra_path = Path(get_memory_path()) / "config" / "infra_context.json"
            data = json.loads(infra_path.read_text(encoding="utf-8"))
            protected = data.get("protected_paths", [])
        except Exception:
            return []
        return [p for p in protected if p in goal]

    async def _dispatch_subtask(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Dispatch a sub-task to another agent role and block until it completes.

        Creates a Task with parent linkage, adds it to the scheduler queue, then
        polls until done (or timeout). Returns the sub-task's final_answer.
        """
        if not self._scheduler:
            return {"success": False, "error": "Scheduler not available in this context"}

        # Read once at the top and reuse -- these come from ContextVars (this
        # asyncio task's own isolated copy), not shared instance state, so a
        # single consistent read here is correct even though the coroutine
        # `await`s (and therefore yields to other concurrently-running tasks)
        # further down in this same function.
        _task_id = _cv_task_id.get()
        _dispatch_depth = _cv_dispatch_depth.get()
        if _dispatch_depth >= self.MAX_DISPATCH_DEPTH:
            return {
                "success": False,
                "error": (
                    f"Max dispatch depth ({self.MAX_DISPATCH_DEPTH}) reached. "
                    "Sub-tasks cannot dispatch further sub-tasks."
                ),
            }

        import asyncio
        import uuid
        from app.scheduler.models import Task, TaskType, TaskPriority, TaskResources

        role_id = args.get("role_id")
        goal = args.get("goal")
        if not role_id or not goal:
            return {"success": False, "error": "role_id and goal are required"}

        # A role may be limited to named targets (role field dispatch_allowed_roles); no field = unrestricted.
        caller = _cv_role_id.get()
        if caller:
            from app.roles.role_manager import RoleManager as _RM
            caller_role = _RM().get(caller) or {}
            allowed = caller_role.get("dispatch_allowed_roles")
            if allowed is not None and role_id not in allowed:
                return {
                    "success": False,
                    "error": f"Role '{caller}' may only dispatch to {allowed}; '{role_id}' is not allowed.",
                }

        # Spec quality gate — reject vague or incomplete goals at the dispatch boundary
        if not args.get("force"):
            from app.scheduler.spec_qualifier import classify_goal
            spec_result = classify_goal(goal)
            if not spec_result.passed:
                return {
                    "success": False,
                    "error": "spec_quality_gate",
                    "quality": spec_result.quality,
                    "score": spec_result.score,
                    "missing": spec_result.missing,
                    "feedback": spec_result.feedback,
                }

        # A subtask never runs above the level its parent was approved for (also when it waits for a proposal gate).
        _ceiling = self._inherited_ceiling()

        # Gate tasks that touch protected infrastructure paths
        matched_paths = self._check_protected_paths(goal)
        if matched_paths:
            gate_id = f"proposal_gate_{uuid.uuid4().hex[:8]}"
            gate_task = Task(
                id=gate_id,
                type=TaskType.DREAMING,
                priority=TaskPriority.HIGH,
                config={
                    "mode": "proposal_gate",
                    "proposal_text": (
                        f"Agent `{role_id}` wants to dispatch a task touching protected paths:\n"
                        f"**Paths:** {', '.join(f'`{p}`' for p in matched_paths)}\n\n"
                        f"**Goal:**\n{goal}"
                    ),
                    "on_approve_task": {
                        "type": "internal_assignment",
                        "priority": "medium",
                        "config": {"goal": goal, "role_id": role_id,
                                   **({"available_tools": args["available_tools"]}
                                      if args.get("available_tools") else {}),
                                   **({"permission_ceiling": _ceiling} if _ceiling else {})},
                    },
                },
                resources=TaskResources(),
                created_by="dispatch_guard",
                parent_task_id=_task_id,
            )
            self._scheduler.add_task(gate_task)
            return {
                "success": False,
                "error": (
                    f"Task touches protected paths {matched_paths}. "
                    f"A proposal has been submitted for owner approval (task: {gate_id}). "
                    "Do not retry — the task will be dispatched automatically if approved."
                ),
            }

        task_id = f"sub_{_task_id or 'unknown'}_{uuid.uuid4().hex[:6]}"
        timeout_s = int(args.get("timeout_s", self.DISPATCH_DEFAULT_TIMEOUT_S))

        config: Dict[str, Any] = {"goal": goal, "role_id": role_id}
        if args.get("available_tools"):
            config["available_tools"] = args["available_tools"]
        if _ceiling:
            config["permission_ceiling"] = _ceiling

        # project_id auto-resolves project_label/git_url from the Project's linked
        # workspace, so a dispatcher doesn't have to know/guess it (this is what a
        # guessed, never-bootstrapped server_id used to silently fail on). Explicit
        # project_label/git_url/server_id in args always win over the auto-resolved
        # values -- set first, then let the loop below override.
        _dispatch_project_id = args.get("project_id")
        if _dispatch_project_id:
            from app.scheduler.project_tracker import load_project
            _project = load_project(_dispatch_project_id)
            if _project is not None and _project.workspace:
                if _project.workspace.get("project_label"):
                    config["project_label"] = _project.workspace["project_label"]
                if _project.workspace.get("git_url"):
                    config["git_url"] = _project.workspace["git_url"]

        # Sandbox/project targeting — forwarded straight through to the sub-task's
        # config so a coding_agent-executor role (or the LLM-loop sandbox provisioner)
        # resolves the right environment. project_label is the preferred form
        # ("agent+stack+repo", e.g. "opencode+python+mcp-buffer") — see project_registry.
        for _key in ("project_label", "repo", "git_url", "server_id",
                     "sandbox_required", "sandbox_name", "working_dir",
                     "prepare_hook", "hook_params", "post_task_hook", "post_task_hook_params"):
            if args.get(_key) is not None:
                config[_key] = args[_key]

        task = Task(
            id=task_id,
            type=TaskType.INTERNAL_ASSIGNMENT,
            priority=TaskPriority.MEDIUM,
            config=config,
            resources=TaskResources(max_iterations=int(args.get("max_iterations", 10))),
            created_by="agent",
            parent_task_id=_task_id,
            dispatch_depth=_dispatch_depth + 1,
            project_id=_dispatch_project_id,
        )

        if not self._scheduler.add_task(task):
            return {"success": False, "error": f"Failed to queue sub-task '{task_id}'"}

        # Poll until complete or timeout
        elapsed = 0.0
        while elapsed < timeout_s:
            await asyncio.sleep(self.DISPATCH_POLL_INTERVAL_S)
            elapsed += self.DISPATCH_POLL_INTERVAL_S
            t = self._scheduler.get_task(task_id)
            if t is None:
                return {"success": False, "error": f"Sub-task '{task_id}' disappeared from queue"}
            if t.status.value == "waiting_for_input" and t.pending_question:
                # Infrastructure failures (coding-agent backend unreachable) are
                # reported via pending_question but are NOT a question a human
                # will ever answer via reply_to_task — nobody "replies" to fix
                # a missing backend. Left in place, these accumulate as
                # permanent orphans (this is exactly what caused a week of
                # stuck sub_paul_community_daily_* tasks). Genuine ask_user()
                # business questions use free-form text and won't match this
                # specific infra-failure signature, so auto-cleanup here is
                # narrowly scoped and safe for real HITL questions.
                from app.scheduler.models import is_infra_failure_question
                is_infra_failure = is_infra_failure_question(t.pending_question)
                if is_infra_failure:
                    self._scheduler.remove_task(task_id)
                return {
                    "success": False,
                    "task_id": task_id,
                    "error": "waiting_for_input",
                    "pending_question": t.pending_question,
                    "cleaned_up": is_infra_failure,
                    "hint": (
                        "This sub-task could never be resolved via reply_to_task (no coding-agent "
                        "backend is reachable for this role/target) and has been automatically "
                        "removed — no orphan left behind. Call sandbox_status to see what's "
                        "available, register the target project, and sandbox_request to bring "
                        "up a backend, then retry the dispatch with the right project_label. "
                        "Do not just re-dispatch the identical goal — it will fail identically."
                        if is_infra_failure else
                        "The sub-task is blocked on infrastructure, not still working — it will "
                        "NOT complete on its own. If the question mentions a coding agent backend "
                        "or sandbox being unreachable, call sandbox_status to see what's available "
                        "and sandbox_request to bring one up, then retry the dispatch. Do not "
                        "re-dispatch the identical task and expect a different result — escalate "
                        "with ask_user if you cannot resolve it yourself."
                    ),
                }
            if t.status.value in ("completed", "failed"):
                if t.status.value == "failed":
                    err = t.last_error
                    if not err and t.result:
                        err = t.result.error_message
                    if not err:
                        err = f"Sub-task failed without error detail (status={t.status.value}, retries={t.retry_count})"
                    # Role resolution failure — signal the parent orchestrator that
                    # ask_user is now permitted so it can ask which role to use.
                    if err and "Role resolution failed" in err:
                        try:
                            from app.scheduler.exec_context import cv_dispatch_blocked
                            cv_dispatch_blocked.set(True)
                        except Exception:
                            pass
                    return {
                        "success": False,
                        "task_id": task_id,
                        "error": err,
                        "hint": (
                            "Role not found. Call list_roles to see available roles, "
                            "then retry with a valid role_id or use ask_user to check with the user."
                        ) if err and "Role resolution failed" in err else None,
                    }
                result = t.result
                final_answer = ""
                if result:
                    final_answer = result.metrics.get("final_answer", "") if result.metrics else ""
                return {
                    "success": True,
                    "task_id": task_id,
                    "role_id": role_id,
                    "result": final_answer,
                }

        return {
            "success": False,
            "task_id": task_id,
            "error": f"Sub-task did not complete within {timeout_s}s timeout",
        }

    async def _sandbox_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List available sandbox/coding-agent backend options and their live status."""
        named_sandboxes: List[Dict[str, Any]] = []
        try:
            from app.scheduler.sandbox.base import list_handles
            for h in list_handles():
                named_sandboxes.append({
                    "name": h.name,
                    "task_id": h.task_id,
                    "backend": h.backend,
                    "state": h.state,
                    "working_dir": h.working_dir,
                })
        except Exception as e:
            named_sandboxes = [{"error": f"Could not list named sandboxes: {e}"}]

        coding_agent_servers: List[Dict[str, Any]] = []
        try:
            from app.mcp.agents.registry import AgentRegistry
            registry = AgentRegistry()
            opencode_mgr = registry._managers.get("opencode")
            if opencode_mgr is not None:
                result = await opencode_mgr.list_projects()
                coding_agent_servers = result.get("projects") or result.get("agents") or []
            else:
                coding_agent_servers = [{
                    "note": "OpenCode manager not enabled (ENABLE_OPENCODE env var not set)."
                }]
        except Exception as e:
            coding_agent_servers = [{"error": f"Could not list coding-agent servers: {e}"}]

        known_projects: List[Dict[str, Any]] = []
        try:
            from app.scheduler.sandbox.project_registry import list_projects
            live_git_urls = {
                p.get("git_url") for p in coding_agent_servers if isinstance(p, dict) and p.get("git_url")
            }
            for spec in list_projects():
                known_projects.append({
                    "label": f"{spec.preferred_agent}+{spec.stack}+{spec.repo}" if spec.stack
                             else f"{spec.preferred_agent}+{spec.repo}",
                    "repo": spec.repo,
                    "git_url": spec.git_url,
                    "stack": spec.stack,
                    "preferred_agent": spec.preferred_agent,
                    "prepare_hook": spec.prepare_hook,
                    "running": spec.git_url in live_git_urls,
                })
        except Exception as e:
            known_projects = [{"error": f"Could not list known projects: {e}"}]

        available_hooks: Dict[str, Any] = {}
        try:
            from app.scheduler.sandbox.hooks import list_hooks
            available_hooks = list_hooks()
        except Exception as e:
            available_hooks = {"error": f"Could not list hooks: {e}"}

        return {
            "success": True,
            "named_sandboxes": named_sandboxes,
            "coding_agent_servers": coding_agent_servers,
            "known_projects": known_projects,
            "available_hooks": available_hooks,
            "hint": (
                "known_projects is the recommended lookup: pass its 'label' (or 'repo') as "
                "project_label in dispatch_subtask/scheduler_add_task config — it resolves to "
                "the right git_url, prepare_hook, and auto-starts automatically, no manual "
                "server_id needed. If the project you need isn't listed, register it via "
                "sandbox_request(kind='project', label='<agent>+<repo>', git_url='<url>'), "
                "optionally with prepare_hook to pick a non-default checkout strategy — see "
                "available_hooks for options (e.g. 'git_clone_public_https' avoids needing any "
                "credentials for a public repo). named_sandboxes are for bash_exec/write_file "
                "isolation in the LLM tool loop — pass sandbox_name=<name> in a subtask's config "
                "to reuse one, with its own prepare_hook if it needs a git checkout. "
                "coding_agent_servers is the raw OpenCode project list (git_url-keyed) that "
                "known_projects/project_label resolve against."
            ),
        }

    async def _sandbox_request(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Create/reuse a named sandbox, or start a stopped coding-agent server."""
        kind = args.get("kind")
        name = args.get("name")
        if not kind or not name:
            return {"success": False, "error": "'kind' and 'name' are required"}

        if kind == "named_sandbox":
            try:
                import uuid
                from app.scheduler.sandbox.manager import SandboxManager
                mgr = SandboxManager.load()
                task_id = f"named-{name}-{uuid.uuid4().hex[:8]}"
                handle = await mgr.acquire_by_name(
                    name=name,
                    task_id=task_id,
                    git_url=args.get("git_url"),
                    backend_override=args.get("backend"),
                    prepare_hook=args.get("prepare_hook"),
                    hook_params=args.get("hook_params"),
                )
                return {
                    "success": True,
                    "name": handle.name,
                    "task_id": handle.task_id,
                    "backend": handle.backend,
                    "state": handle.state,
                    "working_dir": handle.working_dir,
                    "hint": f"Pass sandbox_name='{name}' in a subtask's config to reuse this sandbox.",
                }
            except Exception as e:
                return {"success": False, "error": f"Failed to create named sandbox: {e}"}

        elif kind == "coding_agent_server":
            try:
                from app.mcp.agents.registry import AgentRegistry
                registry = AgentRegistry()
                opencode_mgr = registry._managers.get("opencode")
                if opencode_mgr is None:
                    return {
                        "success": False,
                        "error": "OpenCode manager not enabled (ENABLE_OPENCODE env var not set).",
                    }
                result = await opencode_mgr.start_project(name)
                return result
            except Exception as e:
                return {"success": False, "error": f"Failed to start coding-agent server '{name}': {e}"}

        elif kind == "project":
            try:
                from app.scheduler.sandbox.project_registry import parse_label, resolve as resolve_project
                if "+" in name:
                    p_agent, p_stack, p_repo = parse_label(name)
                else:
                    p_agent, p_stack, p_repo = "opencode", "", name
                spec = resolve_project(
                    repo=p_repo,
                    git_url=args.get("git_url"),
                    stack=p_stack,
                    prepare_hook=args.get("prepare_hook"),
                )
                result: Dict[str, Any] = {
                    "success": True,
                    "repo": spec.repo,
                    "git_url": spec.git_url,
                    "stack": spec.stack,
                    "preferred_agent": spec.preferred_agent,
                    "prepare_hook": spec.prepare_hook,
                    "hint": (
                        f"Pass project_label='{spec.preferred_agent}+{spec.stack}+{spec.repo}' "
                        if spec.stack else
                        f"Pass project_label='{spec.preferred_agent}+{spec.repo}' "
                    ) + "in a subtask's config to target this project — it resolves and auto-starts automatically.",
                }
                if spec.preferred_agent == "opencode":
                    try:
                        from app.mcp.agents.registry import AgentRegistry
                        registry = AgentRegistry()
                        opencode_mgr = registry._managers.get("opencode")
                        if opencode_mgr is not None:
                            start_result = await opencode_mgr.start_project(spec.git_url)
                            result["opencode_status"] = start_result.get("status")
                        else:
                            result["opencode_status"] = "manager_not_enabled"
                    except Exception as e:
                        result["opencode_status"] = f"start_failed: {e}"
                return result
            except ValueError as e:
                return {"success": False, "error": str(e)}
            except Exception as e:
                return {"success": False, "error": f"Failed to resolve/start project '{name}': {e}"}

        else:
            return {"success": False, "error": f"Unknown kind '{kind}' — must be 'named_sandbox', 'coding_agent_server', or 'project'"}

    async def _coding_job_launch(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Start a supervised coding job (app/scheduler/coding_jobs.py); returns once the agent has its contract."""
        from app.scheduler import coding_jobs as cj
        spec = {k: v for k, v in args.items() if v not in (None, "")}
        spec.setdefault("role_id", getattr(self, "_role_id", None) or "popo")
        try:
            job = await asyncio.to_thread(cj.launch, spec)
        except cj.JobError as e:
            return {"success": False, "error": str(e)}
        return {"success": True, "job_id": job["job_id"], "branch": job["branch"], "sandbox": job["sandbox_path"],
                "budget": job["budget"], "budget_source": job["budget_source"],
                "note": "The agent works alone; the checker reviews it every 5 minutes and the owner is told only when needed."}

    async def _coding_job_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        from app.scheduler import coding_jobs as cj

        def brief(j):
            last = (j.get("checks") or [{}])[-1]
            return {"job_id": j["job_id"], "state": j["state"], "branch": j["branch"], "budget": j["budget"],
                    "budget_source": j.get("budget_source"), "started_at": j["started_at"], "last_check_at": j.get("last_check_at"),
                    "continues": j.get("continues", 0), "last_check": {k: last.get(k) for k in ("state", "end_reason")},
                    "last_decision": (last.get("review") or {}).get("decision")}
        try:
            if args.get("job_id"):
                return {"success": True, "job": brief(cj.load_job(args["job_id"]))}
            return {"success": True, "jobs": [brief(j) for j in cj.list_jobs()]}
        except cj.JobError as e:
            return {"success": False, "error": str(e)}

    async def _bash_exec(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute shell command(s) with safety limits."""
        from app.scheduler import bash_command as _bash
        raw_commands = args.get("commands", args.get("command"))
        if raw_commands is None:
            return {"success": False, "error": "Missing 'commands' parameter"}

        if isinstance(raw_commands, str):
            commands = [raw_commands]
        elif isinstance(raw_commands, list) and all(isinstance(cmd, str) for cmd in raw_commands):
            commands = raw_commands
        else:
            return {
                "success": False,
                "error": "'commands' must be a string or list of strings",
            }

        commands = [cmd.strip() for cmd in commands if cmd and cmd.strip()]
        if not commands:
            return {"success": False, "error": "No shell commands provided"}

        # Route through sandbox container when one is active for this task.
        # Inside a container the environment is isolated so the host blocklist
        # does not apply — the container is the sandbox.
        try:
            from app.scheduler.sandbox.context import _cv_sandbox_handle
            sandbox_handle = _cv_sandbox_handle.get()
        except Exception:
            sandbox_handle = None

        if sandbox_handle is not None:
            from app.scheduler.sandbox.manager import SandboxManager
            mgr = SandboxManager.load()
            results = []
            for command in commands:
                result = await mgr.exec(sandbox_handle, command, timeout=60)
                result["command"] = command
                results.append(result)
                if not result["success"]:
                    return {
                        "success": False,
                        "results": results,
                        "stdout": result.get("stdout", ""),
                        "stderr": result.get("stderr", ""),
                        "returncode": result.get("returncode", -1),
                        "error": f"Command failed: {command}",
                    }
            combined_stdout = "".join(r.get("stdout", "") for r in results)
            combined_stderr = "".join(r.get("stderr", "") for r in results)
            return {
                "success": True,
                "results": results,
                "stdout": combined_stdout,
                "stderr": combined_stderr,
                "returncode": 0,
                "executed": len(results),
            }

        # No active sandbox — run on host with blocklist protection.
        # Block destructive commands — everything else is allowed.
        # Rule: read/observe/query = OK; modify/delete/overwrite = blocked.
        BLOCKED_COMMANDS = {
            # Deletion / overwrite
            "rm", "rmdir", "shred", "unlink",
            # Disk / filesystem
            "dd", "mkfs", "fdisk", "parted", "wipefs", "mkswap",
            # Privilege escalation
            "sudo", "su", "doas", "pkexec",
            # Permission / ownership changes
            "chmod", "chown", "chgrp",
            # Process termination
            "kill", "killall", "pkill",
            # Package mutation
            "apt", "apt-get", "dpkg", "yum", "dnf", "pacman", "snap", "pip",
            # Network config changes
            "ifconfig", "ip link set", "iptables", "ufw",
            # Systemd service changes
            "systemctl", "service",
            # Reboot / shutdown
            "reboot", "shutdown", "halt", "poweroff",
            # User / group management
            "useradd", "userdel", "usermod", "groupadd", "passwd",
            # Overwrite shortcuts
            "mv", "cp", "tee", "truncate",
        }

        results = []
        for command in commands:
            # Every simple command is checked, not only the first word:
            # `ls && rm x` and `cat f; rm x` run under shell=True.
            simple = _bash.split_commands(command)
            if simple is None:
                return {
                    "success": False,
                    "error": f"Cannot parse command (unbalanced quote or backtick): {command}",
                    "results": results,
                }
            blocked = next((b for b in (_bash.base_name(t) for t in simple) if b in BLOCKED_COMMANDS), None)
            if blocked:
                return {
                    "success": False,
                    "error": (
                        f"Command '{blocked}' is blocked — destructive or privileged "
                        "commands are not permitted."
                    ),
                    "results": results,
                }

            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    command,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    cwd=_get_agent_workdir(),
                )
            except subprocess.TimeoutExpired:
                return {
                    "success": False,
                    "error": f"Command timed out (60s limit): {command}",
                    "results": results,
                }
            except Exception as e:
                return {
                    "success": False,
                    "error": str(e),
                    "results": results,
                }

            command_result = {
                "command": command,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
                "success": result.returncode == 0,
            }
            results.append(command_result)

            if result.returncode != 0 and not _bash.is_no_match(command, result.returncode):
                return {
                    "success": False,
                    "results": results,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "returncode": result.returncode,
                    "error": f"Command failed: {command}",
                }

        combined_stdout = "".join(item["stdout"] for item in results)
        combined_stderr = "".join(item["stderr"] for item in results)
        return {
            "success": True,
            "results": results,
            "stdout": combined_stdout,
            "stderr": combined_stderr,
            "returncode": 0,
            "executed": len(results),
        }

    async def _add_conversation(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save a dialog exchange to the role-private or shared framework knowledge store.

        scope='role' (default): writes to this role's private store.
        scope='framework': writes to the shared __framework__ store — all agents
            can retrieve it via _orient_from_memory. Use for tool bugs, workflow
            failures, or patterns every agent should know.
        """
        FRAMEWORK_ROLE_ID = "__framework__"

        user_message = args.get("user_message", "")
        assistant_message = args.get("assistant_message", "")
        scope = args.get("scope", "role")

        if not self._memory_service:
            return {"success": False, "error": "Memory service not available"}

        if not user_message and not assistant_message:
            return {"success": False, "error": "At least one of user_message or assistant_message is required"}

        try:
            import asyncio
            import inspect as _inspect

            role_id = _cv_role_id.get()
            target_role_id = FRAMEWORK_ROLE_ID if scope == "framework" else role_id

            document = ""
            if user_message:
                document += f"[user] {user_message}\n"
            if assistant_message:
                document += f"[assistant] {assistant_message}"

            metadata = {
                "type": "conversation",
                "role_id": role_id or "unknown",
                "scope": scope,
            }

            sig = _inspect.signature(self._memory_service.add_to_knowledge_base)
            if "role_id" in sig.parameters:
                await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: self._memory_service.add_to_knowledge_base(
                        document, metadata, role_id=target_role_id
                    ),
                )
            else:
                # Legacy service: no role isolation — write to shared store
                await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda: self._memory_service.add_to_knowledge_base(document, metadata),
                )

            store_label = "shared framework store" if scope == "framework" else "role-private knowledge store"
            return {
                "success": True,
                "message": f"Conversation saved to {store_label}",
                "scope": scope,
                "role_id": role_id,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _memory_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Search the agent's own role-scoped knowledge.

        Searches the role-private knowledge store when a role is active
        (set via set_task_context), falling back to the shared knowledge
        base.  Never searches the user's personal conversation history —
        that is the user's memory, not the agent's.
        """
        query = args.get("query", "")
        max_items = args.get("max_items", 5)

        if not self._memory_service:
            return {"success": False, "error": "Memory service not available"}

        try:
            role_id = _cv_role_id.get()
            import inspect as _inspect
            sig = _inspect.signature(self._memory_service._search_knowledge_base_async)
            if "role_id" in sig.parameters:
                results = await self._memory_service._search_knowledge_base_async(
                    query, max_items=max_items, role_id=role_id
                )
            elif role_id:
                # Legacy service: no role_id support — never leak shared user docs into an agent
                results = []
            else:
                results = await self._memory_service._search_knowledge_base_async(
                    query, max_items=max_items
                )
            return {
                "success": True,
                "query": query,
                "results": results,
                "count": len(results),
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def _web_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Google Custom Search API — returns titles, snippets, and URLs."""
        import urllib.request
        import urllib.parse

        query = args.get("query", "").strip()
        if not query:
            return {"success": False, "error": "query is required"}

        limit = min(int(args.get("limit", 5)), 10)

        api_key = os.environ.get("GOOGLE_API_KEY", "")
        cse_id = os.environ.get("GOOGLE_SEARCH_ENGINE_ID", "")
        if not api_key or not cse_id:
            return {
                "success": False,
                "error": (
                    "web_search is not configured. "
                    "Set GOOGLE_API_KEY and GOOGLE_SEARCH_ENGINE_ID environment variables. "
                    "Get a key at https://developers.google.com/custom-search/v1/overview "
                    "and create a search engine at https://programmablesearchengine.google.com/"
                ),
            }

        params = urllib.parse.urlencode({
            "key": api_key,
            "cx": cse_id,
            "q": query,
            "num": limit,
        })
        url = f"https://www.googleapis.com/customsearch/v1?{params}"

        try:
            import asyncio
            loop = asyncio.get_event_loop()
            raw = await loop.run_in_executor(
                None,
                lambda: urllib.request.urlopen(url, timeout=15).read().decode("utf-8"),
            )
            import json as _json
            data = _json.loads(raw)

            results = []
            for item in data.get("items", []):
                results.append({
                    "title": item.get("title", ""),
                    "url": item.get("link", ""),
                    "snippet": item.get("snippet", ""),
                })
            return {
                "success": True,
                "query": query,
                "results": results,
                "count": len(results),
            }
        except Exception as e:
            return {"success": False, "error": f"web_search failed: {e}"}

    async def _fetch_url(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Fetch the text content of a URL. Strips HTML tags, returns plain text."""
        import urllib.request
        import urllib.error

        url = args.get("url", "").strip()
        if not url:
            return {"success": False, "error": "url is required"}

        max_chars = int(args.get("max_chars", 8000))

        try:
            import asyncio
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "MoJoAssistant/1.0 (research agent)"},
            )
            loop = asyncio.get_event_loop()
            raw = await loop.run_in_executor(
                None,
                lambda: urllib.request.urlopen(req, timeout=20).read(),
            )

            # Detect encoding
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("latin-1", errors="replace")

            # Strip HTML tags with a simple regex
            import re
            text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
            text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.DOTALL | re.IGNORECASE)
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"&[a-zA-Z]+;", " ", text)
            text = re.sub(r"\s{3,}", "\n\n", text)
            text = text.strip()

            if len(text) > max_chars:
                text = text[:max_chars] + f"\n\n[truncated — {len(text) - max_chars} chars remaining]"

            return {
                "success": True,
                "url": url,
                "content": text,
                "length": len(text),
            }
        except urllib.error.HTTPError as e:
            return {"success": False, "error": f"HTTP {e.code}: {e.reason}"}
        except Exception as e:
            return {"success": False, "error": f"fetch_url failed: {e}"}

    async def _run_shell_executor(self, tool: "CapabilityDefinition", args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Shell executor: passes args as JSON on stdin, reads JSON result from stdout.

        Executor config:
          {"type": "shell", "command": "python3 ~/.memory/tools/my_tool.py"}
          {"type": "shell", "command": "/path/to/script.sh", "timeout": 30}

        Contract: script writes {"success": true/false, ...} JSON to stdout.
        """
        command = tool.executor.get("command", "")
        if not command:
            return {"success": False, "error": "Shell executor missing 'command'"}

        timeout = tool.executor.get("timeout", 60)
        command = os.path.expanduser(command)

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                shell=True,
                input=json.dumps(args),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if result.returncode != 0 and not result.stdout.strip():
                return {
                    "success": False,
                    "error": result.stderr.strip() or f"Process exited with code {result.returncode}",
                }
            output = result.stdout.strip()
            if output:
                try:
                    return json.loads(output)
                except json.JSONDecodeError:
                    # Non-JSON output — wrap it
                    return {"success": result.returncode == 0, "output": output}
            return {"success": result.returncode == 0}
        except subprocess.TimeoutExpired:
            return {"success": False, "error": f"Shell tool timed out ({timeout}s)"}

    async def _run_python_executor(self, tool: "CapabilityDefinition", args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Python executor: dynamically imports a module and calls a function.

        Executor config:
          {"type": "python", "module": "my_package.my_module", "function": "run"}

        The function must accept (args: dict) -> dict and return {"success": bool, ...}.
        """
        module_path = tool.executor.get("module", "")
        func_name = tool.executor.get("function", "run")
        if not module_path:
            return {"success": False, "error": "Python executor missing 'module'"}

        import importlib
        import asyncio
        try:
            mod = importlib.import_module(module_path)
        except ImportError as e:
            return {"success": False, "error": f"Cannot import module '{module_path}': {e}"}

        func = getattr(mod, func_name, None)
        if func is None:
            return {"success": False, "error": f"Function '{func_name}' not found in '{module_path}'"}

        try:
            if asyncio.iscoroutinefunction(func):
                result = await func(args)
            else:
                loop = asyncio.get_event_loop()
                result = await loop.run_in_executor(None, func, args)
            return result if isinstance(result, dict) else {"success": True, "result": result}
        except Exception as e:
            return {"success": False, "error": f"Python tool '{tool.name}' raised: {e}"}

    async def _run_mcp_proxy_executor(self, tool: "CapabilityDefinition", args: Dict[str, Any]) -> Dict[str, Any]:
        """
        MCP proxy executor: forwards the tool call to a named MCP tool.

        Executor config:
          {"type": "mcp_proxy", "tool": "mcp__MoJoAssistant__web_search"}

        This allows any registered MCP tool to be exposed to agentic agents
        without writing a builtin handler.
        """
        mcp_tool_name = tool.executor.get("tool", "")
        if not mcp_tool_name:
            return {"success": False, "error": "MCP proxy executor missing 'tool'"}

        # MCP proxy requires the ToolRegistry to be available
        if self._mcp_registry is None:
            return {
                "success": False,
                "error": "MCP proxy not available (no ToolRegistry set)",
            }

        try:
            result = await self._mcp_registry.execute(mcp_tool_name, args)
            if isinstance(result, dict):
                return result
            return {"success": True, "result": result}
        except Exception as e:
            return {"success": False, "error": f"MCP proxy '{mcp_tool_name}' failed: {e}"}

    async def _run_external_mcp_executor(self, tool: "CapabilityDefinition", args: Dict[str, Any]) -> Dict[str, Any]:
        """
        External MCP executor: forwards the call to a server managed by MCPClientManager.

        Executor config:
          {"type": "external_mcp", "server": "playwright", "tool": "browser_navigate"}
        """
        if self._mcp_client_manager is None:
            return {"success": False, "error": "External MCP not available (MCPClientManager not set)"}
        server_id = tool.executor.get("server", "")
        tool_name = tool.executor.get("tool", "")
        if not server_id or not tool_name:
            return {"success": False, "error": "external_mcp executor missing 'server' or 'tool'"}
        return await self._mcp_client_manager.call_tool(server_id, tool_name, args)

    def set_memory_service(self, memory_service):
        """Set memory service for memory_search tool."""
        self._memory_service = memory_service

    def set_mcp_registry(self, mcp_registry) -> None:
        """Set the MCP ToolRegistry for mcp_proxy executor support."""
        self._mcp_registry = mcp_registry

    def set_mcp_client_manager(self, manager) -> None:
        """Set the MCPClientManager for external_mcp executor support."""
        self._mcp_client_manager = manager

    def set_task_context(
        self,
        task_id: str,
        dispatch_depth: int = 0,
        role_id: Optional[str] = None,
        available_tools: Optional[list] = None,
    ) -> None:
        """Set the current task context so dispatch_subtask can link parent→child.

        Writes to shared ContextVars (imported from exec_context.py), not
        instance attributes -- this registry is a singleton reused across every
        concurrently-running asyncio task (scheduler tasks AND dashboard chat
        sessions), so a plain `self._current_*` attribute would let one task's
        context silently clobber another's between an `await` yield and its
        next read. ContextVar.set() only affects the calling asyncio task's own
        context, so this is safe under real concurrency -- see
        ~/.memory/research/scheduler_concurrency_context_race_2607.md for the
        incident this fixes.
        """
        _cv_task_id.set(task_id)
        _cv_dispatch_depth.set(dispatch_depth)
        _cv_role_id.set(role_id)  # used to scope memory_search to the active role
        # None means "no restriction"; an explicit list is enforced as an allowlist.
        _cv_enabled_tools.set(list(available_tools) if available_tools is not None else None)

    def set_scheduler(self, scheduler) -> None:
        """Set the Scheduler for scheduler_add_task tool support."""
        self._scheduler = scheduler

    def get_tools_by_category(self, category: str) -> List[str]:
        """Return all tool names whose category matches."""
        return [name for name, tool in self._tools.items() if tool.category == category]
