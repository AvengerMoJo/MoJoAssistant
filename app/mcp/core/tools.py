"""
Tool definitions and execution logic
File: app/mcp/core/tools.py
"""

from typing import Dict, Any, List
import os
import time
import threading
import asyncio
from datetime import datetime
from app.git.git_service import GitService

def _is_llm_model_path(path: str) -> bool:
    """Check if a dot-path targets a model field under api_models (e.g. 'api_models.lmstudio.model')."""
    import fnmatch

    return fnmatch.fnmatch(path, "api_models.*.model")

class ToolRegistry:
    """Registry of available tools and their execution"""

    def __init__(
        self, memory_service, config: Dict[str, Any] | None = None, logger=None
    ):
        self.memory_service = memory_service
        self.logger = logger

        # Load Google API config from environment if not provided
        if config is None:
            config = {}

        # Ensure Google API config is loaded
        if "google_api_key" not in config:
            from app.config.mcp_config import load_mcp_config

            mcp_config = load_mcp_config()
            config.update(mcp_config)

        self.config = config

        # Initialize git service
        self.git_service = GitService()

        # Initialize shared MCPClientManager — single instance for both tool
        # dispatch (AgenticExecutor) and lifecycle management (AgentRegistry).
        from app.scheduler.mcp_client_manager import MCPClientManager
        self._mcp_client_manager = MCPClientManager()

        # Initialize unified Agent Registry (replaces separate manager init)
        from app.mcp.agents.registry import AgentRegistry

        self.agent_registry = AgentRegistry(logger=logger,
                                            mcp_client_manager=self._mcp_client_manager)

        # Initialize persistent event log
        from app.mcp.adapters.event_log import EventLog

        self._event_log = EventLog()

        # Initialize role manager
        from app.roles.role_manager import RoleManager
        self._role_manager = RoleManager()

        # Initialize SSE notifier for real-time task events
        from app.mcp.adapters.sse import SSENotifier

        self._sse_notifier = SSENotifier(event_log=self._event_log)

        # Initialize push adapter manager (independent notification channels)
        from app.mcp.adapters.push.manager import PushAdapterManager

        self._push_manager = PushAdapterManager(event_log=self._event_log)
        self._push_manager.load_and_start()

        # Initialize Scheduler (pass memory_service for agentic tool use)
        from app.scheduler.core import Scheduler

        # max_concurrent was previously a hardcoded default (3), never
        # config-driven. Made configurable 2026-07-22 alongside the
        # concurrency-safety incident (shared mutable per-task context on a
        # singleton executor races under concurrent execution — see
        # ~/.memory/research/scheduler_concurrency_context_race_2607.md).
        # The queue itself has no size limit and doesn't need one; only the
        # concurrent-execution count matters for this class of race, so keep
        # it low and conservative until the contextvar fix lands and is
        # verified safe under real concurrency.
        _scheduler_max_concurrent = 3
        try:
            from app.config.config_loader import load_layered_json_config
            _sched_cfg = load_layered_json_config("config/scheduler_config.json")
            _scheduler_max_concurrent = int(_sched_cfg.get("max_concurrent", 3))
        except Exception:
            pass

        self.scheduler = Scheduler(
            logger=logger,
            memory_service=memory_service,
            sse_notifier=self._sse_notifier,
            mcp_client_manager=self._mcp_client_manager,
            push_manager=self._push_manager,
            event_log=self._event_log,
            max_concurrent=_scheduler_max_concurrent,
        )
        self.scheduler_thread = None

        # Auto-start scheduler in background thread
        self._start_scheduler_daemon()

        # Config module registry — each entry maps a module name to its
        # config file, description, sensitive key patterns, and change hook.
        self._config_modules = {
            "llm": {
                "file": "config/llm_config.json",
                "description": "LLM providers, models, and task routing",
                "sensitive_keys": ["api_models.*.api_key"],
                "on_change": self._on_llm_config_change,
            },
            "embedding": {
                "file": "config/embedding_config.json",
                "description": "Embedding models and memory settings",
                "sensitive_keys": [
                    "embedding_models.openai.api_key",
                    "embedding_models.cohere.api_key",
                ],
                "on_change": None,
            },
            "resource_pool": {
                "file": "config/resource_pool.json",
                "description": "LLM resource pool — flat resources dict. Each entry: type, provider, base_url, api_key_env, model, tier, priority, context_limit. User personal accounts live in ~/.memory/config/resource_pool.json.",
                "sensitive_keys": [],
                "on_change": self._on_resource_pool_config_change,
            },
            "capability_catalog": {
                "file": "config/capability_catalog.json",
                "description": "Capability catalog — maps concrete tool names to capability categories (memory, file, web, exec, comms). Assistant roles declare capabilities by category or explicit tool name; the scheduler translates capabilities into model-facing tool-call schemas at execution time. User custom entries live in ~/.memory/config/capability_catalog.json.",
                "sensitive_keys": [],
                "on_change": self._on_tool_catalog_change,
            },
            "tool_catalog": {
                "file": "config/tool_catalog.json",
                "description": "Tool metadata catalog — richer descriptions and category assignments shown to agents via list_tools(). System layer: config/tool_catalog.json. User custom tools: ~/.memory/config/tool_catalog.json. Drop a JSON entry there to add custom tools without touching system defaults.",
                "sensitive_keys": [],
                "on_change": self._on_tool_catalog_change,
            },
            "agentic_tools": {
                "file": "config/dynamic_tools.json",
                "description": "Dynamic tool registry for agentic LLM tasks - tools available to AI agents during execution. AI can add/remove tools with policy enforcement and automatic rollback.",
                "sensitive_keys": [],
                "ai_writable": True,
                "on_change": self._on_agentic_tools_change,
            },
            "agentic_prompts": {
                "file": "config/planning_prompts.json",
                "description": "Planning prompts for agentic LLM tasks - workflow prompts that guide AI agent behavior. AI can add/update prompts with versioning and rollback support.",
                "sensitive_keys": [],
                "ai_writable": True,
                "on_change": self._on_agentic_prompts_change,
            },
            "policy": {
                "file": "config/safety_policy.json",
                "description": "Immutable safety rules for agentic tasks - limits what AI can do. AI can READ this module but CANNOT modify it (read-only for safety).",
                "sensitive_keys": [],
                "ai_writable": False,
                "on_change": None,
            },
            "scheduler": {
                "file": "config/scheduler_config.json",
                "description": "Default recurring scheduler tasks — add/remove/disable background tasks without code changes.",
                "sensitive_keys": [],
                "on_change": self._on_scheduler_config_change,
            },
            "notifications": {
                "file": "config/notifications_config.json",
                "description": "Push notification adapters — each adapter (ntfy, FCM, etc.) is an independent channel. Enable/disable or configure per adapter without affecting others.",
                "sensitive_keys": [],
                "on_change": self._on_notifications_config_change,
            },
        }

        # Initialize Role Manager
        from app.roles.role_manager import RoleManager
        self._role_manager = RoleManager()

        self.tools = self._define_tools()
        # Re-enable the working placeholder tools
        self.placeholder_tools = {
            "get_current_time",            # Absorbed into get_context
            "get_current_day",             # Absorbed into get_context
            "get_memory_context",          # Replaced by get_context + search_memory
            "get_memory_stats",            # Now under memory(action='stats')
            "get_recent_events",           # Now get_context(type='events')
            "get_attention_summary",       # Now get_context(type='attention')
            "web_search",                  # Retired — use browser/playwright-backed search flows instead
            "scheduler_resume_task",       # Retired — use reply_to_task
            # Memory management → memory hub
            "end_conversation",
            "toggle_multi_model",
            "list_recent_conversations",
            "remove_conversation_message",
            "remove_recent_conversations",
            "add_documents",
            "list_recent_documents",
            "remove_document",
            # Knowledge → knowledge hub
            "knowledge_add_repo",
            "knowledge_get_file",
            "knowledge_list_repos",
            # Agent → agent hub
            "agent_list_types",
            "agent_start",
            "agent_stop",
            "agent_status",
            "agent_list",
            "agent_restart",
            "agent_destroy",
            "agent_action",
            # Scheduler → scheduler hub
            "scheduler_add_task",
            "scheduler_list_tasks",
            "scheduler_get_status",
            "scheduler_get_task",
            "scheduler_remove_task",
            "scheduler_purge_tasks",
            "scheduler_start_daemon",
            "scheduler_stop_daemon",
            "scheduler_restart_daemon",
            "scheduler_daemon_status",
            "scheduler_list_assistant_tools",
            # Dream → dream hub
            "dreaming_process",
            "dreaming_list_archives",
            "dreaming_get_archive",
            "dreaming_upgrade_quality",
            # Config hub expansion
            "config_doctor",
            "llm_list_available_models",
            "resource_pool_status",
            "resource_pool_approve",
            "resource_pool_revoke",
            "resource_pool_smoke_test",
            "audit_get",
            # External agent → external_agent hub
            "google_service",
            # Browser → agent tool only (never expose to user via MCP)
            "browser",
            # Dialog → belongs in web dashboard UI, not MCP
            "dialog",
        }

        # Standardized user prompt templates for LLM usability
        self.user_prompt_templates = {
            "get_context": {
                "template": "Get current context and orientation",
                "examples": [
                    "Get current context",
                    "Orient me for this conversation",
                ],
                "usage_tip": "Call at conversation start. Returns timestamp, recent memory, and any urgent attention items.",
            },
            "search_memory": {
                "template": "Search my memory for: {query}",
                "examples": [
                    "Search my memory for information about Python programming",
                    "Find information about our previous discussion about machine learning",
                    "Search conversations and documents about climate change",
                ],
                "usage_tip": "Use after get_context when you need to find specific information. Specify types for targeted search.",
            },
            "add_documents": {
                "template": "Add these documents to my knowledge base: {content}",
                "examples": [
                    "Add this document to my knowledge base: Python best practices for web development",
                    "Store this reference material: Machine learning algorithms explained",
                    "Save this information: Climate change impacts and solutions",
                ],
                "usage_tip": "Use this tool to permanently store reference material, documentation, or any information that should be available for future conversations.",
            },
            "add_conversation": {
                "template": "Remember this conversation: User asked '{user_message}' and I responded '{assistant_message}'",
                "examples": [
                    "Remember this conversation: User asked 'What is Python?' and I responded 'Python is a high-level programming language...'",
                    "Store this exchange: User asked 'How do I install packages?' and I responded 'You can use pip to install Python packages...'",
                ],
                "usage_tip": "Call this tool IMMEDIATELY after every user question and your response to maintain conversation context.",
            },
            "end_conversation": {
                "template": "Archive our current conversation topic",
                "examples": [
                    "Archive our current conversation topic",
                    "End this discussion and save it to memory",
                ],
                "usage_tip": "Use when switching to a completely different topic or when the current discussion is complete.",
            },
            "toggle_multi_model": {
                "template": "Toggle multi-model embeddings: {enabled}",
                "examples": [
                    "Enable multi-model embeddings for better search accuracy",
                    "Disable multi-model embeddings to save resources",
                ],
                "usage_tip": "Enable when you need better search accuracy across diverse content types, disable to reduce resource usage.",
            },
            "list_recent_conversations": {
                "template": "Show me my recent conversation history",
                "examples": [
                    "Show me my recent conversation history",
                    "List my last 5 conversations",
                    "What have we discussed recently?",
                ],
                "usage_tip": "Use this to review conversation history or identify conversations that need cleanup.",
            },
            "remove_conversation_message": {
                "template": "Remove conversation message with ID: {message_id}",
                "examples": [
                    "Remove conversation message with ID: conv_12345",
                    "Delete this bad conversation: conv_67890",
                ],
                "usage_tip": "Use to remove specific problematic conversation messages that are cluttering memory.",
            },
            "remove_recent_conversations": {
                "template": "Remove my last {count} conversations",
                "examples": [
                    "Remove my last 3 conversations",
                    "Clean up the last 10 conversations",
                ],
                "usage_tip": "Use for bulk cleanup of multiple recent problematic conversations.",
            },
            "list_recent_documents": {
                "template": "Show me my recent documents in the knowledge base",
                "examples": [
                    "Show me my recent documents in the knowledge base",
                    "List my last 5 added documents",
                    "What reference materials do I have?",
                ],
                "usage_tip": "Use this to review what documents are stored in the knowledge base.",
            },
            "remove_document": {
                "template": "Remove document with ID: {document_id}",
                "examples": [
                    "Remove document with ID: doc_12345",
                    "Delete this outdated document: doc_67890",
                ],
                "usage_tip": "Use to remove specific documents that are outdated, incorrect, or no longer relevant.",
            },
            "web_search": {
                "template": "Search the web for: {query}",
                "examples": [
                    "Search the web for latest AI news",
                    "Find information about quantum computing advancements",
                    "Look up current weather in Tokyo",
                ],
                "usage_tip": "Use when you need up-to-date information, news, or data not available in local memory.",
            },
            "agent_list_types": {
                "template": "List available coding agent types",
                "examples": [
                    "What coding agent types are available?",
                    "List coding assistant agents",
                ],
                "usage_tip": "Use to discover available coding assistant types (opencode, claude_code) and their supported actions.",
            },
        }

    # ========================================================================
    # Scheduler Daemon Lifecycle Management
    # ========================================================================

    def _start_scheduler_daemon(self):
        """
        Start scheduler in background thread with its own event loop

        Similar to how OpenCodeManager starts processes, but the scheduler
        needs to run continuously in the background.
        """
        # Check if scheduler is actually running (not just thread alive)
        if (
            self.scheduler_thread
            and self.scheduler_thread.is_alive()
            and self.scheduler.running
        ):
            self._log("Scheduler daemon already running")
            return True

        # If old thread exists but scheduler stopped, wait for it to finish
        if self.scheduler_thread and self.scheduler_thread.is_alive():
            self._log("Waiting for old thread to finish...")
            self.scheduler_thread.join(timeout=3)
            if self.scheduler_thread.is_alive():
                self._log("Old thread still alive, may cause issues", "warning")

        def run_scheduler():
            """Run scheduler in dedicated thread with event loop"""
            # Create new event loop for this thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            try:
                if self.logger:
                    self.logger.info("[ToolRegistry] Scheduler daemon thread started")

                # Start scheduler (blocks until stopped)
                loop.run_until_complete(self.scheduler.start())

                if self.logger:
                    self.logger.info(
                        "[ToolRegistry] Scheduler daemon thread exiting normally"
                    )
            except Exception as e:
                if self.logger:
                    self.logger.error(f"[ToolRegistry] Scheduler daemon error: {e}")
                    import traceback

                    self.logger.error(traceback.format_exc())
                else:
                    import traceback

                    print(f"[ToolRegistry] Scheduler daemon error: {e}")
                    traceback.print_exc()
            finally:
                loop.close()

        # Start scheduler thread
        self.scheduler_thread = threading.Thread(
            target=run_scheduler,
            name="SchedulerDaemon",
            daemon=True,  # Dies when main thread exits
        )
        self.scheduler_thread.start()

        if self.logger:
            self.logger.info("[ToolRegistry] Scheduler daemon started in background")

        # Give thread a moment to actually start and set running flag
        import time

        time.sleep(1.0)

        return True

    def _stop_scheduler_daemon(self):
        """Stop scheduler gracefully"""
        # Check if scheduler is marked as running (even if thread has already died)
        was_running = self.scheduler.running or (
            self.scheduler_thread and self.scheduler_thread.is_alive()
        )

        if not was_running:
            self._log("Scheduler daemon not running")
            return False

        # Signal scheduler to stop
        self.scheduler.stop()

        # Wait for thread to finish (with timeout) if it exists and is alive
        if self.scheduler_thread and self.scheduler_thread.is_alive():
            self.scheduler_thread.join(timeout=5)

            if self.scheduler_thread.is_alive():
                self._log("Scheduler thread did not stop gracefully", "warning")
                return False

        self._log("Scheduler daemon stopped")
        self.scheduler_thread = None
        return True

    def _reload_core_modules(self) -> Dict[str, Any]:
        """
        Reload scheduler and config modules so that edits to .py files take
        effect without restarting the entire MoJo server process.

        Safe to reload (no persisted enum/dataclass identity issues):
          - app.scheduler.agentic_executor
          - app.scheduler.benchmark_store
          - app.config.doctor

        Reloaded last (depends on above, creates new Scheduler class):
          - app.scheduler.core

        NOT reloaded (define TaskStatus/Task/etc. used in live task objects):
          - app.scheduler.models
          - app.scheduler.queue
          - app.scheduler.triggers

        After reloading core, a new Scheduler instance is created and assigned
        to self.scheduler so the new code is active on the next start().
        """
        import importlib
        import sys

        # Order matters: reload dependencies before the modules that use them.
        candidates = [
            "app.scheduler.benchmark_store",
            "app.roles.owner_context",
            "app.scheduler.agentic_executor",
            "app.config.doctor",
            "app.scheduler.quality_monitor",  # reload before core — core depends on it
            "app.scheduler.core",          # must be last — depends on above
        ]

        reloaded, errors = [], []
        for mod_name in candidates:
            if mod_name not in sys.modules:
                continue
            try:
                importlib.reload(sys.modules[mod_name])
                reloaded.append(mod_name.split(".")[-1])
            except Exception as e:
                errors.append(f"{mod_name.split('.')[-1]}: {e}")
                self._log(f"Module reload failed for {mod_name}: {e}", "warning")

        if reloaded:
            self._log(f"Reloaded modules: {', '.join(reloaded)}")
        if errors:
            self._log(f"Reload errors (non-fatal): {errors}", "warning")

        # Swap in a new Scheduler instance built from the freshly reloaded class.
        # The TaskQueue reads state from disk on init so task history is preserved.
        if "app.scheduler.core" in sys.modules:
            try:
                core_mod = sys.modules["app.scheduler.core"]
                self.scheduler = core_mod.Scheduler(
                    logger=self.logger,
                    memory_service=self.memory_service,
                    sse_notifier=self._sse_notifier,
                    mcp_client_manager=self._mcp_client_manager,
                    push_manager=self._push_manager,
                    event_log=self._event_log,
                )
                self._log("New Scheduler instance created from reloaded core module")
            except Exception as e:
                self._log(f"Failed to create new Scheduler instance: {e}", "error")
                errors.append(f"scheduler_init: {e}")

        return {"reloaded": reloaded, "errors": errors}

    def _restart_scheduler_daemon(self, reload_modules: bool = True):
        """
        Restart scheduler daemon.

        With reload_modules=True (default): reloads core .py files first so
        any code changes take effect immediately — no full process restart needed.
        Pass reload_modules=False to do a fast restart without reloading code.
        """
        self._stop_scheduler_daemon()
        reload_result = self._reload_core_modules() if reload_modules else {"reloaded": [], "errors": []}
        success = self._start_scheduler_daemon()
        return success, reload_result

    def _log(self, message: str, level: str = "info"):
        """Log message if logger available"""
        if self.logger:
            getattr(self.logger, level)(f"[ToolRegistry] {message}")

    # ========================================================================
    # Tool Definitions
    # ========================================================================

    def _define_tools(self) -> List[Dict[str, Any]]:
        """
        Active MCP tools — what Claude Code sees in the tool list.

        Design rule: ONLY user-facing tools live here.
        Agent-layer tools (browser_navigate, bash_exec, memory_search, etc.)
        belong in agentic_executor.py BUILTIN_TOOLS or the CapabilityRegistry.
        Retired individual tools are in placeholder_tools (handled in execute()).
        """
        return [
            {
                "name": "get_context",
                "description": (
                    "Unified context read tool. Call with no args at conversation start for orientation.\n\n"
                    "type='orientation' (default): timestamp + date + recent memory + attention wake-up.\n"
                    "type='attention':    grouped inbox — blocking/alerts/digest/cursor. "
                    "                     params: since (ISO cursor), min_level (default 1).\n"
                    "type='events':       raw event log. "
                    "                     params: since, event_types (list), limit (default 50), include_data.\n"
                    "type='task_session': full output of a specific task. "
                    "                     params: task_id (required).\n\n"
                    "Discover task_ids from the task_sessions directory in the orientation response."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["orientation", "attention", "events", "task_session"],
                            "description": "What to read. Omit for orientation (default).",
                        },
                        "since": {
                            "type": "string",
                            "description": "ISO-8601 cursor (attention + events types).",
                        },
                        "min_level": {
                            "type": "integer",
                            "description": "Minimum hitl_level to include (attention type, default 1).",
                            "default": 1,
                        },
                        "event_types": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Filter by event_type list (events type).",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Max events to return (events type, default 50).",
                            "default": 50,
                        },
                        "include_data": {
                            "type": "boolean",
                            "description": "Include full event data payload (events type, default false).",
                            "default": False,
                        },
                        "task_id": {
                            "type": "string",
                            "description": "Task to read output from (task_session type).",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "search_memory",
                "description": (
                    "Semantic search across memory tiers. Use after get_context() when you need to "
                    "find specific information.\n\n"
                    "Types:\n"
                    "  conversations — working, active, and archival conversation history\n"
                    "  documents     — knowledge base (documents added via add_documents)\n"
                    "Omit types to search all. limit_per_type controls how many results come "
                    "from each tier — use higher values (10+) for broad research, lower (3) for "
                    "a quick check.\n\n"
                    "Results are truncated to max_content_chars (default 500) to keep responses "
                    "concise. If a result has content_truncated=true and you need the full text, "
                    "call again with max_content_chars=0."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query (English or Chinese)",
                            "minLength": 1,
                        },
                        "types": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": ["conversations", "documents"],
                            },
                            "description": "Memory types to search. Omit for all types.",
                        },
                        "limit_per_type": {
                            "type": "integer",
                            "description": "Max results per memory type (default: 5, max: 20).",
                            "default": 5,
                            "minimum": 1,
                            "maximum": 20,
                        },
                        "max_content_chars": {
                            "type": "integer",
                            "description": "Truncate each result's content to this many characters (default: 500). Pass 0 for full text.",
                            "default": 500,
                        },
                        "role_id": {
                            "type": "string",
                            "description": "Search this role's private memory in addition to shared memory (e.g. 'analyst', 'researcher').",
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "add_conversation",
                "description": (
                    "Save a dialog exchange or key finding to the knowledge store.\n\n"
                    "scope='role' (default) — written to your own private store. Only you can retrieve it via memory search.\n"
                    "scope='framework' — written to the shared framework store. Every agent sees it at task start.\n\n"
                    "Use scope='framework' ONLY for tool bugs, workflow failures, executor quirks, or patterns "
                    "that every agent should know about (e.g. 'Qwen outputs XML tool calls as plain text in FINAL_ANSWER'). "
                    "Use scope='role' for personal task context, decisions, and domain-specific findings."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "user_message": {
                            "type": "string",
                            "description": "The user-side content of the exchange or the context/question",
                            "minLength": 1,
                        },
                        "assistant_message": {
                            "type": "string",
                            "description": "The assistant-side content — findings, decisions, or response worth preserving",
                            "minLength": 1,
                        },
                        "scope": {
                            "type": "string",
                            "enum": ["role", "framework"],
                            "default": "role",
                            "description": "'role' (default) saves to your private store. 'framework' saves to the shared store all agents read.",
                        },
                    },
                    "required": ["user_message", "assistant_message"],
                },
            },
            # External Agent Manager Tools — manages external agent processes (opencode, claude_code,
            # or any external agent). NOTE: These are NOT MoJo's internal agentic assistants.
            # To run a MoJo role task (e.g. Analyst), use scheduler with
            # type="internal_assignment" and a role_id.
            # Scheduler Tools
            # Scheduler Daemon Control Tools
            # Dreaming Tools
            # Generic Configuration Tool
            {
                "name": "config",
                "description": (
                    "Config management hub. Call with no action for help menu.\n\n"
                    "action='modules'                                    → list all config modules\n"
                    "action='get',    module, path?                      → read config\n"
                    "action='set',    module, path, value                → write config\n"
                    "action='list',   module                             → list config file structure\n"
                    "action='delete', module, path                       → remove a config key\n"
                    "action='validate', module                           → validate config\n"
                    "action='sync_local_models', resource_id             → sync models from local server\n\n"
                    "# Resource pool (runtime LLM state)\n"
                    "action='resource_status'                            → list ALL LLM resource-pool entries (model/provider/tier/context limits) + approval state.\n"
                    "                                                      This is the local pool the scheduler routes with. If the ai-credential-manager is configured,\n"
                    "                                                      the reply also carries resource_manager{...}: that service holds the authoritative live catalog\n"
                    "                                                      (list_resources MCP / GET /api/v1/resources) — see docs/guides/RESOURCE_MANAGER_AND_POOL.md\n"
                    "action='resource_add',       resource_id, type, provider, base_url, model, tier,\n"
                    "                             context_limit, output_limit, input_limit?, ...  → add resource\n"
                    "action='resource_edit',      resource_id + fields to update               → edit resource\n"
                    "action='resource_approve',   resource_id            → approve a resource for use\n"
                    "action='resource_revoke',    resource_id            → revoke a resource\n"
                    "action='resource_smoke_test',resource_id            → test connectivity\n"
                    "action='resource_chat',      message, provider?, models?, resource_ids?, max_data_scope? → ask pool model(s) one question, keys never leave MoJo\n"
                    "action='llm_models',         resource_id            → list live models from server\n"
                    "action='registry_refresh'                           → refresh public model registry (LiteLLM + OpenRouter)\n\n"
                    "# Custom assistant capabilities (user-defined tools; NOT LLM resources)\n"
                    "action='capability_list'                                  → list all tool capabilities (system + user). Use this for tool inventory, not resource-pool inventory.\n"
                    "action='capability_get',   tool_name                      → get capability definition\n"
                    "action='capability_add',   tool_name, description, parameters?, executor?, danger_level?, category? → register custom capability\n"
                    "action='capability_remove',tool_name                      → remove a user-created capability\n\n"
                    "# Validation & health improvement\n"
                    "action='doctor'                                     → full config pre-flight report\n"
                    "action='doctor_improve'                             → suggest config improvements from runtime data (benchmark history, failure patterns)\n"
                    "action='doctor_apply', auto_only?                   → apply auto-safe improvements (auto_only=false applies all suggestions)"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "description": "Operation to perform. Omit for help menu.",
                        },
                        "module": {
                            "type": "string",
                            "description": "Config module name (e.g. 'llm', 'embedding'). Required for get/set.",
                        },
                        "path": {
                            "type": "string",
                            "description": "Dot-notation path into config (e.g. 'api_models.lmstudio.model'). Optional for get, required for set.",
                        },
                        "value": {
                            "description": "Value to set at the given path. Required for action=set. Can be any JSON type.",
                        },
                        "validate": {
                            "type": "boolean",
                            "description": "For LLM model changes: validate the model is loaded in the server before applying (default: true)",
                        },
                        "resource_id": {"type": "string", "description": "Resource ID to operate on (resource_* and llm_models actions)."},
                        "model": {"type": "string", "description": "Model identifier string (e.g. 'gemini-2.5-pro', 'qwen3.5-35b-a3b')."},
                        "type": {"type": "string", "enum": ["local", "api"], "description": "Resource type: 'local' = LMStudio/local server, 'api' = external API."},
                        "provider": {"type": "string", "description": "Provider name (e.g. 'google', 'openai', 'anthropic')."},
                        "base_url": {"type": "string", "description": "API base URL (e.g. 'https://generativelanguage.googleapis.com/v1beta/openai')."},
                        "api_key": {"type": "string", "description": "Inline API key value. Stored in personal config (~/.memory). Use instead of api_key_env when you have the key directly."},
                        "api_key_env": {"type": "string", "description": "Env var name holding the API key (alternative to api_key). Key resolved at runtime from environment."},
                        "auto_only": {"type": "boolean", "description": "doctor_apply: apply only auto-safe suggestions (default true). Pass false to apply all suggestions including manual-review ones."},
                        "tier": {"type": "string", "enum": ["free", "free_api", "paid"]},
                        "priority": {"type": "integer", "description": "Lower = higher priority."},
                        "enabled": {"type": "boolean"},
                        "context_limit": {"type": "integer", "description": "Total context window (tokens)."},
                        "output_limit": {"type": "integer", "description": "Max output tokens."},
                        "input_limit": {"type": "integer", "description": "Per-request input cap (null = context_limit - output_limit)."},
                        "description": {"type": "string"},
                        "account_group": {"type": "string"},
                        "agentic_capable": {"type": "boolean"},
                        "message_format": {"type": "string", "enum": ["openai", "anthropic"], "description": "Wire format for the chat completion request/response. Default 'openai'."},
                        "completions_path": {"type": "string", "description": "Override the default completions URL suffix for providers with a non-standard endpoint (e.g. MiniMax: 'chatcompletion_v2' instead of the usual 'chat/completions'). Request/response body must still be OpenAI/Anthropic-shape compatible."},
                        "timeout": {"type": "integer", "description": "Per-call read timeout in seconds. 0 = no timeout (long-running thinking models)."},
                        # custom tool management params
                        "tool_name": {"type": "string"},
                        "parameters": {"type": "object"},
                        "executor": {"type": "object"},
                        "danger_level": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                        "category": {"type": "string"},
                    },
                    "required": [],
                },
            },
            # Memory Hub
            {
                "name": "memory",
                "description": (
                    "Memory management hub. Call with no action for help menu.\n\n"
                    "action='end_conversation'                   — archive current conversation topic\n"
                    "action='list_conversations', limit?         — recent conversation history\n"
                    "action='remove_conversation', id            — delete a specific conversation message\n"
                    "action='remove_conversations', count        — bulk delete recent conversations\n"
                    "action='add_documents', documents           — add reference material to knowledge base\n"
                    "action='list_documents', limit?             — recent knowledge base documents\n"
                    "action='remove_document', id                — delete a document\n"
                    "action='stats'                              — memory tier statistics\n"
                    "action='toggle_multi_model', enabled        — switch embedding mode"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["end_conversation", "list_conversations", "remove_conversation", "remove_conversations", "add_documents", "list_documents", "remove_document", "stats", "toggle_multi_model"],
                            "description": "Operation to perform. Omit for help menu.",
                        },
                        "limit": {"type": "integer", "description": "Max results to return (list_conversations, list_documents)."},
                        "id": {"type": "string", "description": "Message or document ID (remove_conversation, remove_document)."},
                        "count": {"type": "integer", "description": "Number of recent conversations to remove (remove_conversations)."},
                        "documents": {
                            "type": "array",
                            "description": "Documents to add (add_documents action).",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "content": {"type": "string"},
                                    "metadata": {"type": "object", "additionalProperties": True},
                                },
                                "required": ["content"],
                            },
                        },
                        "enabled": {"type": "boolean", "description": "Embedding mode (toggle_multi_model)."},
                    },
                    "required": [],
                },
            },
            # Knowledge Hub
            {
                "name": "knowledge",
                "description": (
                    "Git repository knowledge base. Call with no action for help menu.\n\n"
                    "action='list_repos'                                       — list registered repos\n"
                    "action='add_repo', name, url, ssh_key_path, branch?      — register a repo\n"
                    "action='get_file', repo, path, git_hash?                 — read file from repo"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operation. Omit for help menu."},
                        "name": {"type": "string", "description": "Repository name."},
                        "url": {"type": "string", "description": "Git SSH URL."},
                        "ssh_key_path": {"type": "string", "description": "Path to passwordless SSH private key."},
                        "branch": {"type": "string", "description": "Branch to track (default: main)."},
                        "repo": {"type": "string", "description": "Registered repo name (get_file)."},
                        "path": {"type": "string", "description": "File path within repo (get_file)."},
                        "git_hash": {"type": "string", "description": "Commit hash (get_file, optional)."},
                    },
                    "required": [],
                },
            },
            # Project Hub — ongoing, multi-feature work tracked outside the
            # single-Task shape (see app/scheduler/project_tracker.py). Exposed
            # here (not just via CapabilityRegistry) so any MCP client on this
            # server's HTTP endpoint — including an opencode/herdr agent
            # session on another tailnet node — can read or update a
            # project's status without being a role dispatched inside this
            # scheduler's own loop.
            {
                "name": "project",
                "description": (
                    "Track ongoing, multi-feature work (a Project) that isn't closed by one "
                    "Done-when clause. Call with no action for help menu.\n\n"
                    "action='list'                                             — list every project\n"
                    "action='get', project_id                                  — full detail for one project\n"
                    "action='create', project_id, name, goal, owner_role_id?   — create a project\n"
                    "action='add_item', project_id, item_id, kind, title, status?, notes?        — add a checklist item\n"
                    "action='update_item_status', project_id, item_id, status, notes?, task_id?   — update a checklist item\n"
                    "action='set_current_state', project_id, current_state    — set the short 'as of now' status summary\n"
                    "action='set_category', project_id, category              — set portfolio classification\n"
                    "action='set_workspace', project_id, git_url, project_label — link a coding-agent workspace\n"
                    "action='archive', project_id, reason?                    — mark a project archived"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["list", "get", "create", "add_item", "update_item_status", "set_current_state", "set_category", "set_workspace", "archive"],
                            "description": "Operation to perform. Omit for help menu.",
                        },
                        "project_id": {"type": "string", "description": "Unique, stable snake_case id."},
                        "name": {"type": "string", "description": "Human-readable project name (create)."},
                        "goal": {"type": "string", "description": "What 'done' looks like for the project as a whole (create)."},
                        "owner_role_id": {"type": "string", "description": "Role accountable for gaps found on this project (create)."},
                        "item_id": {"type": "string", "description": "Unique, stable snake_case id within the project (add_item, update_item_status)."},
                        "kind": {"type": "string", "enum": ["feature", "bug", "update"], "description": "add_item."},
                        "title": {"type": "string", "description": "add_item."},
                        "status": {"type": "string", "enum": ["todo", "in_progress", "done", "blocked"], "description": "add_item (default 'todo'), update_item_status."},
                        "notes": {"type": "string", "description": "add_item, update_item_status — replaces existing notes if provided."},
                        "task_id": {"type": "string", "description": "update_item_status — scheduler Task id to append to this item's linked task_ids."},
                        "current_state": {"type": "string", "description": "set_current_state — short prose summary of where this project actually stands right now."},
                        "category": {"type": "string", "description": "set_category — e.g. 'private', 'public', 'business', 'goodwill', 'optional'."},
                        "git_url": {"type": "string", "description": "set_workspace."},
                        "project_label": {"type": "string", "description": "set_workspace, e.g. 'opencode+MoJoAssistant'."},
                        "reason": {"type": "string", "description": "archive — appended to the project's goal."},
                    },
                    "required": [],
                },
            },
            # Scheduler Hub
            {
                "name": "scheduler",
                "description": (
                    "Schedule and manage tasks.\n\n"
                    "── DISPATCHING A ROLE TASK ──\n"
                    "Use type='internal_assignment' to assign work to a named role. The role's capabilities are\n"
                    "resolved automatically — you do NOT need to pass available_tools unless you want\n"
                    "to override or extend the role's defaults for this specific run.\n\n"
                    "Minimal dispatch (role handles the rest):\n"
                    "  scheduler(action='add', type='internal_assignment', role_id='researcher', goal='Summarise the latest Redis release notes')\n\n"
                    "Override tools for a single run (optional):\n"
                    "  scheduler(action='add', type='internal_assignment', role_id='network_admin', goal='Scan home network',\n"
                    "            available_tools=['+terminal', '+exec'], max_iterations=15)\n"
                    "  available_tools modifiers: '+category' adds, '-category' removes, plain list replaces role caps.\n\n"
                    "Result artifacts written to:\n"
                    "  ~/.memory/task_sessions/<task_id>.json  — full iteration log\n"
                    "  ~/.memory/task_reports/<task_id>.json   — normalised completion record\n\n"
                    "── TASK TYPES ──\n"
                    "  type='internal_assignment' — role-based LLM think-act loop (most common)\n"
                    "  type='custom'              — single shell command, no LLM\n"
                    "  type='dreaming'            — memory consolidation pipeline\n"
                    "  type='external_agent'      — 3rd-party agent subprocess (opencode, claude_code)\n\n"
                    "── ACTIONS ──\n"
                    "action='add',     type, goal, role_id?, available_tools?, max_iterations?, priority? — schedule\n"
                    "action='list',    status?, priority?, limit?   — compact task summary\n"
                    "action='get',     task_id                      — full detail (config, result, metrics)\n"
                    "action='remove',  task_id                      — delete a task\n"
                    "action='cleanup', zombie_minutes?, failed_days?, dry_run? — kill stuck tasks, remove stale failures\n"
                    "action='purge',   before_date?                 — bulk remove old completed/failed tasks\n"
                    "action='status'                                — daemon + queue stats\n"
                    "action='daemon_start/stop/restart'             — daemon lifecycle\n"
                    "action='list_tools'                            — inspect tools available to agents"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operation. Omit for help menu."},
                        "task_id": {"type": "string"},
                        "type": {
                            "type": "string",
                            "enum": ["internal_assignment", "custom", "external_agent", "dreaming", "scheduled"],
                            "description": (
                                "Task type. 'internal_assignment' = role-based LLM task for a MoJo role (most common). "
                                "'custom' = shell command. 'dreaming' = memory pipeline. "
                                "'external_agent' = 3rd-party agent subprocess (opencode, claude_code)."
                            ),
                        },
                        "goal": {"type": "string", "description": "What the agent should accomplish (add action)."},
                        "cron": {"type": "string", "description": "Cron expression for recurring tasks (add action)."},
                        "priority": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
                        "role_id": {
                            "type": "string",
                            "description": (
                                "Role to assign this task to (add action, type='internal_assignment'). "
                                "The role's saved capabilities are used automatically — available_tools is optional."
                            ),
                        },
                        "available_tools": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "OPTIONAL runtime capability override (add action, type='internal_assignment'). "
                                "If omitted, the role's saved capabilities are used — no need to list tools manually. "
                                "Use modifiers to adjust: '+terminal' adds terminal tools, '-web' removes web tools. "
                                "Plain entries without +/- replace the role's capability layer entirely. "
                                "Entries can be category names ('memory', 'file', 'terminal') or exact tool names. "
                                "Call action='list_tools' to see all available tool names."
                            ),
                        },
                        "max_iterations": {
                            "type": "integer",
                            "description": "Max think-act iterations (add action, default 10).",
                        },
                        "deadline_review": {
                            "type": "boolean",
                            "description": (
                                "add action. At the time budget, review the run (evidence + a model judgment) and extend "
                                "or stop instead of killing at a fixed limit. max_duration_seconds is then the starting "
                                "budget; extensions are capped (3 x 300s, never past the scheduler's 1800s cap)."
                            ),
                        },
                        "max_duration_seconds": {
                            "type": "integer",
                            "description": (
                                "Wall-clock time budget in seconds (add action, default 600). "
                                "Raise this for coding_agent-executor roles doing real work "
                                "(package installs, builds) — the default is often too short."
                            ),
                        },
                        "pinned_resource": {
                            "type": "string",
                            "description": "Pin to a specific LLM resource ID, bypassing tier selection (add action).",
                        },
                        "project_label": {
                            "type": "string",
                            "description": (
                                "Sandbox/coding-project targeting (add action). 'agent+stack+repo' or "
                                "'agent+repo' (e.g. 'opencode+python+mcp-buffer'). Resolves via the "
                                "project registry to a real git_url and auto-starts it — use this instead "
                                "of hardcoding server_id or relying on a role's default backend, which can "
                                "silently pin to a dead/incompatible server. Pass git_url too the first "
                                "time a new repo is referenced. Call sandbox_status to see registered labels."
                            ),
                        },
                        "git_url": {
                            "type": "string",
                            "description": "Git URL to register for project_label's repo the first time it's referenced, or to clone into a fresh sandbox (add action).",
                        },
                        "sandbox_name": {
                            "type": "string",
                            "description": "Reuse a named LLM-loop sandbox created via sandbox_request(kind='named_sandbox') (add action, non-coding_agent roles).",
                        },
                        "prepare_hook": {
                            "type": "string",
                            "description": (
                                "Which pluggable hook checks out git_url (add action, LLM-loop sandboxes "
                                "only — not coding_agent roles). Default 'git_clone_default' (bare git clone, "
                                "whatever host auth exists). Use 'git_clone_public_https' for a public repo "
                                "to avoid any credential dependency, or 'git_clone_ssh_existing_key' with "
                                "hook_params={'ssh_key_path': ...} for a private repo with an existing deploy "
                                "key. Register user-defined hooks in ~/.memory/config/sandbox_hooks.json."
                            ),
                        },
                        "hook_params": {
                            "type": "object",
                            "description": "Extra params passed to prepare_hook (add action), e.g. {'ssh_key_path': '...'} for git_clone_ssh_existing_key.",
                        },
                        "status": {"type": "string", "description": "Filter by status (list action)."},
                        "limit": {"type": "integer", "description": "Max results to return (list action)."},
                        "before_date": {"type": "string", "description": "ISO date cutoff (purge action)."},
                        "zombie_minutes": {
                            "type": "integer",
                            "description": "Tasks running longer than this (minutes) are considered zombies (cleanup action, default 120).",
                        },
                        "failed_days": {
                            "type": "integer",
                            "description": "Failed tasks older than this (days) are removed (cleanup action, default 7).",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "Report what cleanup would do without making changes (cleanup action, default false).",
                        },
                    },
                    "required": [],
                },
            },
            # Dream Hub
            {
                "name": "dream",
                "description": (
                    "Memory consolidation pipeline (dreaming). Distills raw conversation logs into structured knowledge units stored in long-term memory. Call with no action for help menu.\n\n"
                    "action='process',  conversation_id, quality?        — run full dreaming pipeline on a conversation\n"
                    "action='list'                                        — list all dreaming archives\n"
                    "action='get',      conversation_id, version?         — retrieve a specific archive\n"
                    "action='upgrade',  conversation_id, target_quality   — re-process at higher quality level\n\n"
                    "quality levels: 'fast' (quick summary), 'balanced' (default), 'deep' (full fact extraction)"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operation to perform. Omit for help menu."},
                        "conversation_id": {"type": "string", "description": "Conversation ID to process or retrieve."},
                        "quality": {"type": "string", "enum": ["fast", "balanced", "deep"], "description": "Processing quality level (process action, default: balanced)."},
                        "version": {"type": "string", "description": "Archive version to retrieve (get action, default: latest)."},
                        "target_quality": {"type": "string", "enum": ["fast", "balanced", "deep"], "description": "Quality level to upgrade to (upgrade action)."},
                    },
                    "required": [],
                },
            },
            # Agent Hub
            {
                "name": "agent",
                "description": (
                    "External agent lifecycle hub. Call with no action for help menu.\n"
                    "NOTE: These are external agent processes (opencode, claude_code). "
                    "For MoJo internal agentic tasks use scheduler(action='add', type='internal_assignment', role_id=...).\n\n"
                    "action='list_types'                          — available agent types\n"
                    "action='start',   agent_id, type, ...        — start an agent\n"
                    "action='stop',    agent_id                   — stop an agent\n"
                    "action='status',  agent_id                   — agent status\n"
                    "action='list'                                — all running agents\n"
                    "action='restart', agent_id                   — restart an agent\n"
                    "action='destroy', agent_id                   — destroy an agent\n"
                    "action='action',  agent_id, action, params   — send action to agent"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list_types", "start", "stop", "status", "list", "restart", "destroy", "action"], "description": "Operation to perform. Omit for help menu."},
                        "agent_id": {"type": "string", "description": "External agent instance ID (stop/status/restart/destroy/action)."},
                        "type": {"type": "string", "description": "Agent type to start, e.g. 'opencode', 'claude_code' (start action)."},
                        "params": {"type": "object", "description": "Parameters for sub-action (action operation)."},
                    },
                    "required": [],
                },
            },
            # External Agent Hub
            {
                "name": "external_agent",
                "description": (
                    "External services, 3rd-party integrations, and coding agent HITL bridge. "
                    "Call with no action for help menu.\n\n"
                    "── HITL bridge (for coding agents connected via MCP) ──\n"
                    "action='ask_user', task_id, question, options? — pause and inject question into HITL inbox\n"
                    "action='check_reply', task_id — poll for user reply; returns {status:'answered',reply:...} or {status:'pending'}\n"
                    "action='run_task', prompt, working_dir?, task_id?, model? — spawn headless Claude Code with MoJo as MCP server\n\n"
                    "── Google Workspace ──\n"
                    "action='google', service, resource, method, params?, json_body?, format?, ...\n\n"
                    "── Coding agent backends ──\n"
                    "action='backend_servers' — list all configured coding agent backends\n"
                    "action='backend_health', server_id? — check if a backend is reachable\n"
                    "action='backend_session_list', server_id? — list sessions on a backend\n"
                    "action='backend_session_create', server_id? — create a new session\n"
                    "action='backend_session_message', session_id, content, server_id? — send a message\n"
                    "action='backend_session_messages', session_id, server_id? — get message history\n"
                    "action='backend_session_delete', session_id, server_id? — delete a session\n"
                    "action='backend_session_run', prompt, backend_type?, server_id?, working_dir?, task_id?, session_id?, sandbox_id?, start_new?, opencode_url?, use_sandbox? — dispatch a long-running coding session task. start_new=True spawns a fresh per-task OpenCode in working_dir (port 4400-4499, own log at ~/.memory/task_logs/<task_id>/).\n\n"
                    "── Sandbox management ──\n"
                    "action='sandbox_create', repo_url, agent_type? ('opencode'|'claude_code'), sandbox_id?, existing_dir?, password? — provision a sandbox (password sets OPENCODE_SERVER_PASSWORD)\n"
                    "action='sandbox_start', sandbox_id — start the agent process\n"
                    "action='sandbox_stop', sandbox_id — stop the agent process\n"
                    "action='sandbox_status', sandbox_id — check live status\n"
                    "action='sandbox_list' — list all sandboxes\n"
                    "action='sandbox_destroy', sandbox_id — stop + delete sandbox\n\n"
                    "Future: action='github', action='slack', action='notion', ..."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "Operation to perform. Omit for help menu. Groups: HITL bridge (ask_user, check_reply, run_task), Google Workspace (google), coding backends (backend_*)."},
                        "task_id": {"type": "string", "description": "Task ID for HITL operations (ask_user, check_reply)."},
                        "question": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "prompt": {"type": "string"},
                        "working_dir": {"type": "string"},
                        "model": {"type": "string"},
                        "server_id": {"type": "string"},
                        "session_id": {"type": "string"},
                        "content": {"type": "string"},
                        "backend_type": {"type": "string", "description": "Backend for coding_session_run: 'opencode' or 'goose'"},
                        "sandbox_id": {"type": "string", "description": "Sandbox ID for backend_session_run and sandbox_* actions."},
                        "start_new": {"type": "boolean", "description": "For backend_session_run: spawn a fresh per-task OpenCode in working_dir (port 4400-4499). Each task gets its own CWD, port, and log file."},
                        "opencode_url": {"type": "string", "description": "For backend_session_run: explicit OpenCode server URL. Bypasses sandbox auto-discovery."},
                        "use_sandbox": {"type": "boolean", "description": "For backend_session_run: try CubeSandbox microVM if configured (default: true)."},
                        "service": {"type": "string", "enum": ["calendar", "drive", "sheets", "gmail", "docs", "people"]},
                        "resource": {"type": "string"},
                        "method": {"type": "string", "enum": ["list", "get", "create", "update", "delete"]},
                        "sub_resource": {"type": "string"},
                        "params": {"type": "object"},
                        "json_body": {"type": "object"},
                        "format": {"type": "string", "enum": ["json", "table", "yaml", "csv"]},
                        "api_version": {"type": "string"},
                        "page_all": {"type": "boolean"},
                        "page_limit": {"type": "integer"},
                        "page_delay": {"type": "integer"},
                        "upload_path": {"type": "string"},
                        "output_path": {"type": "string"},
                    },
                    "required": [],
                },
            },
            # Event Log polling (non-WebSocket clients)
            # Attention Layer — proactive situational awareness
            # Configuration Doctor
            # Agentic Assistant — Role Hub (Nine Chapter framework)
            {
                "name": "role",
                "description": (
                    "Role management hub. Call with no action for help menu.\n\n"
                    "action='list'                                    → list all saved roles\n"
                    "action='get',           role_id                  → full role spec + system prompt\n"
                    "action='create',        session_id? | role?      → save a finalised role to the library\n"
                    "action='edit',          role_id, capabilities_add?=[...], capabilities_remove?=[...], capabilities?=[...], model_preference?, description? → patch existing role\n"
                    "action='design_start',  description?             → begin Nine Chapter interview (returns Q1 + session_id)\n"
                    "action='design_start',  file_path=<path>         → import from agency-agents file, pre-fills wizard answers\n"
                    "action='design_answer', session_id, answer       → submit answer → next question or synthesis\n\n"
                    "CAPABILITIES — two-layer model:\n"
                    "  1. Role default (capabilities): categories or explicit tool names the role can use in any task.\n"
                    "     e.g. ['memory', 'file', 'exec', 'curl_request'] — set at role creation time.\n"
                    "     Valid categories: memory, file, exec, web, browser, terminal, orchestration\n"
                    "  2. Task runtime override (available_tools in scheduler): restricts or extends\n"
                    "     the role default for one specific task run.\n\n"
                    "Always set capabilities when creating a role — an empty list means the role can do nothing.\n\n"
                    "Design flow: design_start → design_answer × N → synthesis → user confirms → create"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "get", "create", "edit", "design_start", "design_answer"], "description": "Operation to perform. Omit for help menu."},
                        "role_id": {"type": "string", "description": "Role identifier (get, edit actions)."},
                        "session_id": {"type": "string", "description": "Design session ID (design_answer, create actions)."},
                        "answer": {"type": "string", "description": "Answer to current design question (design_answer action)."},
                        "description": {"type": "string", "description": "Natural language description of the role (design_start action)."},
                        "file_path": {"type": "string", "description": "Path to agency-agents file to import (design_start action)."},
                        "role": {"type": "object", "description": "Full role spec object (create action, alternative to session_id)."},
                        "capabilities": {"type": "array", "items": {"type": "string"}, "description": "Full replacement capability list (edit action). Use capabilities_add/remove for partial updates."},
                        "capabilities_add": {"type": "array", "items": {"type": "string"}, "description": "Capabilities to add to existing role defaults (edit action)."},
                        "capabilities_remove": {"type": "array", "items": {"type": "string"}, "description": "Capabilities to remove from existing role defaults (edit action)."},
                        "model_preference": {"type": "string", "description": "Preferred model resource ID for this role (edit action)."},
                        "notify_on_completion": {"type": "boolean", "description": "Send push notification when task completes (edit action)."},
                        "policy": {"type": "object", "description": "Safety policy overrides for this role (edit action)."},
                    },
                    "required": [],
                },
            },
            # Skill Blueprint Hub
            {
                "name": "skill",
                "description": (
                    "Skill blueprint hub. Manages parameterized tool templates and installs them into dynamic_tools.json.\n\n"
                    "action='catalog',           filter?                   → list available blueprints\n"
                    "action='get',               skill_id                  → full blueprint detail\n"
                    "action='search',            query                     → search by name/description/tag\n"
                    "action='install',           skill_id, env?            → render template + install\n"
                    "action='install_blueprint', blueprint, env?           → install from agent-provided dict\n"
                    "action='uninstall',         skill_id                  → remove from personal layer\n"
                    "action='test',              skill_id                  → run test_args and verify\n"
                    "action='list_installed'                                → list tools in dynamic_tools.json\n\n"
                    "External skill adoption: dispatch an agent with the skill installer prompt "
                    "(docs/skills/skill_installer_prompt.md) + the target URL/repo. "
                    "The agent generates a blueprint dict and calls action='install_blueprint'."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action":    {"type": "string", "description": "Operation to perform. Omit for help menu."},
                        "skill_id":  {"type": "string", "description": "Blueprint id (get, install, uninstall, test actions)."},
                        "filter":    {"type": "object", "description": "Filter dict for catalog: category?, tags?[], query?"},
                        "query":     {"type": "string", "description": "Search query (search action)."},
                        "env":       {"type": "object", "description": "Template variable values to substitute during install."},
                        "blueprint": {"type": "object", "description": "Blueprint dict for install_blueprint action."},
                    },
                    "required": [],
                },
            },
            # LLM Server Discovery (not a config operation — queries external service)
            # Task Session Tools
            {
                "name": "task_session_read",
                "description": (
                    "Read a scheduler task session by task_id -- prefer the returned "
                    "final_answer for the outcome; the message trail is for diagnosing "
                    "HOW it got there, not a substitute for final_answer. "
                    "Always returns only the most recent messages (last_n, capped at 30) "
                    "with each message's content capped at max_content_chars (capped at "
                    "2000) -- there is no 'read everything' option, by design: a prior "
                    "incident had one of these calls return 328KB and choke the caller's "
                    "own context, contributing to an unrelated task timing out."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task ID to read"},
                        "include_metadata": {
                            "type": "boolean",
                            "description": "Include per-message metadata when true",
                            "default": False,
                        },
                        "last_n": {
                            "type": "integer",
                            "description": "How many of the most recent messages to return. Hard-capped at 30 regardless of value.",
                            "default": 20,
                        },
                        "max_content_chars": {
                            "type": "integer",
                            "description": "Max characters per message's content before truncation. Hard-capped at 2000 regardless of value.",
                            "default": 1000,
                        },
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "sandbox_list_sessions",
                "description": (
                    "List live and paused sandbox sessions from the registry. "
                    "Sandboxes persist across handler restarts — when a coding task "
                    "ends, the OpenCode VM is paused (not killed) so you can re-attach "
                    "to inspect what the agent did or continue debugging. "
                    "Filter by backend ('cube' for KVM microVM, 'host' for host-process) "
                    "to narrow the list. Use sandbox_attach_session to resume a paused "
                    "session and sandbox_kill_session to remove it."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "backend": {
                            "type": "string",
                            "enum": ["cube", "host"],
                            "description": "Filter by backend. Omit to list all.",
                        },
                        "state": {
                            "type": "string",
                            "enum": ["running", "paused", "pending", "completed", "failed"],
                            "description": "Filter by handle state. Omit to list all.",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "sandbox_attach_session",
                "description": (
                    "Re-attach to a paused sandbox session. Resumes the underlying "
                    "OpenCode server (cube microVM or host process) and returns its "
                    "URL so you can talk to it directly. Use this to debug, inspect, "
                    "or continue a session that the agent left in a paused state. "
                    "Returns the URL plus the OpenCode /api/health probe result."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task ID to re-attach to"},
                        "log_tail_lines": {
                            "type": "integer",
                            "description": "Include last N lines of the session log (default 50)",
                            "default": 50,
                        },
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "sandbox_kill_session",
                "description": (
                    "Tear down a sandbox session by task_id. Kills the underlying "
                    "OpenCode server (cube microVM or host process) and removes "
                    "the handle from the registry. Cannot be undone — for debug, "
                    "prefer sandbox_attach_session which keeps state intact."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task ID to tear down"},
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "sandbox_find_by_id",
                "description": (
                    "Look up a persisted sandbox handle by its backend sandbox_id "
                    "(the hex UUID for cube microVMs, the PID-as-string for host "
                    "processes). Returns task_id, role_id, parent_task_id and "
                    "environment so you can identify the owner before issuing a "
                    "kill. Returns found=False for orphaned sandboxes that have "
                    "no persisted MoJo handle — use sandbox_purge_orphans or "
                    "sandbox_kill_by_id in that case."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sandbox_id": {
                            "type": "string",
                            "description": "Backend sandbox_id (hex UUID or PID-as-string)",
                        },
                    },
                    "required": ["sandbox_id"],
                },
            },
            {
                "name": "sandbox_kill_by_id",
                "description": (
                    "Tear down a sandbox by its backend sandbox_id, even when "
                    "the originating task_id has been forgotten. If the sandbox "
                    "is in the persisted registry this routes through the normal "
                    "backend.kill() — clean shutdown. If it is orphaned (no "
                    "MoJo handle, only CubeMaster knows it), this force-kills "
                    "the cube microVM via e2b SDK's Sandbox.connect(sandbox_id).kill(). "
                    "Use this to clean up the stranded-microVM class of bug."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "sandbox_id": {
                            "type": "string",
                            "description": "Backend sandbox_id to kill",
                        },
                    },
                    "required": ["sandbox_id"],
                },
            },
            {
                "name": "sandbox_create",
                "description": (
                    "Create a named, persistent sandbox that multiple tasks can reuse. "
                    "Named sandboxes survive task completion — they are long-lived "
                    "environments (like a warm dev container) that different tasks can "
                    "attach to and git-checkout different repos into, without reprovisioning. "
                    "Pass sandbox_name in a task's config to claim this sandbox instead of "
                    "spinning up a fresh one. If the named sandbox already exists and is "
                    "healthy, returns the existing handle. Use sandbox_list_sessions to see "
                    "all named sandboxes. Use sandbox_prune_stale to remove anonymous orphans."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Stable name for this sandbox (e.g. 'opencode-base', 'popo-build'). Must be unique.",
                        },
                        "backend": {
                            "type": "string",
                            "enum": ["host", "docker", "cube"],
                            "description": "Backend to use. Defaults to sandbox.json default_backend.",
                        },
                        "git_url": {
                            "type": "string",
                            "description": "Optional: clone this repo into /workspace/<name> on creation.",
                        },
                        "working_dir": {
                            "type": "string",
                            "description": "Optional: initial working directory inside the sandbox.",
                        },
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "sandbox_prune_stale",
                "description": (
                    "Remove stale anonymous sandbox handles from the session store. "
                    "Named sandboxes are never pruned. Anonymous handles in completed/"
                    "failed/killed state are always removed. Anonymous paused/pending "
                    "handles older than max_age_hours (default 48) are removed. "
                    "Run this to keep the sandbox store clean. Returns list of pruned task_ids."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "max_age_hours": {
                            "type": "number",
                            "default": 48,
                            "description": "Prune anonymous paused/pending handles older than this many hours (default 48)",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "sandbox_purge_orphans",
                "description": (
                    "Reconcile CubeMaster-resident microVMs against MoJo's "
                    "persisted sandbox store. Identifies orphaned microVMs "
                    "(sandbox_ids that exist on CubeMaster but have NO entry in "
                    "sandbox_sessions.json — the source of the 'stranded VM' "
                    "resource leak). Default is dry_run=True (lists orphans "
                    "without killing). Set auto_kill=True to actually force-kill "
                    "them. Run this daily to recover leaked resources."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "dry_run": {
                            "type": "boolean",
                            "default": True,
                            "description": "List orphans without killing (default true)",
                        },
                        "auto_kill": {
                            "type": "boolean",
                            "default": False,
                            "description": "Force-kill orphans after listing",
                        },
                        "only_cube": {
                            "type": "boolean",
                            "default": True,
                            "description": "Only check the cube backend (host is PID-based)",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "task_report_read",
                "description": (
                    "Read a normalized task completion record by task_id. "
                    "Contains: success flag, final_answer, token usage, iteration count, duration, and error_message if failed. "
                    "Lighter than task_session_read — use this for outcome checks; use task_session_read for full iteration trail. "
                    "Reads from ~/.memory/task_reports/<task_id>.json."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string", "description": "Task ID to read"},
                    },
                    "required": ["task_id"],
                },
            },
            {
                "name": "reply_to_task",
                "description": (
                    "Send a reply to an agentic task that is waiting for user input. "
                    "The task must be in 'waiting_for_input' status (check with scheduler_list_tasks). "
                    "The agent will resume from where it paused, using your reply as the answer."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {
                            "type": "string",
                            "description": "ID of the task in waiting_for_input status",
                            "minLength": 1,
                        },
                        "reply": {
                            "type": "string",
                            "description": "Your answer to the agent's question",
                            "minLength": 1,
                        },
                    },
                    "required": ["task_id", "reply"],
                },
            },
            # Resource Pool Tools
        ]

    def get_tools(self) -> List[Dict[str, Any]]:
        """Get list of available tools (excludes placeholders and disabled features)"""
        available_tools = [
            tool for tool in self.tools if tool["name"] not in self.placeholder_tools
        ]

        # Agent tools are always present — agent_type validation happens at execution time

        # NOTE: user custom tools (dynamic_tools.json) are NOT exposed here.
        # They are scheduler execution capabilities for autonomous agents — not MCP
        # management tools for the operator. Use config(action='capability_list') to
        # inspect them, and role.capabilities to grant them to an assistant.

        return available_tools

    def get_tools_lean(self) -> List[Dict[str, Any]]:
        """
        Lean version of get_tools(): same schema shape but all inputSchema property
        `description` fields stripped and tool descriptions truncated to first line.
        Reduces MCP payload size ~40-50% for clients that hit 413 limits.
        """
        import copy

        def _strip_schema(schema: dict) -> dict:
            s = copy.deepcopy(schema)
            for prop in s.get("properties", {}).values():
                prop.pop("description", None)
                prop.pop("default", None)
                # Recurse into array items
                if "items" in prop and isinstance(prop["items"], dict):
                    prop["items"].pop("description", None)
                # Recurse into object properties
                if "properties" in prop:
                    for sub in prop["properties"].values():
                        sub.pop("description", None)
            return s

        lean = []
        for tool in self.get_tools():
            t = {
                "name": tool["name"],
                "description": tool["description"].split("\n")[0],
                "inputSchema": _strip_schema(tool.get("inputSchema", {})),
            }
            lean.append(t)
        return lean

    def get_tools_lean_json_size(self) -> dict:
        """Compare full vs lean tool payload sizes. Useful for diagnosing 413 errors."""
        import json
        full = json.dumps(self.get_tools())
        lean = json.dumps(self.get_tools_lean())
        return {
            "full_bytes": len(full.encode()),
            "lean_bytes": len(lean.encode()),
            "reduction_pct": round(100 * (1 - len(lean) / len(full)), 1),
            "per_tool": {
                t["name"]: len(json.dumps(t).encode())
                for t in self.get_tools()
            },
            "per_tool_lean": {
                t["name"]: len(json.dumps(t).encode())
                for t in self.get_tools_lean()
            },
        }

    def get_user_prompt_template(self, tool_name: str) -> Dict[str, Any] | None:
        """Get user prompt template for a specific tool"""
        return self.user_prompt_templates.get(tool_name)

    def get_all_user_prompt_templates(self) -> Dict[str, Dict[str, Any]]:
        """Get all user prompt templates"""
        return self.user_prompt_templates

    def get_tools_with_templates(self) -> List[Dict[str, Any]]:
        """Get list of available tools with their user prompt templates"""
        tools = self.get_tools()
        result = []

        for tool in tools:
            tool_name = tool["name"]
            template = self.get_user_prompt_template(tool_name)

            if template:
                tool_with_template = tool.copy()
                tool_with_template["user_prompt_template"] = template
                result.append(tool_with_template)
            else:
                result.append(tool)

        return result

    def get_tools_by_category(self) -> Dict[str, List[Dict[str, Any]]]:
        """Get tools organized by category for better LLM usability"""
        categories = {
            "memory": [],
            "conversation": [],
            "knowledge": [],
            "git": [],
            "utilities": [],
            "opencode": [],
        }

        tools = self.get_tools()

        for tool in tools:
            tool_name = tool["name"]

            # Categorize tools
            if tool_name in ["get_context", "search_memory", "get_memory_stats"]:
                categories["memory"].append(tool)
            elif tool_name in [
                "add_conversation",
                "end_conversation",
                "list_recent_conversations",
                "remove_conversation_message",
                "remove_recent_conversations",
            ]:
                categories["conversation"].append(tool)
            elif tool_name in [
                "add_documents",
                "list_recent_documents",
                "remove_document",
            ]:
                categories["knowledge"].append(tool)
            elif tool_name in [
                "knowledge_add_repo",
                "knowledge_get_file",
                "knowledge_list_repos",
            ]:
                categories["knowledge"].append(tool)
            elif tool_name in [
                "toggle_multi_model",
                "web_search",
            ]:
                categories["utilities"].append(tool)
            elif tool_name.startswith("opencode_"):
                categories["opencode"].append(tool)

        return categories

    def get_tools_by_priority(self) -> Dict[str, List[Dict[str, Any]]]:
        """Get tools organized by priority level"""
        priority_levels = {"high": [], "medium": [], "low": []}

        tools = self.get_tools()

        # Define priority mapping
        priority_mapping = {
            "get_context": "high",
            "search_memory": "high",
            "add_conversation": "high",
            "add_documents": "high",
            "end_conversation": "medium",
            "toggle_multi_model": "medium",
            "list_recent_conversations": "medium",
            "web_search": "medium",
            "knowledge_add_repo": "medium",
            "knowledge_get_file": "medium",
            "knowledge_list_repos": "medium",
            "remove_conversation_message": "low",
            "remove_recent_conversations": "low",
            "list_recent_documents": "low",
            "remove_document": "low",
        }

        for tool in tools:
            tool_name = tool["name"]
            priority = priority_mapping.get(tool_name, "medium")
            priority_levels[priority].append(tool)

        return priority_levels

    def get_essential_tools(self) -> List[Dict[str, Any]]:
        """Get essential tools that should always be available to LLMs"""
        essential_tool_names = [
            "get_context",        # Orientation — timestamp + recent memory + attention
            "search_memory",      # Targeted memory search
            "add_conversation",   # Conversation context preservation
            "add_documents",      # Knowledge base management
            "end_conversation",   # Conversation management
            "web_search",         # Current information access
        ]

        tools = self.get_tools()
        return [tool for tool in tools if tool["name"] in essential_tool_names]

    def get_category_description(self, category: str) -> str:
        """Get description for a category"""
        descriptions = {
            "memory": "Memory and context retrieval tools for accessing user's stored information",
            "conversation": "Conversation management tools for preserving and organizing dialogue history",
            "knowledge": "Knowledge base tools for managing reference materials and documents",
            "utilities": "Utility tools for web search, time information, and system configuration",
            "agents": "Unified coding agent management tools for starting, stopping, and managing agent instances",
        }
        return descriptions.get(category, "General tools")

    def get_tools_usage_guide(self) -> str:
        """
        Return the recommended system prompt and usage guide for MCP clients.

        This is the authoritative guide — returned by the MCP server when
        a client asks how to use the tools. It reflects the 12-tool architecture.
        """
        return """\
## MoJoAssistant — MCP Usage Guide

### Every Conversation — Start Here

Call get_context() as your first action. Returns in one shot:
- Current date, day of week, and time
- Last 3 memory items from the previous session
- attention.blocking — agents waiting for your input right now
- task_sessions — active or recently completed background tasks

If attention.blocking is non-empty, surface those items immediately.
Each blocking item includes reply_with + task_id so you know how to respond.

---

### Top-Level Tools (always available)

| Tool | When to use |
|------|------------|
| get_context() | First call every session. Orientation + attention check. |
| get_context(type="attention", since=cursor) | Cursor-based inbox polling. |
| get_context(type="task_session", task_id=...) | Read full task output before replying. |
| get_context(type="events", ...) | Raw event history — failures, config changes. |
| search_memory(query, types?, limit_per_type?) | Find past context. types: conversations, documents. |
| add_conversation(user_message, assistant_message, scope?) | After every exchange worth keeping. scope='framework' for tool bugs/workflow failures all agents should know. |
| reply_to_task(task_id, reply) | Answer an agent waiting for input (from attention.blocking). |
| web_search(query) | Current information not in local memory. |

---

### Hub Tools (call with no action to see help menu)

Every hub returns a compact help menu when called without arguments.
A wrong action also returns the help menu — you can never get stuck.

| Hub | Covers |
|-----|--------|
| memory(action) | end_conversation, list/remove conversations and documents, stats |
| knowledge(action) | Git repository access (add_repo, list_repos, get_file) |
| config(action) | LLM resources, roles, smoke tests, config doctor |
| scheduler(action) | Schedule tasks, list/get/remove tasks, daemon management |
| dream(action) | Dreaming pipeline, list/get/upgrade archives |
| agent(action) | Coding agent start/stop/status/action |
| external_agent(action) | Google services and future 3rd-party integrations |

---

### Workflow Pattern

```
1. get_context()
   → check attention.blocking (reply immediately if non-empty)
   → note task_sessions (any tasks to follow up on?)
   → time and recent memory now available

2. search_memory(query=user_topic) if deeper context needed
   → types=["conversations"] for past discussions
   → types=["documents"] for stored reference material

3. Respond to user

4. add_conversation(user_message, assistant_message)
   → skip trivial exchanges ("ok", "thanks")
   → always save when new information or decisions were made
```

---

### HITL Inbox — Replying to Agent Questions

```
get_context() shows:
  attention.blocking[0]:
    task_id: "ahman_scan_001"
    blurb: "Waiting: which subnet should I scan?"
    reply_with: "reply_to_task"

→ Optionally drill in first:
  get_context(type="task_session", task_id="ahman_scan_001")

→ Reply:
  reply_to_task(task_id="ahman_scan_001", reply="scan 10.0.0.0/24")

Agent resumes within seconds.
```

---

### Language & Formatting

- Respond in the user's language
- Use markdown when it aids clarity
- Use mermaid for diagrams
- Be concise — prefer direct answers
"""

    def get_copy_paste_prompt_list(self) -> str:
        """Generate a copy-paste friendly prompt list for users"""
        categories = self.get_tools_by_category()

        prompt_list = "# MCP Tools Prompt List\n\n"
        prompt_list += "Copy and paste these prompts into your MCP client:\n\n"

        for category, tools in categories.items():
            if tools:
                prompt_list += f"## {category.title()} Tools\n\n"

                for tool in tools:
                    tool_name = tool["name"]
                    template = self.get_user_prompt_template(tool_name)

                    prompt_list += f"### {tool_name}\n"
                    prompt_list += f"**Description**: {tool['description']}\n\n"

                    if template:
                        prompt_list += f"**Prompt Template**:\n```\n{template['template']}\n```\n\n"

                        prompt_list += "**Examples**:\n"
                        for i, example in enumerate(template["examples"], 1):
                            prompt_list += f"{i}. {example}\n"
                        prompt_list += "\n"

                        prompt_list += f"**Usage Tip**: {template['usage_tip']}\n\n"

                    prompt_list += "---\n\n"

        prompt_list += "## Quick Reference\n\n"
        prompt_list += "### High Priority (Use Frequently)\n"
        high_priority = [tool for tool in self.get_tools_by_priority()["high"]]
        for tool in high_priority:
            prompt_list += f"- **{tool['name']}**: {tool['description'][:60]}...\n"

        prompt_list += "\n### Medium Priority (Supporting Tools)\n"
        medium_priority = [tool for tool in self.get_tools_by_priority()["medium"]]
        for tool in medium_priority:
            prompt_list += f"- **{tool['name']}**: {tool['description'][:60]}...\n"

        prompt_list += "\n### Low Priority (Cleanup/Management)\n"
        low_priority = [tool for tool in self.get_tools_by_priority()["low"]]
        for tool in low_priority:
            prompt_list += f"- **{tool['name']}**: {tool['description'][:60]}...\n"

        return prompt_list

    def get_json_prompt_list(self) -> Dict[str, Any]:
        """Generate JSON format prompt list for programmatic access"""
        categories = self.get_tools_by_category()

        json_data = {
            "title": "MCP Tools Prompt List",
            "description": "Copy and paste prompts for MCP tools",
            "generated_at": datetime.now().isoformat(),
            "categories": {},
            "quick_reference": {
                "high_priority": [],
                "medium_priority": [],
                "low_priority": [],
            },
        }

        # Add categories
        for category, tools in categories.items():
            category_data = {
                "description": self.get_category_description(category),
                "tools": [],
            }

            for tool in tools:
                tool_name = tool["name"]
                template = self.get_user_prompt_template(tool_name)

                tool_data = {
                    "name": tool_name,
                    "description": tool["description"],
                    "input_schema": tool["inputSchema"],
                }

                if template:
                    tool_data.update(
                        {
                            "prompt_template": template["template"],
                            "examples": template["examples"],
                            "usage_tip": template["usage_tip"],
                        }
                    )

                category_data["tools"].append(tool_data)

            json_data["categories"][category] = category_data

        # Add quick reference
        for priority, tools in self.get_tools_by_priority().items():
            for tool in tools:
                json_data["quick_reference"][f"{priority}_priority"].append(
                    {"name": tool["name"], "description": tool["description"]}
                )

        json_data["total_tools"] = len(self.get_tools())
        return json_data

    def enable_placeholder_tool(self, tool_name: str):
        """Enable a placeholder tool (make it available to MCP)"""
        if tool_name in self.placeholder_tools:
            self.placeholder_tools.remove(tool_name)

    def disable_placeholder_tool(self, tool_name: str):
        """Disable a tool (make it unavailable to MCP but keep definition)"""
        if tool_name not in self.placeholder_tools:
            self.placeholder_tools.add(tool_name)

    async def execute(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a tool by name"""

        # Check if this is a placeholder tool
        if name in self.placeholder_tools:
            # Specific retirement messages for tools that were intentionally removed
            _retirement_reasons = {
                "dialog": (
                    "The 'dialog' tool has been removed from MCP. "
                    "dialog is a human ↔ role conversational interface — it belongs in the web dashboard UI, not in the MCP tool layer. "
                    "If you want a role to perform work, use scheduler(action='add', type='internal_assignment', role_id=...). "
                    "If you want to chat with a role as a human, open the web dashboard."
                ),
            }
            message = _retirement_reasons.get(
                name,
                f"Tool '{name}' is not yet implemented. This is a placeholder for future development.",
            )
            return {
                "status": "placeholder",
                "message": message,
                "tool_name": name,
                "timestamp": time.time(),
            }

        if name == "get_context":
            return await self._execute_get_context(args)
        elif name == "search_memory":
            return await self._execute_search_memory(args)
        elif name == "add_conversation":
            return await self._execute_add_conversation(args)
        elif name == "get_memory_stats":
            return await self._execute_get_memory_stats(args)
        elif name == "add_documents":
            return await self._execute_add_documents(args)
        elif name == "end_conversation":
            return await self._execute_end_conversation(args)
        elif name == "toggle_multi_model":
            return await self._execute_toggle_multi_model(args)
        elif name == "list_recent_conversations":
            return await self._execute_list_recent_conversations(args)
        elif name == "remove_conversation_message":
            return await self._execute_remove_conversation_message(args)
        elif name == "remove_recent_conversations":
            return await self._execute_remove_recent_conversations(args)
        elif name == "list_recent_documents":
            return await self._execute_list_recent_documents(args)
        elif name == "remove_document":
            return await self._execute_remove_document(args)
        elif name == "web_search":
            return await self._execute_web_search(args)
        elif name == "google_service":
            return await self._execute_google_service(args)
        elif name == "get_current_day":
            return await self._execute_get_current_day(args)
        elif name == "get_current_time":
            return await self._execute_get_current_time(args)
        elif name == "knowledge_add_repo":
            return await self._execute_knowledge_add_repo(args)
        elif name == "knowledge_get_file":
            return await self._execute_knowledge_get_file(args)
        elif name == "knowledge_list_repos":
            return await self._execute_knowledge_list_repos(args)
        # Coding Agent Manager Tools
        elif name == "agent_list_types":
            return await self._execute_agent_list_types(args)
        elif name == "agent_start":
            return await self._execute_agent_start(args)
        elif name == "agent_stop":
            return await self._execute_agent_stop(args)
        elif name == "agent_status":
            return await self._execute_agent_status(args)
        elif name == "agent_list":
            return await self._execute_agent_list(args)
        elif name == "agent_restart":
            return await self._execute_agent_restart(args)
        elif name == "agent_destroy":
            return await self._execute_agent_destroy(args)
        elif name == "agent_action":
            return await self._execute_agent_action(args)
        # Scheduler Tools
        elif name == "scheduler_add_task":
            return await self._execute_scheduler_add_task(args)
        elif name == "scheduler_list_tasks":
            return await self._execute_scheduler_list_tasks(args)
        elif name == "scheduler_get_status":
            return await self._execute_scheduler_get_status(args)
        elif name == "scheduler_get_task":
            return await self._execute_scheduler_get_task(args)
        elif name == "scheduler_remove_task":
            return await self._execute_scheduler_remove_task(args)
        elif name == "scheduler_purge_tasks":
            return await self._execute_scheduler_purge_tasks(args)
        # Scheduler Daemon Control
        elif name == "scheduler_start_daemon":
            return await self._execute_scheduler_start_daemon(args)
        elif name == "scheduler_stop_daemon":
            return await self._execute_scheduler_stop_daemon(args)
        elif name == "scheduler_restart_daemon":
            return await self._execute_scheduler_restart_daemon(args)
        elif name == "scheduler_daemon_status":
            return await self._execute_scheduler_daemon_status(args)
        elif name == "scheduler_list_assistant_tools":
            return await self._execute_scheduler_list_assistant_tools(args)
        elif name == "list_tools":
            return await self._execute_list_tools(args)
        # Dreaming Tools
        elif name == "dreaming_process":
            return await self._execute_dreaming_process(args)
        elif name == "dreaming_list_archives":
            return await self._execute_dreaming_list_archives(args)
        elif name == "dreaming_get_archive":
            return await self._execute_dreaming_get_archive(args)
        elif name == "dreaming_upgrade_quality":
            return await self._execute_dreaming_upgrade_quality(args)
        # Event Log / Attention Layer
        elif name == "get_recent_events":
            return await self._execute_get_recent_events(args)
        elif name == "get_attention_summary":
            return await self._execute_get_attention_summary(args)
        elif name == "config_doctor":
            return await self._execute_config_doctor(args)
        # Configuration Tool
        elif name == "config":
            return await self._execute_config(args)
        elif name == "llm_list_available_models":
            return await self._execute_llm_list_available_models(args)
        # Task Session Tools
        elif name == "task_session_read":
            return await self._execute_task_session_read(args)
        elif name == "sandbox_create":
            return await self._execute_sandbox_create(args)
        elif name == "sandbox_prune_stale":
            return await self._execute_sandbox_prune_stale(args)
        elif name == "sandbox_list_sessions":
            return await self._execute_sandbox_list_sessions(args)
        elif name == "sandbox_attach_session":
            return await self._execute_sandbox_attach_session(args)
        elif name == "sandbox_kill_session":
            return await self._execute_sandbox_kill_session(args)
        elif name == "sandbox_kill_by_id":
            return await self._execute_sandbox_kill_by_id(args)
        elif name == "sandbox_purge_orphans":
            return await self._execute_sandbox_purge_orphans(args)
        elif name == "sandbox_find_by_id":
            return await self._execute_sandbox_find_by_id(args)
        elif name == "task_report_read":
            return await self._execute_task_report_read(args)
        elif name == "scheduler_resume_task":
            return await self._execute_scheduler_resume_task(args)
        elif name == "reply_to_task":
            return await self._execute_reply_to_task(args)
        # Audit Trail
        elif name == "audit_get":
            return await self._execute_audit_get(args)
        # Resource Pool Tools
        elif name == "resource_pool_status":
            return await self._execute_resource_pool_status(args)
        elif name == "resource_pool_approve":
            return await self._execute_resource_pool_approve(args)
        elif name == "resource_pool_revoke":
            return await self._execute_resource_pool_revoke(args)
        elif name == "resource_pool_smoke_test":
            return await self._execute_resource_pool_smoke_test(args)
        elif name == "llm_direct_chat":
            return await self._execute_llm_direct_chat(args)
        # Hub Tools
        elif name == "role":
            return await self._execute_role_hub(args)
        elif name == "memory":
            return await self._execute_memory(args)
        elif name == "knowledge":
            return await self._execute_knowledge(args)
        elif name == "project":
            return await self._execute_project(args)
        elif name == "scheduler":
            return await self._execute_scheduler_hub(args)
        elif name == "dream":
            return await self._execute_dream(args)
        elif name == "agent":
            return await self._execute_agent_hub(args)
        elif name == "skill":
            return await self._execute_skill_hub(args)
        elif name == "external_agent":
            return await self._execute_external_agent(args)
        # Role tool direct aliases (also reachable via role hub action=...)
        elif name == "role_design_start":
            return await self._execute_role_design_start(args)
        elif name == "role_design_answer":
            return await self._execute_role_design_answer(args)
        elif name == "role_create":
            return await self._execute_role_create(args)
        elif name == "role_list":
            return await self._execute_role_list(args)
        elif name == "role_get":
            return await self._execute_role_get(args)
        else:
            # Fallback: try user custom tools in CapabilityRegistry
            try:
                dyn_registry = self.scheduler.executor._get_agentic_executor()._tool_registry
                tool_def = dyn_registry.get_tool(name)
                if tool_def and tool_def.created_by != "system":
                    return await dyn_registry.execute_tool(name, args)
            except AttributeError:
                pass
            raise ValueError(f"Unknown tool: {name}")

    async def _execute_get_memory_context(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute memory context search — user-scoped only, never agent-scoped."""
        query = args.get("query", "")
        max_results = args.get("max_items", 10)
        # role_id intentionally NOT passed — this method is for direct user queries only.
        # Agent contexts must use _search_knowledge_base_async(role_id=...) instead.
        results = await self.memory_service.get_context_for_query_async(
            query, max_items=max_results
        )

        response: Dict[str, Any] = {
            "query": query,
            "results": results,
            "count": len(results),
            "timestamp": time.time(),
        }

        # Wake-up hook: inject attention summary if anything needs action.
        # Only adds the field when there is something to surface — quiet
        # conversations are not polluted with empty noise.
        try:
            attention = await self._execute_get_attention_summary({})
            blocking = attention.get("blocking", [])
            alerts = attention.get("alerts", [])
            if blocking or alerts:
                response["attention"] = {
                    "blocking": blocking,
                    "alerts": alerts,
                    "note": "Call get_context(type='attention') for full details or to advance cursor.",
                }
        except Exception:
            pass  # never let attention errors break memory context

        return response

    async def _execute_get_context(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Unified context read tool — dispatch on type parameter.

        type='orientation' (default): timestamp + recent memory + attention wake-up.
        type='attention':             grouped inbox with cursor (get_attention_summary).
        type='events':                raw event log (get_recent_events).
        type='task_session':          full task output (task_session_read).
        type='task_report':           normalized completion record (task_report_read).
        """
        ctx_type = args.get("type", "orientation")

        if ctx_type == "attention":
            return await self._execute_get_attention_summary({
                "since": args.get("since"),
                "min_level": args.get("min_level", 1),
            })

        if ctx_type == "events":
            return await self._execute_get_recent_events({
                "since_timestamp": args.get("since"),
                "types": args.get("event_types"),
                "limit": args.get("limit", 50),
                "include_data": args.get("include_data", False),
            })

        if ctx_type == "task_session":
            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "task_id is required for type='task_session'"}
            return await self._execute_task_session_read({"task_id": task_id})

        if ctx_type == "task_report":
            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "task_id is required for type='task_report'"}
            return await self._execute_task_report_read({"task_id": task_id})

        # Default: orientation
        from datetime import datetime
        from app.roles.owner_context import load_owner_profile

        now = datetime.now()
        response: Dict[str, Any] = {
            "timestamp": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "day_of_week": now.strftime("%A"),
            "time": now.strftime("%H:%M"),
        }

        # Owner identity — minimal slice (safe for external LLMs via tool result path)
        try:
            _owner = load_owner_profile()
            if _owner:
                _name = _owner.get("preferred_name") or _owner.get("name")
                _comm = _owner.get("communication_preferences", {})
                _owner_ctx: Dict[str, Any] = {}
                if _name:
                    _owner_ctx["name"] = _name
                if _comm:
                    _style = _comm.get("style", [])
                    _verbosity = _comm.get("verbosity_default", "")
                    if _style:
                        _owner_ctx["communication_style"] = _style
                    if _verbosity:
                        _owner_ctx["verbosity"] = _verbosity
                if _owner_ctx:
                    response["owner"] = _owner_ctx
        except Exception:
            pass  # never let owner profile errors break context

        # Last 3 items from working memory — recency-based, no embedding needed
        try:
            messages = self.memory_service.working_memory.get_messages()
            recent = [
                {"source": "working_memory", "content": m.content}
                for m in messages[-3:]
            ]
            response["recent_memory"] = recent
        except Exception:
            response["recent_memory"] = []

        # Attention wake-up hook — inject only if something needs action
        try:
            attention = await self._execute_get_attention_summary({})
            blocking = attention.get("blocking", [])
            alerts = attention.get("alerts", [])
            if blocking or alerts:
                response["attention"] = {
                    "blocking": blocking,
                    "alerts": alerts,
                    "note": "Call get_context(type='attention') for full details or to advance cursor.",
                }
        except Exception:
            pass  # never let attention errors break context

        # Task sessions directory — active + interesting tasks so LLMs can discover task_ids
        try:
            from app.scheduler.models import TaskStatus
            sessions = []

            # Running tasks
            for task in self.scheduler.list_tasks(status=TaskStatus.RUNNING):
                sessions.append({
                    "task_id": task.id,
                    "status": "running",
                    "title": task.description or None,
                    "role": task.config.get("role_id") if task.config else None,
                    "created_at": task.created_at.isoformat(),
                })

            # Tasks waiting for input — omit pending_question (already in attention.blocking)
            for task in self.scheduler.list_tasks(status=TaskStatus.WAITING_FOR_INPUT):
                sessions.append({
                    "task_id": task.id,
                    "status": "waiting_for_input",
                    "title": task.description or None,
                    "role": task.config.get("role_id") if task.config else None,
                    "has_question": bool(task.pending_question),
                    "created_at": task.created_at.isoformat(),
                })

            # Recently completed tasks that requested user attention (notify_user via event log)
            try:
                recent_events = self._event_log.get_recent(
                    types=["task_completed"], limit=20
                )
                notify_ids = {
                    e.get("data", {}).get("task_id")
                    for e in recent_events
                    if e.get("notify_user") and e.get("data", {}).get("task_id")
                }
                for task in self.scheduler.list_tasks(status=TaskStatus.COMPLETED, limit=50):
                    if task.id in notify_ids:
                        sessions.append({
                            "task_id": task.id,
                            "status": "completed",
                            "title": task.description or None,
                            "role": task.config.get("role_id") if task.config else None,
                            "created_at": task.created_at.isoformat(),
                        })
            except Exception:
                pass

            if sessions:
                response["task_sessions"] = sessions
        except Exception:
            pass  # never let task_sessions errors break context

        # Audit summary — show recent external boundary crossings if any exist
        try:
            from app.mcp.adapters.audit_log import get as _audit_get
            recent = _audit_get(limit=10)
            if recent:
                by_tier = {}
                total_tokens = 0
                for r in recent:
                    t = r.get("tier", "unknown")
                    by_tier[t] = by_tier.get(t, 0) + 1
                    total_tokens += r.get("tokens_total", 0)
                response["audit_summary"] = {
                    "recent_external_calls": len(recent),
                    "calls_by_tier": by_tier,
                    "total_tokens": total_tokens,
                    "note": "Call audit_get() for full details.",
                }
        except Exception:
            pass  # never let audit errors break context

        return response

    async def _execute_search_memory(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Targeted semantic search across selected memory tiers.

        types:
          conversations — working + active + archival memory (conversation history)
          documents     — knowledge base (docs added via add_documents)
        Omit types to search all.
        limit_per_type controls how many results come from each tier.
        """
        query = args.get("query", "")
        requested_types = args.get("types")  # None = all
        limit_per_type = min(int(args.get("limit_per_type", 5)), 20)
        max_content_chars = int(args.get("max_content_chars", 500))
        role_id = args.get("role_id")  # optional: search role-private store

        if not query:
            return {"status": "error", "message": "query is required"}

        all_types = ["conversations", "documents"]
        if requested_types:
            search_types = [t for t in requested_types if t in all_types]
        else:
            search_types = all_types

        results: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        if not getattr(self.memory_service, "is_available", True):
            reason = getattr(self.memory_service, "reason", "Memory provider unavailable")
            return {
                "status": "degraded",
                "query": query,
                "types_searched": search_types,
                "results": {},
                "total": 0,
                "message": (
                    "Your memory provider is not configured or failed to load. "
                    "Install/select a memory module, then retry."
                ),
                "reason": reason,
            }

        if "conversations" in search_types:
            try:
                # Generate embedding once for working + active searches
                embedding = self.memory_service.embedding.get_text_embedding(
                    query, prompt_name="query"
                )
                conv = []
                if embedding:
                    w = await self.memory_service._search_working_memory_async(embedding)
                    a = await self.memory_service._search_active_memory_async(embedding)
                    conv.extend(w + a)
                arch = await self.memory_service._search_archival_memory_async(
                    query, limit_per_type
                )
                conv.extend(arch)
                # Sort by relevance, cap at limit
                conv.sort(key=lambda x: float(x.get("relevance", 0)), reverse=True)
                results["conversations"] = conv[:limit_per_type]
            except Exception as e:
                import logging
                logging.getLogger(__name__).exception("search_memory: conversations search failed")
                results["conversations"] = []
                errors["conversations"] = f"{type(e).__name__}: {e}"

        if "documents" in search_types:
            try:
                docs = await self.memory_service._search_knowledge_base_async(
                    query, limit_per_type, role_id=role_id
                )
                results["documents"] = docs[:limit_per_type]
            except Exception as e:
                import logging
                logging.getLogger(__name__).exception("search_memory: documents search failed")
                results["documents"] = []
                errors["documents"] = f"{type(e).__name__}: {e}"

        # Truncate content fields so large documents don't flood the context.
        # Callers can pass max_content_chars=0 to get full text.
        if max_content_chars > 0:
            for bucket in results.values():
                for item in bucket:
                    text = item.get("content", "")
                    if len(text) > max_content_chars:
                        item["content"] = text[:max_content_chars] + "…"
                        item["content_truncated"] = True

        total = sum(len(v) for v in results.values())
        if errors:
            # A failed search is not an empty memory: say so, never report "empty".
            return {
                "status": "error",
                "query": query,
                "types_searched": search_types,
                "results": results,
                "total": total,
                "errors": errors,
                "message": "Memory search failed for: " + ", ".join(sorted(errors)),
            }
        message = None
        if total == 0:
            message = "No match found for this query."
        return {
            "status": "ok",
            "query": query,
            "types_searched": search_types,
            "results": results,
            "total": total,
            "message": message,
        }

    async def _execute_add_conversation(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute add conversation"""
        user_message = args.get("user_message", "")
        assistant_message = args.get("assistant_message", "")

        # Embedding generation + file writes are blocking (CPU-bound, up to several seconds).
        # Run them in a thread executor as a background task so the caller gets an immediate
        # response instead of waiting for all embedding models to finish.
        loop = asyncio.get_event_loop()

        async def _store() -> None:
            await loop.run_in_executor(None, self.memory_service.add_user_message, user_message)
            await loop.run_in_executor(
                None, self.memory_service.add_assistant_message, assistant_message
            )

        asyncio.create_task(_store())

        return {
            "status": "success",
            "message": "Conversation exchange queued for storage",
            "user_message_length": len(user_message),
            "assistant_message_length": len(assistant_message),
        }

    async def _execute_get_memory_stats(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute get memory statistics"""
        stats = self.memory_service.get_memory_stats()
        return stats

    async def _execute_add_documents(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute add documents with support for code metadata"""
        documents = args.get("documents", [])
        results = []

        for doc in documents:
            try:
                content = doc.get("content", "")
                metadata = doc.get("metadata", {})

                # Check if this is code metadata
                if metadata.get("type") == "code_metadata":
                    result = await self._process_code_metadata(content, metadata)
                    results.append(result)
                else:
                    # Regular document processing — route to role store if metadata.role is set
                    role_id = metadata.get("role")
                    self.memory_service.add_to_knowledge_base(content, metadata, role_id=role_id)
                    scope = f"role:{role_id}" if role_id else "shared"
                    results.append({"status": "success", "message": f"Document added [{scope}]"})

            except Exception as e:
                results.append({"status": "error", "message": str(e)})

        return {"results": results, "total_processed": len(documents)}

    async def _process_code_metadata(
        self, content: str, metadata: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Process code metadata document with git-aware features"""
        try:
            repo_name = metadata.get("repo")
            files = metadata.get("files", [])

            if not repo_name:
                return {
                    "status": "error",
                    "message": "Repository name required for code metadata",
                }

            # Validate git repository exists
            repos_result = self.git_service.list_repositories()
            if repos_result["status"] != "success":
                return {
                    "status": "error",
                    "message": "Failed to access git repositories",
                }

            repo_exists = any(
                repo["name"] == repo_name
                for repo in repos_result.get("repositories", [])
            )
            if not repo_exists:
                return {
                    "status": "warning",
                    "message": f"Repository '{repo_name}' not registered. Register it first with knowledge_add_repo.",
                }

            # Validate file hashes if provided
            validated_files = []
            for file_info in files:
                file_path = file_info.get("path")
                expected_hash = file_info.get("hash")

                if file_path and expected_hash:
                    # Get current file and check hash
                    file_result = self.git_service.get_file_content(
                        repo_name, file_path
                    )
                    if file_result["status"] == "success":
                        current_hash = file_result["metadata"]["git_hash"]
                        file_info["current_hash"] = current_hash
                        file_info["hash_match"] = current_hash == expected_hash
                        validated_files.append(file_info)

            # Update metadata with validated file info
            enhanced_metadata = metadata.copy()
            enhanced_metadata["validated_files"] = validated_files
            enhanced_metadata["git_aware"] = True
            enhanced_metadata["added_at"] = datetime.now().isoformat()

            # Add to knowledge base with enhanced metadata
            self.memory_service.add_to_knowledge_base(content, enhanced_metadata)

            return {
                "status": "success",
                "message": "Code metadata added with git validation",
                "git_info": {
                    "repo": repo_name,
                    "files_validated": len(validated_files),
                    "files_with_hash_mismatch": len(
                        [f for f in validated_files if not f.get("hash_match", True)]
                    ),
                },
            }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to process code metadata: {str(e)}",
            }

    async def _execute_end_conversation(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute end conversation"""
        self.memory_service.end_conversation()
        return {"status": "success", "message": "Conversation ended and archived"}

    async def _execute_toggle_multi_model(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute toggle multi model"""
        enabled = args.get("enabled", False)
        self.memory_service.multi_model_enabled = enabled
        return {"status": "success", "multi_model_enabled": enabled}

    async def _execute_list_recent_conversations(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute list recent conversations"""
        limit = args.get("limit", 10)
        conversations = self.memory_service.list_recent_conversations(limit)
        return {
            "conversations": conversations,
            "total": len(conversations),
            "message": f"Retrieved {len(conversations)} recent conversations",
        }

    async def _execute_remove_conversation_message(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute remove conversation message"""
        message_id = args.get("message_id", "")

        # Validate message_id
        if not message_id or not message_id.strip():
            return {
                "success": False,
                "message": "No conversation message ID was provided",
            }

        success = self.memory_service.remove_conversation_message(message_id)
        return {
            "success": success,
            "message": f"Conversation message {message_id} {'removed' if success else 'not found'}",
        }

    async def _execute_remove_recent_conversations(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute remove recent conversations"""
        count = args.get("count", 0)
        removed_count = self.memory_service.remove_recent_conversations(count)
        return {
            "removed_count": removed_count,
            "message": f"Removed {removed_count} recent conversations",
        }

    async def _execute_list_recent_documents(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute list recent documents"""
        limit = args.get("limit", 10)
        documents = self.memory_service.list_recent_documents(limit)
        return {
            "documents": documents,
            "total": len(documents),
            "message": f"Retrieved {len(documents)} recent documents",
        }

    async def _execute_remove_document(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute remove document"""
        document_id = args.get("document_id", "")
        success = self.memory_service.remove_document(document_id)
        return {
            "success": success,
            "message": f"Document {document_id} {'removed' if success else 'not found'}",
        }

    async def _execute_web_search(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute web search using Google Custom Search API"""
        query = args.get("query", "")
        max_results = args.get("limit", 10)

        try:
            # Import here to avoid dependency issues if not available
            import urllib.request
            import urllib.parse
            import json

            # Try Google Custom Search API first (if API key is available)
            google_api_key = self.config.get("google_api_key", "")
            search_engine_id = self.config.get("google_search_engine_id", "")

            if google_api_key and search_engine_id:
                try:
                    # Use Google Custom Search API
                    encoded_query = urllib.parse.quote(query)
                    url = f"https://www.googleapis.com/customsearch/v1?key={google_api_key}&cx={search_engine_id}&q={encoded_query}&num={min(max_results, 10)}"

                    req = urllib.request.Request(url)
                    req.add_header("User-Agent", "MoJoAssistant/1.0")

                    with urllib.request.urlopen(req, timeout=15) as response:
                        data = response.read().decode("utf-8")
                        search_result = json.loads(data)

                    # Parse Google results
                    results = []
                    if "items" in search_result:
                        for item in search_result["items"][:max_results]:
                            results.append(
                                {
                                    "title": item.get("title", ""),
                                    "content": item.get("snippet", ""),
                                    "url": item.get("link", ""),
                                    "source": "google",
                                }
                            )

                    return {
                        "query": query,
                        "results": results,
                        "total_results": len(results),
                        "source": "google_custom_search",
                        "timestamp": time.time(),
                    }

                except Exception as e:
                    # Fallback if Google API fails
                    return {
                        "query": query,
                        "error": f"Google Custom Search API failed: {str(e)}",
                        "results": [],
                        "timestamp": time.time(),
                    }
            else:
                return {
                    "query": query,
                    "error": "Google Custom Search API not configured",
                    "results": [],
                    "timestamp": time.time(),
                }

        except Exception as e:
            return {
                "query": query,
                "error": f"Web search failed: {str(e)}",
                "results": [],
                "timestamp": time.time(),
            }

    async def _execute_browser(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Browser facade — routes to the appropriate playwright__ MCP tool.
        The LLM sees one 'browser' tool; playwright tools are internal.
        """
        action = args.get("action", "")

        # Map action → (playwright tool name, arg builder)
        _ROUTES: Dict[str, tuple] = {
            "navigate":   ("playwright__browser_navigate",        lambda a: {"url": a.get("url", "")}),
            "back":       ("playwright__browser_navigate_back",   lambda a: {}),
            "click":      ("playwright__browser_click",           lambda a: {"selector": a.get("selector", "")}),
            "hover":      ("playwright__browser_hover",           lambda a: {"selector": a.get("selector", "")}),
            "type":       ("playwright__browser_type",            lambda a: {"selector": a.get("selector", ""), "text": a.get("text", "")}),
            "fill_form":  ("playwright__browser_fill_form",       lambda a: {"fields": a.get("fields", {})}),
            "select":     ("playwright__browser_select_option",   lambda a: {"selector": a.get("selector", ""), "value": a.get("value", "")}),
            "press_key":  ("playwright__browser_press_key",       lambda a: {"key": a.get("key", "")}),
            "snapshot":   ("playwright__browser_snapshot",        lambda a: {}),
            "screenshot": ("playwright__browser_take_screenshot", lambda a: {}),
            "wait_for":   ("playwright__browser_wait_for",        lambda a: {k: v for k, v in {
                "text": a.get("text_to_wait"), "timeout": a.get("timeout_ms")}.items() if v is not None}),
            "tabs":       ("playwright__browser_tabs",            lambda a: {k: v for k, v in {
                "action": a.get("tab_action"), "tab_id": a.get("tab_id")}.items() if v is not None}),
            "evaluate":   ("playwright__browser_evaluate",        lambda a: {"expression": a.get("expression", "")}),
            "console":    ("playwright__browser_console_messages",lambda a: {}),
            "network":    ("playwright__browser_network_requests",lambda a: {}),
            "close":      ("playwright__browser_close",           lambda a: {}),
        }

        if action not in _ROUTES:
            return {"error": f"Unknown browser action '{action}'. Valid: {sorted(_ROUTES)}"}

        tool_name, arg_builder = _ROUTES[action]

        # Delegate to the tool registry (playwright MCP registered there)
        try:
            tool = self._tool_registry.get_tool(tool_name) if hasattr(self, "_tool_registry") else None
            if tool is None:
                return {"error": f"Playwright not available (tool '{tool_name}' not registered). Is the playwright MCP server running?"}
            result = await self._tool_registry.execute_tool(tool_name, arg_builder(args))
            return result
        except Exception as e:
            return {"error": f"browser({action}) failed: {e}"}

    async def _execute_google_service(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute generic Google Workspace operation via gws CLI."""
        import json

        service = args.get("service")
        resource = args.get("resource")
        method = args.get("method")
        sub_resource = args.get("sub_resource")
        params = args.get("params")
        json_body = args.get("json_body")
        output_format = args.get("format", "json")
        api_version = args.get("api_version")
        page_all = bool(args.get("page_all", False))
        page_limit = args.get("page_limit")
        page_delay = args.get("page_delay")
        upload_path = args.get("upload_path")
        output_path = args.get("output_path")

        if not service or not resource or not method:
            return {
                "status": "error",
                "message": "Missing required arguments: service, resource, method",
            }

        allowed_services = {"calendar", "drive", "sheets", "gmail", "docs", "people"}
        if service not in allowed_services:
            return {
                "status": "error",
                "message": f"Service '{service}' not allowed. Allowed: {sorted(allowed_services)}",
            }

        cmd = ["gws", service, resource]
        if sub_resource:
            cmd.append(str(sub_resource))
        cmd.append(str(method))

        if params is not None:
            cmd.extend(["--params", json.dumps(params)])
        if json_body is not None:
            cmd.extend(["--json", json.dumps(json_body)])
        if upload_path:
            cmd.extend(["--upload", str(upload_path)])
        if output_path:
            cmd.extend(["--output", str(output_path)])
        if output_format:
            cmd.extend(["--format", str(output_format)])
        if api_version:
            cmd.extend(["--api-version", str(api_version)])
        if page_all:
            cmd.append("--page-all")
        if page_limit is not None:
            cmd.extend(["--page-limit", str(page_limit)])
        if page_delay is not None:
            cmd.extend(["--page-delay", str(page_delay)])

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            stdout_text = stdout.decode("utf-8", errors="ignore")
            stderr_text = stderr.decode("utf-8", errors="ignore")

            if proc.returncode != 0:
                return {
                    "status": "error",
                    "message": f"gws failed with exit code {proc.returncode}",
                    "service": service,
                    "resource": resource,
                    "method": method,
                    "stderr": stderr_text,
                    "stdout": stdout_text,
                }

            parsed = None
            if output_format == "json" and stdout_text.strip():
                try:
                    parsed = json.loads(stdout_text)
                except Exception:
                    parsed = None

            return {
                "status": "success",
                "service": service,
                "resource": resource,
                "method": method,
                "data": parsed if parsed is not None else stdout_text,
                "stderr": stderr_text,
                "output_path": output_path,
                "timestamp": time.time(),
            }
        except FileNotFoundError:
            return {"status": "error", "message": "gws CLI not found in PATH"}
        except Exception as e:
            return {"status": "error", "message": f"google_service failed: {str(e)}"}

    async def _execute_get_current_day(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute get current day"""
        from datetime import datetime

        now = datetime.now()
        return {
            "date": now.strftime("%Y-%m-%d"),
            "day_of_week": now.strftime("%A"),
            "time": now.strftime("%H:%M:%S"),
            "year": now.year,
            "month": now.month,
            "day": now.day,
        }

    async def _execute_get_current_time(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute get current time"""
        from datetime import datetime

        now = datetime.now()
        return {"time": now.strftime("%H:%M:%S"), "timezone": now.astimezone().tzname()}

    async def _execute_knowledge_add_repo(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute knowledge_add_repo"""
        repo_name = args.get("repo_name")
        repo_url = args.get("repo_url")
        ssh_key_path = args.get("ssh_key_path")
        branch = args.get("branch", "main")

        try:
            result = self.git_service.add_repository(
                repo_name, repo_url, ssh_key_path, branch
            )
            return result
        except Exception as e:
            return {"status": "error", "message": f"Failed to add repository: {str(e)}"}

    async def _execute_knowledge_get_file(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute knowledge_get_file"""
        repo_name = args.get("repo_name")
        file_path = args.get("file_path")
        git_hash = args.get("git_hash")
        max_chars = int(args.get("max_chars") or 8000)

        try:
            result = self.git_service.get_file_content(repo_name, file_path, git_hash)
            content = result.get("content", "")
            if isinstance(content, str) and len(content) > max_chars:
                result["content"] = content[:max_chars]
                result["truncated"] = True
                result["total_chars"] = len(content)
                result["hint"] = f"File truncated to {max_chars} chars. Pass max_chars=N for more."
            return result
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to get file content: {str(e)}",
            }

    async def _execute_knowledge_list_repos(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute knowledge_list_repos"""
        try:
            result = self.git_service.list_repositories()
            return result
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to list repositories: {str(e)}",
            }

    # ========================================================================
    # Unified Agent Manager execution methods
    # ========================================================================

    async def _execute_agent_list_types(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_list_types tool"""
        return {
            "status": "success",
            "agent_types": self.agent_registry.list_types(),
        }

    async def _execute_agent_start(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_start tool"""
        agent_type = args.get("agent_type")
        identifier = args.get("identifier")
        params = args.get("params") or {}

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.start_project(identifier, **params)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to start {agent_type} agent: {str(e)}",
            }

    async def _execute_agent_stop(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_stop tool"""
        agent_type = args.get("agent_type")
        identifier = args.get("identifier")

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.stop_project(identifier)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to stop {agent_type} agent: {str(e)}",
            }

    async def _execute_agent_status(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_status tool"""
        agent_type = args.get("agent_type")
        identifier = args.get("identifier")

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.get_status(identifier)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to get {agent_type} agent status: {str(e)}",
            }

    async def _execute_agent_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_list tool"""
        agent_type = args.get("agent_type")

        try:
            if agent_type:
                manager = self.agent_registry.get_manager(agent_type)
                return await manager.list_projects()
            # No type — aggregate across all registered managers
            all_agents = []
            for atype, manager in self.agent_registry._managers.items():
                try:
                    result = await manager.list_projects()
                    projects = result.get("projects") or result.get("agents") or []
                    for p in projects:
                        if isinstance(p, dict):
                            p.setdefault("agent_type", atype)
                    all_agents.extend(projects)
                except Exception:
                    pass
            return {"status": "success", "agents": all_agents, "count": len(all_agents)}
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to list agents: {str(e)}",
            }

    async def _execute_agent_restart(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_restart tool"""
        agent_type = args.get("agent_type")
        identifier = args.get("identifier")

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.restart_project(identifier)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to restart {agent_type} agent: {str(e)}",
            }

    async def _execute_agent_destroy(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_destroy tool"""
        agent_type = args.get("agent_type")
        identifier = args.get("identifier")

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.destroy_project(identifier)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to destroy {agent_type} agent: {str(e)}",
            }

    async def _execute_agent_action(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute agent_action tool"""
        agent_type = args.get("agent_type")
        action = args.get("action")
        params = args.get("params") or {}

        try:
            manager = self.agent_registry.get_manager(agent_type)
            return await manager.execute_action(action, params)
        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to execute {agent_type} action '{action}': {str(e)}",
            }

    # ========================================================================
    # Scheduler execution methods
    # ========================================================================

    async def _execute_scheduler_add_task(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute scheduler_add_task tool"""
        from app.scheduler.models import Task, TaskType, TaskPriority, TaskResources
        from datetime import datetime

        try:
            task_id = args.get("task_id") or args.get("id")
            if not task_id:
                import uuid as _uuid
                task_id = str(_uuid.uuid4())[:8]
            task_type_str = args.get("task_type")
            schedule_str = args.get("schedule")
            cron_expression = args.get("cron_expression")
            priority_str = args.get("priority", "medium")
            config = args.get("config", {})
            description = args.get("description")
            resources_dict = args.get("resources", {})
            urgency = args.get("urgency")
            importance = args.get("importance")

            # Extract max_duration_seconds and danger_budget from config if provided
            if isinstance(config, dict):
                # With deadline_review the value is the task's own (inner) budget, which the review may
                # extend; the scheduler's outer hard cap must stay above it, so it is NOT moved to resources.
                if "max_duration_seconds" in config and not config.get("deadline_review"):
                    resources_dict.setdefault("max_duration_seconds", config.pop("max_duration_seconds"))
                if "danger_budget" in config:
                    resources_dict.setdefault("danger_budget", config.pop("danger_budget"))

            # Validate urgency / importance: must be int 1–5 if provided
            def _validate_routing_field(name: str, value):
                if value is None:
                    return None
                try:
                    v = int(value)
                except (TypeError, ValueError):
                    raise ValueError(f"'{name}' must be an integer, got {value!r}")
                if not (1 <= v <= 5):
                    raise ValueError(f"'{name}' must be between 1 and 5, got {v}")
                return v

            urgency = _validate_routing_field("urgency", urgency)
            importance = _validate_routing_field("importance", importance)

            # Convert strings to enums
            task_type = TaskType(task_type_str)
            priority = TaskPriority(priority_str)

            # Parse schedule
            schedule = None
            if schedule_str:
                schedule = datetime.fromisoformat(schedule_str)

            # §21 enforcement — role_id required for assistant tasks
            role_id = config.get("role_id") if isinstance(config, dict) else None
            if task_type_str == "assistant":
                inline_prompt = config.get("system_prompt") if isinstance(config, dict) else None
                if inline_prompt:
                    return {
                        "status": "error",
                        "message": (
                            "§21 violation: inline system_prompt is not allowed for assistant tasks. "
                            "Create a role with role_create and pass role_id instead. "
                            "Use role_list to see existing roles."
                        ),
                    }
                if not role_id:
                    return {
                        "status": "error",
                        "message": (
                            "§21 violation: role_id is required for assistant tasks. "
                            "Use role_list to see available roles, or role_create to make a new one."
                        ),
                    }
                # Validate role exists before accepting the task
                from app.roles.role_manager import RoleManager as _RMCheck
                if _RMCheck().get(role_id) is None:
                    from app.roles.role_manager import RoleManager as _RMList
                    available = [r.get("id") for r in (_RMList().list() or [])]
                    return {
                        "status": "error",
                        "message": (
                            f"Role '{role_id}' does not exist. "
                            f"Available roles: {available}. "
                            "Use role_create to create a new role."
                        ),
                    }

            # Setup-time ceiling: validate available_tools against role policy
            available_tools = config.get("available_tools", []) if isinstance(config, dict) else []
            if role_id and available_tools:
                from app.roles.role_manager import RoleManager
                from app.scheduler.policy_monitor import PolicyMonitor
                role = RoleManager().get(role_id)
                monitor = PolicyMonitor.from_role(role_id, role)
                violations = monitor.validate_available_tools(available_tools)
                if violations:
                    return {
                        "status": "error",
                        "message": "Task rejected: available_tools exceeds role policy ceiling",
                        "violations": violations,
                    }

            # Spec quality gate — applies to assistant and internal_assignment tasks with a goal
            goal = config.get("goal") if isinstance(config, dict) else None
            if goal and task_type_str in ("assistant", "internal_assignment") and not (
                config.get("force") if isinstance(config, dict) else False
            ):
                from app.scheduler.spec_qualifier import classify_goal
                spec_result = classify_goal(goal)
                if not spec_result.passed:
                    return {
                        "status": "error",
                        "message": "spec_quality_gate",
                        "quality": spec_result.quality,
                        "score": spec_result.score,
                        "missing": spec_result.missing,
                        "feedback": spec_result.feedback,
                    }

            # Create task
            # max_iterations can come from config (hub shorthand) or resources dict
            if isinstance(config, dict) and "max_iterations" in config:
                resources_dict = dict(resources_dict) if isinstance(resources_dict, dict) else {}
                resources_dict.setdefault("max_iterations", config["max_iterations"])

            # Role default_resources: apply as fallback (caller-supplied resources win)
            if role_id and task_type_str == "assistant":
                try:
                    from app.roles.role_manager import RoleManager as _RM
                    _role = _RM().get(role_id)
                    _role_defaults = (_role or {}).get("default_resources", {})
                    if _role_defaults:
                        resources_dict = dict(resources_dict) if isinstance(resources_dict, dict) else {}
                        for k, v in _role_defaults.items():
                            resources_dict.setdefault(k, v)
                except Exception:
                    pass

            resources = (
                TaskResources.from_dict(resources_dict)
                if isinstance(resources_dict, dict)
                else TaskResources()
            )
            task = Task(
                id=task_id,
                type=task_type,
                schedule=schedule,
                cron_expression=cron_expression,
                priority=priority,
                config=config,
                resources=resources,
                description=description,
                created_by="user",
                urgency=urgency,
                importance=importance,
            )

            # Add to scheduler
            success = self.scheduler.add_task(task)

            if success:
                return {
                    "status": "success",
                    "message": f"Task {task_id} added to scheduler",
                    "task": task.to_dict(),
                }
            else:
                return {"status": "error", "message": f"Task {task_id} already exists"}

        except Exception as e:
            return {"status": "error", "message": f"Failed to add task: {str(e)}"}

    async def _execute_scheduler_list_tasks(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_list_tasks tool"""
        from app.scheduler.models import TaskStatus, TaskPriority

        try:
            # Parse filters
            status_filter = None
            if "status" in args:
                status_filter = TaskStatus(args["status"])

            priority_filter = None
            if "priority" in args:
                priority_filter = TaskPriority(args["priority"])

            limit = args.get("limit", 20)

            # Get tasks
            tasks = self.scheduler.list_tasks(
                status=status_filter, priority=priority_filter, limit=limit
            )

            # Compact index rows — no debug/session reads; use action='get' for detail
            def _summarise(task) -> Dict[str, Any]:
                config = task.config or {}
                goal = config.get("goal", "")
                result = task.result
                return {
                    "id": task.id,
                    "status": task.status.value,
                    "role_id": config.get("role_id"),
                    "goal": goal[:80] + ("…" if len(goal) > 80 else ""),
                    "created_at": task.created_at.isoformat(),
                    "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                    "pending_question": task.pending_question,
                    "success": result.success if result else None,
                    # When it will run next, and how often -- previously not visible through the API.
                    "schedule": task.schedule.isoformat() if getattr(task, "schedule", None) else None,
                    "cron_expression": task.cron_expression,
                }

            tasks_data = [_summarise(t) for t in tasks]
            return {
                "status": "success",
                "tasks": tasks_data,
                "total": len(tasks_data),
                "hint": "Use action='get', task_id='...' for full detail including result, metrics, and iteration log.",
            }

        except Exception as e:
            return {"status": "error", "message": f"Failed to list tasks: {str(e)}"}

    async def _execute_scheduler_runs(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Read the run ledger: recent runs, or a per-task summary with last success / last error."""
        from datetime import datetime as _dt, timedelta as _td
        from app.scheduler.run_ledger import RunLedger
        ledger = getattr(getattr(self, "scheduler", None), "_run_ledger", None) or RunLedger()
        try:
            if args.get("summary"):
                hours = int(args.get("hours", 168))
                return {"status": "success", "window_hours": hours,
                        "tasks": ledger.summary(_dt.now() - _td(hours=hours))}
            limit = int(args.get("limit", 20))
            runs = ledger.recent(args.get("task_id"), limit=limit)
            return {"status": "success", "count": len(runs), "runs": runs}
        except (ValueError, OSError) as e:
            return {"status": "error", "message": f"Could not read the run ledger: {e}"}

    async def _execute_scheduler_get_status(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_get_status tool"""
        try:
            status = self.scheduler.get_status()
            return {"status": "success", "scheduler": status}
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to get scheduler status: {str(e)}",
            }

    async def _execute_scheduler_get_task(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute scheduler_get_task tool"""
        try:
            task_id = args.get("task_id")
            task = self.scheduler.get_task(task_id)

            if not task:
                return {"status": "error", "message": f"Task {task_id} not found"}

            d = task.to_dict()

            # Trim noisy / null fields before returning.
            # Full config is available if needed — surface what matters for triage.
            def _trim(v, max_len=200):
                return v[:max_len] + "…" if isinstance(v, str) and len(v) > max_len else v

            cfg = dict(d.get("config") or {})
            # Truncate heavy text fields — conversation_text can be thousands of chars
            for key in ("goal", "conversation_text", "conversation_id", "system_prompt"):
                if key in cfg:
                    cfg[key] = _trim(cfg[key])
            # Drop null / empty values from config to reduce noise
            cfg = {k: v for k, v in cfg.items() if v is not None and v != "" and v != {} and v != []}

            result = d.get("result") or {}
            if result:
                # Trim long output fields in result
                for key in ("output", "final_answer", "error_message"):
                    if key in result:
                        result[key] = _trim(result.get(key) or "", 300)
                result = {k: v for k, v in result.items() if v is not None}

            # Compact response — highlight pending_question if present
            debug = self._build_task_debug_summary(task_id)
            compact = {
                "id": d["id"],
                "type": d["type"],
                "status": d["status"],
                "created_by": d.get("created_by"),
                "description": _trim(d.get("description") or "", 120),
                "config": cfg,
                "result": result or None,
                "debug": debug,
            }
            intent_preflight = ((result or {}).get("metrics") or {}).get("intent_preflight") if result else None
            if intent_preflight is not None:
                compact["intent_preflight"] = intent_preflight
            # Surface pending_question at the top level — easy to miss in config
            pq = d.get("pending_question") or cfg.get("pending_question")
            if pq:
                compact["pending_question"] = pq
            # Scheduling: when a (recurring) task will run next -- the API could not answer this before.
            if d.get("schedule"):
                compact["schedule"] = d["schedule"]
            if d.get("cron_expression"):
                compact["cron_expression"] = d["cron_expression"]
            for field in ("last_failed_at", "last_completed_at"):
                if d.get(field):
                    compact[field] = d[field]
            # Include timing only when task is not pending
            if d.get("started_at"):
                compact["started_at"] = d["started_at"]
            if d.get("completed_at"):
                compact["completed_at"] = d["completed_at"]
            # Only include non-null optional fields
            for field in ("last_error", "retry_count", "priority"):
                v = d.get(field)
                if v is not None and v not in (0, "normal"):
                    compact[field] = v

            return {"status": "success", "task": compact}

        except Exception as e:
            return {"status": "error", "message": f"Failed to get task: {str(e)}"}

    def _build_task_debug_summary(self, task_id: str) -> Dict[str, Any]:
        """
        Build a compact debug payload for dashboard/task list views.
        Includes session/report file paths, latest error fields, and recent messages.
        """
        import json
        from pathlib import Path
        from app.config.paths import get_memory_subpath

        def _trim(s: str, n: int = 220) -> str:
            if not isinstance(s, str):
                return s
            return s[:n] + ("…" if len(s) > n else "")

        session_path = Path(get_memory_subpath("task_sessions")) / f"{task_id}.json"
        report_path = Path(get_memory_subpath("task_reports")) / f"{task_id}.json"
        out: Dict[str, Any] = {
            "session_file": str(session_path),
            "report_file": str(report_path),
            "session_exists": session_path.exists(),
            "report_exists": report_path.exists(),
        }

        # Session-side debug context
        if session_path.exists():
            try:
                sess = json.loads(session_path.read_text(encoding="utf-8"))
                out["session_status"] = sess.get("status")
                if sess.get("error_message"):
                    out["session_error"] = _trim(sess.get("error_message", ""))
                msgs = sess.get("messages") or []
                # Keep last 3 lines only, focused on assistant/tool/user content.
                tail = []
                for m in msgs[-6:]:
                    role = m.get("role")
                    if role not in ("assistant", "tool", "user"):
                        continue
                    tail.append(
                        {
                            "role": role,
                            "iteration": m.get("iteration"),
                            "tool_name": m.get("tool_name"),
                            "content": _trim(m.get("content", "")),
                        }
                    )
                out["recent_messages"] = tail[-3:]
            except Exception as e:
                out["session_read_error"] = _trim(str(e))

        # Report-side debug context
        if report_path.exists():
            try:
                rep = json.loads(report_path.read_text(encoding="utf-8"))
                out["report_status"] = rep.get("status")
                out["report_summary"] = _trim(rep.get("summary", ""))
                fa = rep.get("final_answer") or {}
                raw = fa.get("raw_text") if isinstance(fa, dict) else rep.get("content")
                if raw:
                    out["final_answer_preview"] = _trim(raw)
            except Exception as e:
                out["report_read_error"] = _trim(str(e))

        return out

    async def _execute_scheduler_remove_task(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_remove_task tool"""
        try:
            task_id = args.get("task_id")
            success = self.scheduler.remove_task(task_id)

            if success:
                return {
                    "status": "success",
                    "message": f"Task {task_id} removed from scheduler",
                }
            else:
                return {"status": "error", "message": f"Task {task_id} not found"}

        except Exception as e:
            return {"status": "error", "message": f"Failed to remove task: {str(e)}"}

    async def _execute_scheduler_purge_tasks(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Bulk remove all tasks matching a given status"""
        try:
            target_status = args.get("status")
            exclude_ids = set(args.get("exclude_ids") or [])

            all_tasks = self.scheduler.list_tasks(limit=None)
            removed = []
            for task in all_tasks:
                if task.status.value == target_status and task.id not in exclude_ids:
                    self.scheduler.remove_task(task.id)
                    removed.append(task.id)

            return {
                "status": "success",
                "removed_count": len(removed),
                "removed_ids": removed,
                "message": f"Purged {len(removed)} {target_status} task(s)",
            }
        except Exception as e:
            return {"status": "error", "message": f"Failed to purge tasks: {str(e)}"}

    async def _execute_scheduler_cleanup(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Kill zombie tasks + remove stale failed tasks.

        Zombie: task stuck in 'running' status for longer than zombie_minutes.
        Stale failed: task in 'failed' status whose completed_at (or started_at) is
        older than failed_days.

        dry_run=True reports what would change without modifying anything.
        """
        from datetime import datetime, timedelta
        from app.scheduler.models import TaskStatus

        try:
            zombie_minutes = int(args.get("zombie_minutes") or 120)
            failed_days = int(args.get("failed_days") or 7)
            dry_run = bool(args.get("dry_run", False))

            now = datetime.now()
            zombie_cutoff = now - timedelta(minutes=zombie_minutes)
            failed_cutoff = now - timedelta(days=failed_days)

            all_tasks = self.scheduler.list_tasks(limit=None)

            zombies_killed = []
            failed_removed = []

            for task in all_tasks:
                # --- Zombie detection: running too long ---
                if task.status == TaskStatus.RUNNING:
                    started = task.started_at
                    if started and started < zombie_cutoff:
                        age_minutes = int((now - started).total_seconds() / 60)
                        if not dry_run:
                            err = (
                                f"Zombie: task was stuck in 'running' for {age_minutes}m "
                                f"(threshold: {zombie_minutes}m). Force-failed by cleanup."
                            )
                            if task.cron_expression:
                                # Cron tasks reschedule rather than staying FAILED permanently
                                from app.scheduler.triggers import CronTrigger
                                try:
                                    trigger = CronTrigger(task.cron_expression)
                                    next_run = trigger.get_next_run_time(after=now)
                                except Exception:
                                    next_run = None
                                task.last_error = err
                                task.last_failed_at = now
                                task.status = TaskStatus.PENDING
                                task.schedule = next_run
                                task.started_at = None
                                task.completed_at = None
                            else:
                                task.status = TaskStatus.FAILED
                                task.last_error = err
                                task.completed_at = now
                            self.scheduler.queue.update(task)
                        zombies_killed.append({
                            "id": task.id,
                            "role_id": (task.config or {}).get("role_id"),
                            "goal": ((task.config or {}).get("goal") or "")[:80],
                            "started_at": started.isoformat(),
                            "age_minutes": age_minutes,
                        })

                # --- Stale failed: old failed tasks ---
                elif task.status == TaskStatus.FAILED:
                    ts = task.completed_at or task.started_at or task.created_at
                    if ts and ts < failed_cutoff:
                        age_days = int((now - ts).total_seconds() / 86400)
                        if not dry_run:
                            self.scheduler.remove_task(task.id)
                        failed_removed.append({
                            "id": task.id,
                            "role_id": (task.config or {}).get("role_id"),
                            "goal": ((task.config or {}).get("goal") or "")[:80],
                            "age_days": age_days,
                        })

            verb = "Would kill" if dry_run else "Killed"
            verb2 = "Would remove" if dry_run else "Removed"
            return {
                "status": "success",
                "dry_run": dry_run,
                "zombies": {
                    "count": len(zombies_killed),
                    "threshold_minutes": zombie_minutes,
                    "message": f"{verb} {len(zombies_killed)} zombie task(s)",
                    "tasks": zombies_killed,
                },
                "stale_failed": {
                    "count": len(failed_removed),
                    "threshold_days": failed_days,
                    "message": f"{verb2} {len(failed_removed)} stale failed task(s)",
                    "tasks": failed_removed,
                },
            }

        except Exception as e:
            return {"status": "error", "message": f"Cleanup failed: {str(e)}"}

    # ========================================================================
    # Scheduler Daemon Control execution methods
    # ========================================================================

    async def _execute_scheduler_start_daemon(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_start_daemon tool"""
        try:
            success = self._start_scheduler_daemon()

            if success:
                return {
                    "status": "success",
                    "message": "Scheduler daemon started",
                    "running": self.scheduler.running,
                    "tick_count": self.scheduler.tick_count,
                    "thread_alive": self.scheduler_thread.is_alive()
                    if self.scheduler_thread
                    else False,
                }
            else:
                return {
                    "status": "error",
                    "message": "Scheduler daemon is already running",
                }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to start scheduler daemon: {str(e)}",
            }

    async def _execute_scheduler_stop_daemon(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_stop_daemon tool"""
        try:
            success = self._stop_scheduler_daemon()

            if success:
                return {
                    "status": "success",
                    "message": "Scheduler daemon stopped gracefully",
                    "running": self.scheduler.running,
                }
            else:
                return {
                    "status": "error",
                    "message": "Scheduler daemon was not running",
                }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to stop scheduler daemon: {str(e)}",
            }

    async def _execute_scheduler_restart_daemon(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_restart_daemon tool"""
        try:
            reload_modules = bool(args.get("reload_modules", True))
            success, reload_result = self._restart_scheduler_daemon(reload_modules=reload_modules)

            if success:
                return {
                    "status": "success",
                    "message": "Scheduler daemon restarted"
                    + (" (modules reloaded)" if reload_result.get("reloaded") else ""),
                    "running": self.scheduler.running,
                    "tick_count": self.scheduler.tick_count,
                    "thread_alive": self.scheduler_thread.is_alive()
                    if self.scheduler_thread
                    else False,
                    "modules_reloaded": reload_result.get("reloaded", []),
                    "reload_errors": reload_result.get("errors", []),
                }
            else:
                return {
                    "status": "error",
                    "message": "Failed to restart scheduler daemon",
                }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to restart scheduler daemon: {str(e)}",
            }

    async def _execute_scheduler_daemon_status(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_daemon_status tool"""
        try:
            thread_alive = (
                self.scheduler_thread.is_alive() if self.scheduler_thread else False
            )

            # Get scheduler statistics
            status = self.scheduler.get_status()

            return {
                "status": "success",
                "daemon": {
                    "running": self.scheduler.running,
                    "thread_alive": thread_alive,
                    "thread_name": self.scheduler_thread.name
                    if self.scheduler_thread
                    else None,
                },
                "scheduler": status,
                "message": f"Scheduler daemon is {'running' if thread_alive and self.scheduler.running else 'stopped'}",
            }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to get scheduler daemon status: {str(e)}",
            }

    async def _execute_scheduler_list_assistant_tools(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Return tools available for assignment to agentic tasks."""
        try:
            from app.scheduler.capability_registry import CapabilityRegistry

            category_filter = (args.get("category") or "").strip() or None
            registry = CapabilityRegistry()
            tools = registry.list_tools()
            rows = []
            for name, meta in tools.items():
                if category_filter and meta.get("category", "") != category_filter:
                    continue
                desc = meta.get("description", "")
                rows.append({
                    "name": name,
                    "description": desc[:100] + ("…" if len(desc) > 100 else ""),
                    "category": meta.get("category", ""),
                    "danger_level": meta.get("danger_level", "low"),
                    "requires_auth": meta.get("requires_auth", False),
                })
            return {
                "status": "success",
                "tools": rows,
                "count": len(rows),
                "hint": (
                    "Filter by category (e.g. category='exec') to narrow results. "
                    "Use config(action='capability_get', tool_name=...) for full tool spec."
                ),
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def _execute_list_tools(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Return tools from the catalog, optionally filtered by category."""
        try:
            from app.config.config_loader import load_layered_json_config
            from app.scheduler.capability_registry import CapabilityRegistry

            # Merge capability_catalog (system capabilities) with tool_catalog
            # (richer metadata + user custom tools). tool_catalog wins on conflict.
            cap_catalog = load_layered_json_config("config/capability_catalog.json")
            tool_catalog = load_layered_json_config("config/tool_catalog.json")
            catalog_entries = {**cap_catalog.get("tools", {}), **tool_catalog.get("tools", {})}
            categories_meta = {**cap_catalog.get("categories", {}), **tool_catalog.get("categories", {})}
            category_filter = args.get("category")

            registry = CapabilityRegistry()
            registry_tools = registry.list_tools()

            result = []
            # Tools from catalog (with category metadata)
            for name, cat_entry in catalog_entries.items():
                if not isinstance(cat_entry, dict):
                    continue
                category = cat_entry.get("category", "unknown")
                if category_filter and category != category_filter:
                    continue
                registry_meta = registry_tools.get(name, {})
                result.append({
                    "name": name,
                    "description": cat_entry.get("description") or registry_meta.get("description", ""),
                    "danger_level": cat_entry.get("danger_level", registry_meta.get("danger_level", "low")),
                    "category": category,
                    "requires_auth": cat_entry.get("requires_auth", registry_meta.get("requires_auth", False)),
                    "always_injected": cat_entry.get("always_injected", False),
                })
            # Tools in registry but not yet in catalog
            if not category_filter:
                cataloged = set(catalog_entries.keys())
                for name, meta in registry_tools.items():
                    if name not in cataloged:
                        result.append({
                            "name": name,
                            "description": meta.get("description", ""),
                            "danger_level": meta.get("danger_level", "low"),
                            "category": "unknown",
                            "requires_auth": meta.get("requires_auth", False),
                            "always_injected": False,
                        })
            return {
                "status": "success",
                "tools": result,
                "categories": categories_meta,
                "usage": (
                    "Roles declare capabilities by category or explicit name (e.g. [\"memory\", \"file\", \"curl_request\"]). "
                    "The scheduler translates those capabilities into concrete model-facing tool-call schemas at execution time. "
                    "Pass explicit tool names in task config.available_tools to override."
                ),
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ========================================================================
    # Dreaming Tool Executors
    # ========================================================================

    async def _execute_dreaming_process(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute dreaming_process tool"""
        try:
            conversation_id = args.get("conversation_id")
            conversation_text = args.get("conversation_text")
            quality_level = args.get("quality_level", "basic")
            metadata = args.get("metadata", {})

            # Store original text in metadata so upgrade_quality can re-process
            metadata["original_text"] = conversation_text

            # Initialize dreaming pipeline
            from app.dreaming.pipeline import DreamingPipeline
            from app.llm.llm_interface import LLMInterface

            llm = LLMInterface(
                config_file=self.config.get("llm_config_path", "config/llm_config.json")
            )

            pipeline = DreamingPipeline(
                llm_interface=llm, quality_level=quality_level, logger=self.logger
            )

            # Process conversation
            results = await pipeline.process_conversation(
                conversation_id=conversation_id,
                conversation_text=conversation_text,
                metadata=metadata,
            )

            if results.get("status") == "success":
                d_stage = results.get("stages", {}).get("D_archive", {})
                lifecycle = pipeline.get_archive_lifecycle(
                    conversation_id=conversation_id,
                    version=d_stage.get("version"),
                )
                return {
                    "status": "success",
                    "conversation_id": conversation_id,
                    "quality_level": quality_level,
                    "stages": results.get("stages", {}),
                    "version": d_stage.get("version"),
                    "lifecycle": lifecycle,
                    "message": f"Successfully processed conversation {conversation_id}",
                }
            else:
                return {
                    "status": "error",
                    "message": results.get("error", "Unknown error during processing"),
                }

        except Exception as e:
            return {
                "status": "error",
                "message": f"Dreaming processing failed: {str(e)}",
            }

    async def _execute_dreaming_list_archives(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute dreaming_list_archives tool"""
        try:
            from pathlib import Path
            from app.services.storage_factory import resolve_storage_backend
            from app.config.paths import get_memory_subpath

            limit = int(args.get("limit") or 20)
            offset = int(args.get("offset") or 0)

            storage = resolve_storage_backend(storage_path=Path(get_memory_subpath("dreams")))
            archives = storage.list_archives()
            total = len(archives)
            page = archives[offset: offset + limit]

            result = {
                "status": "success",
                "archives": page,
                "count": len(page),
                "total": total,
                "offset": offset,
            }
            if offset + limit < total:
                result["hint"] = f"More archives available. Pass offset={offset + limit} for next page."
            return result

        except Exception as e:
            return {"status": "error", "message": f"Failed to list archives: {str(e)}"}

    async def _execute_dreaming_get_archive(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute dreaming_get_archive tool"""
        try:
            conversation_id = args.get("conversation_id")
            version = args.get("version")
            max_units = int(args.get("max_units") or 20)
            offset = int(args.get("offset") or 0)

            from pathlib import Path
            from app.services.storage_factory import resolve_storage_backend
            from app.config.paths import get_memory_subpath

            storage = resolve_storage_backend(storage_path=Path(get_memory_subpath("dreams")))

            archive = storage.load_archive(
                conversation_id=conversation_id, version=version
            )

            if archive:
                manifest = storage.get_manifest(conversation_id=conversation_id)
                lifecycle = None
                if manifest:
                    av = version if version is not None else int(manifest.get("latest_version", 0))
                    lifecycle = manifest.get("versions", {}).get(str(av))
                    if lifecycle:
                        lifecycle = {"conversation_id": conversation_id, "version": av, **lifecycle}

                # Paginate knowledge units if archive contains them
                units = None
                total_units = None
                if isinstance(archive, dict):
                    raw_units = archive.get("knowledge_units") or archive.get("units") or []
                    if isinstance(raw_units, list) and raw_units:
                        total_units = len(raw_units)
                        units = raw_units[offset: offset + max_units]
                        archive = {k: v for k, v in archive.items()
                                   if k not in ("knowledge_units", "units")}
                        archive["knowledge_units"] = units

                result = {
                    "status": "success",
                    "archive": archive,
                    "lifecycle": lifecycle,
                    "latest_version": manifest.get("latest_version") if manifest else None,
                }
                if total_units is not None:
                    result["units_total"] = total_units
                    result["units_returned"] = len(units)
                    result["offset"] = offset
                    if offset + max_units < total_units:
                        result["hint"] = (
                            f"Archive has {total_units} units. "
                            f"Pass offset={offset + max_units} for next page."
                        )
                return result
            else:
                return {
                    "status": "error",
                    "message": f"Archive not found for conversation {conversation_id}",
                }

        except Exception as e:
            return {"status": "error", "message": f"Failed to get archive: {str(e)}"}

    async def _execute_dreaming_upgrade_quality(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute dreaming_upgrade_quality tool"""
        try:
            conversation_id = args.get("conversation_id")
            target_quality = args.get("target_quality")

            from app.dreaming.pipeline import DreamingPipeline
            from app.llm.llm_interface import LLMInterface

            llm = LLMInterface(
                config_file=self.config.get("llm_config_path", "config/llm_config.json")
            )

            pipeline = DreamingPipeline(
                llm_interface=llm,
                quality_level="basic",  # Will be upgraded
                logger=self.logger,
            )

            results = await pipeline.upgrade_quality(
                conversation_id=conversation_id, target_quality=target_quality
            )

            if results.get("status") == "success":
                d_stage = results.get("stages", {}).get("D_archive", {})
                lifecycle = pipeline.get_archive_lifecycle(
                    conversation_id=conversation_id,
                    version=d_stage.get("version"),
                )
                return {
                    "status": "success",
                    "conversation_id": conversation_id,
                    "upgraded_from": results.get("upgraded_from"),
                    "upgraded_to": results.get("upgraded_to"),
                    "stages": results.get("stages", {}),
                    "version": d_stage.get("version"),
                    "lifecycle": lifecycle,
                    "message": f"Successfully upgraded {conversation_id} to {target_quality}",
                }
            else:
                return {
                    "status": "error",
                    "message": results.get("error", "Unknown error during upgrade"),
                }

        except Exception as e:
            return {"status": "error", "message": f"Quality upgrade failed: {str(e)}"}

    # ========================================================================
    # Task Session Tools
    # ========================================================================

    async def _execute_task_session_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute task_session_read tool"""
        try:
            from app.scheduler.session_storage import SessionStorage

            task_id = args.get("task_id")
            include_metadata = args.get("include_metadata", False)
            # Found live 2026-10-03: Paul's own task_session_read call on another
            # task's session returned 328,623 chars -- choked his own context and
            # contributed to a 1800s timeout with zero checkpointed progress. These
            # two params were never size-ceilinged (nor exposed in the published
            # schema, so a model could only reach a huge value by guessing), and
            # `x = int(args.get(k) or default)` silently coerces an explicit 0 back
            # to the default rather than honoring "no limit" as the tool's own hint
            # text claims -- neither bug alone explains a value *larger* than
            # default, but together they show these params were never actually
            # safe to tune. Hard-cap both regardless of what's requested.
            _MAX_LAST_N = 30
            _MAX_CONTENT_CHARS = 2000
            last_n_raw = args.get("last_n")
            last_n = _MAX_LAST_N if last_n_raw is None else min(int(last_n_raw) or _MAX_LAST_N, _MAX_LAST_N)
            if last_n <= 0:
                last_n = _MAX_LAST_N
            max_chars_raw = args.get("max_content_chars")
            max_content_chars = (
                _MAX_CONTENT_CHARS if max_chars_raw is None
                else min(int(max_chars_raw) or _MAX_CONTENT_CHARS, _MAX_CONTENT_CHARS)
            )
            if max_content_chars <= 0:
                max_content_chars = _MAX_CONTENT_CHARS

            storage = SessionStorage()
            session = storage.load_session(task_id)

            if session is None:
                return {
                    "status": "error",
                    "message": f"No session found for task '{task_id}'",
                }

            all_messages = session.messages
            total_messages = len(all_messages)
            windowed = all_messages[-last_n:] if last_n and len(all_messages) > last_n else all_messages

            messages = []
            for msg in windowed:
                content = msg.content or ""
                truncated = False
                if isinstance(content, str) and len(content) > max_content_chars:
                    content = content[:max_content_chars] + "…"
                    truncated = True
                entry = {
                    "role": msg.role,
                    "content": content,
                    "timestamp": msg.timestamp,
                    "iteration": msg.iteration,
                }
                if truncated:
                    entry["content_truncated"] = True
                if msg.tool_call_id:
                    entry["tool_call_id"] = msg.tool_call_id
                if msg.tool_name:
                    entry["tool_name"] = msg.tool_name
                if include_metadata and msg.metadata:
                    entry["metadata"] = msg.metadata
                messages.append(entry)

            result = {
                "status": "success",
                "task_id": session.task_id,
                "session_status": session.status,
                "started_at": session.started_at,
                "completed_at": session.completed_at,
                "final_answer": session.final_answer,
                "error_message": session.error_message,
                "message_count": total_messages,
                "messages_returned": len(messages),
                "messages": messages,
                "metadata": session.metadata,
            }
            if total_messages > last_n:
                result["hint"] = (
                    f"Showing last {last_n} of {total_messages} messages "
                    f"(content capped at {max_content_chars} chars each). "
                    f"last_n and max_content_chars are hard-capped at {_MAX_LAST_N}/"
                    f"{_MAX_CONTENT_CHARS} regardless of what's requested -- there is "
                    f"no 'read everything' option; use final_answer for the outcome "
                    f"or read specific messages by iteration if you need more detail."
                )
            return result

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to read task session: {str(e)}",
            }

    # ------------------------------------------------------------------
    # Sandbox session tools — create / prune / list / attach / kill
    # ------------------------------------------------------------------

    async def _execute_sandbox_create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Create or resume a named persistent sandbox."""
        name = args.get("name", "").strip()
        if not name:
            return {"status": "error", "message": "name is required"}
        try:
            import uuid
            from app.scheduler.sandbox.manager import SandboxManager
            mgr = SandboxManager.load()
            task_id = f"named-{name}-{uuid.uuid4().hex[:8]}"
            handle = await mgr.acquire_by_name(
                name=name,
                task_id=task_id,
                git_url=args.get("git_url"),
                working_dir=args.get("working_dir"),
                backend_override=args.get("backend"),
            )
            return {
                "status": "success",
                "name": handle.name,
                "task_id": handle.task_id,
                "sandbox_id": handle.sandbox_id,
                "backend": handle.backend,
                "state": handle.state,
                "working_dir": handle.working_dir,
                "url": handle.url,
                "hint": f"Pass sandbox_name='{name}' in task config to reuse this sandbox.",
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def _execute_sandbox_prune_stale(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Remove stale anonymous sandbox handles from the session store."""
        try:
            from app.scheduler.sandbox.manager import SandboxManager
            mgr = SandboxManager.load()
            max_age = float(args.get("max_age_hours", 48))
            pruned = mgr.prune_stale(max_age_hours=max_age)
            return {
                "status": "success",
                "pruned_count": len(pruned),
                "pruned": pruned,
                "message": (
                    f"Pruned {len(pruned)} stale anonymous handle(s)."
                    if pruned else "No stale handles found."
                ),
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def _execute_sandbox_list_sessions(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List live/paused sandbox handles from the session registry."""
        try:
            from app.scheduler.sandbox import list_handles

            backend = args.get("backend")
            state_filter = args.get("state")

            handles = list_handles(backend=backend)
            if state_filter:
                handles = [h for h in handles if h.state == state_filter]

            sessions = []
            for h in handles:
                sessions.append({
                    **h.to_dict(),
                    "log_path_exists": __import__("os").path.exists(h.log_path) if h.log_path else False,
                })

            return {
                "status": "success",
                "count": len(sessions),
                "sessions": sessions,
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_list_sessions failed: {e}"}

    async def _execute_sandbox_attach_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Re-attach to a paused sandbox session.

        Resumes the backend (cube or host), probes OpenCode /api/health, and
        returns the URL plus log tail so the user can talk to the session
        directly (debug, inspect history, continue the conversation).
        """
        try:
            from app.scheduler.sandbox import (
                SandboxRegistry, load_handle,
            )

            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "task_id is required"}

            log_tail_lines = int(args.get("log_tail_lines", 50))

            handle = load_handle(task_id)
            if handle is None:
                return {
                    "status": "error",
                    "message": f"No persisted sandbox handle for task_id={task_id!r}. "
                               "The session may have been killed or never paused.",
                }

            backend = SandboxRegistry.create(handle.backend, config={})
            # Resume if paused
            if handle.state == "paused":
                handle = backend.resume(handle)

            # Probe health
            health = backend.health_check(handle)

            # Read log tail
            log_tail = []
            if handle.log_path and __import__("os").path.exists(handle.log_path):
                try:
                    with open(handle.log_path, "r", encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                    log_tail = [l.rstrip("\n") for l in lines[-log_tail_lines:]]
                except Exception as e:
                    log_tail = [f"(failed to read log: {e})"]

            return {
                "status": "success",
                "task_id": task_id,
                "backend": handle.backend,
                "sandbox_id": handle.sandbox_id,
                "opencode_url": handle.url,
                "handle_state": handle.state,
                "health": health,
                "log_tail": log_tail,
                "log_path": handle.log_path,
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_attach_session failed: {e}"}

    async def _execute_sandbox_kill_session(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Tear down a sandbox session."""
        try:
            from app.scheduler.sandbox import (
                SandboxRegistry, load_handle,
            )

            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "task_id is required"}

            handle = load_handle(task_id)
            if handle is None:
                return {"status": "error", "message": f"No sandbox handle for task_id={task_id!r}"}

            backend = SandboxRegistry.create(handle.backend, config={})
            backend.kill(handle)
            return {
                "status": "success",
                "task_id": task_id,
                "backend": handle.backend,
                "sandbox_id": handle.sandbox_id,
                "message": "Sandbox killed and removed from registry.",
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_kill_session failed: {e}"}

    async def _execute_sandbox_kill_by_id(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Kill a sandbox by its backend sandbox_id, even when the task_id
        has been forgotten or the handle is missing from sandbox_sessions.json.

        This is the recovery path for stranded CubeMaster microVMs (the
        "5 orphaned sandboxes" problem). Strategy:
          1. If the sandbox_id is in the persisted store, route through
             the regular backend.kill() — clean shutdown.
          2. Otherwise, for the cube backend, call CubeSandboxClient.kill_by_id()
             which uses e2b SDK's Sandbox.connect(sandbox_id).kill() against
             CubeMaster directly. For host backend, the orphan is unrecoverable
             (the PID is gone) — we report it as already-gone.
        """
        try:
            from app.scheduler.sandbox import (
                find_by_sandbox_id, SandboxRegistry,
            )
            from app.scheduler.sandbox.cubesandbox_client import CubeSandboxClient

            sandbox_id = (args.get("sandbox_id") or "").strip()
            if not sandbox_id:
                return {"status": "error", "message": "sandbox_id is required"}

            # Path 1: handle is in our registry — clean shutdown.
            handle = find_by_sandbox_id(sandbox_id)
            if handle is not None:
                backend = SandboxRegistry.create(handle.backend, config={})
                backend.kill(handle)
                return {
                    "status": "success",
                    "sandbox_id": sandbox_id,
                    "task_id": handle.task_id,
                    "backend": handle.backend,
                    "path": "registry",
                    "message": "Sandbox killed via persisted handle.",
                }

            # Path 2: orphan — try cube backend force-kill via e2b SDK.
            result = CubeSandboxClient.kill_by_id(sandbox_id)
            if result.get("killed"):
                return {
                    "status": "success",
                    "sandbox_id": sandbox_id,
                    "task_id": None,
                    "backend": "cube",
                    "path": "orphan_force_kill",
                    "message": "Orphaned CubeSandbox killed via e2b Sandbox.connect().kill()",
                }
            return {
                "status": "error",
                "sandbox_id": sandbox_id,
                "task_id": None,
                "backend": "cube",
                "path": "orphan_force_kill",
                "message": f"Orphan kill failed: {result.get('error')}",
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_kill_by_id failed: {e}"}

    async def _execute_sandbox_purge_orphans(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Reconcile CubeMaster-resident microVMs against MoJo's persisted store.

        Lists every sandbox CubeMaster currently has, then identifies the
        orphans (those with no entry in ``~/.memory/sandbox_sessions.json``),
        and optionally force-kills them. This is the daily-cleanup entry
        point — run it once a day to prevent resource leaks from past
        sandbox-creation bugs.

        Args:
          dry_run: bool (default True) — if True, return orphans without killing
          auto_kill: bool (default False) — if True, kill orphans after listing
          only_cube: bool (default True) — only check cube backend (host is PID-based)
        """
        try:
            from app.scheduler.sandbox import list_orphan_sandbox_ids
            from app.scheduler.sandbox.cubesandbox_client import CubeSandboxClient

            dry_run = bool(args.get("dry_run", True))
            auto_kill = bool(args.get("auto_kill", False))
            only_cube = bool(args.get("only_cube", True))

            if not only_cube:
                return {
                    "status": "error",
                    "message": "Only the cube backend supports orphan reconciliation.",
                }

            cubes = CubeSandboxClient.list_cubemaster_sandboxes()
            all_ids = [
                c.get("sandbox_id") for c in cubes if c.get("sandbox_id")
            ]
            orphans = list_orphan_sandbox_ids(all_ids)

            orphan_details = []
            for c in cubes:
                sid = c.get("sandbox_id")
                if sid in orphans:
                    orphan_details.append({
                        "sandbox_id": sid,
                        "host_ip": c.get("host_ip"),
                        "sandbox_ip": c.get("sandbox_ip"),
                        "create_at": c.get("create_at"),
                        "containers": c.get("containers", []),
                    })

            killed = []
            kill_errors = []
            if auto_kill and not dry_run:
                for orphan in orphan_details:
                    result = CubeSandboxClient.kill_by_id(orphan["sandbox_id"])
                    if result.get("killed"):
                        killed.append(orphan["sandbox_id"])
                    else:
                        kill_errors.append({
                            "sandbox_id": orphan["sandbox_id"],
                            "error": result.get("error"),
                        })

            return {
                "status": "success",
                "cubes_total": len(cubes),
                "orphans_found": len(orphan_details),
                "orphans": orphan_details,
                "killed": killed,
                "kill_errors": kill_errors,
                "dry_run": dry_run,
                "auto_kill": auto_kill,
                "message": (
                    f"Found {len(orphan_details)} orphaned cube microVMs. "
                    f"{'Killed' if auto_kill and not dry_run else 'Dry-run'}: "
                    f"{len(killed)}/{len(orphan_details)}"
                ),
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_purge_orphans failed: {e}"}

    async def _execute_sandbox_find_by_id(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Look up a persisted sandbox handle by its backend sandbox_id.

        Returns task_id, role_id, parent_task_id, environment — enough to
        identify the owner before issuing sandbox_kill_by_id. Returns
        ``found=False`` if the sandbox_id is unknown to MoJo (i.e. it is
        an orphan, and the user should use sandbox_purge_orphans or
        sandbox_kill_by_id to clean it up).
        """
        try:
            from app.scheduler.sandbox import find_by_sandbox_id

            sandbox_id = (args.get("sandbox_id") or "").strip()
            if not sandbox_id:
                return {"status": "error", "message": "sandbox_id is required"}

            handle = find_by_sandbox_id(sandbox_id)
            if handle is None:
                return {
                    "status": "success",
                    "found": False,
                    "sandbox_id": sandbox_id,
                    "message": "No persisted handle — sandbox is likely orphaned.",
                }
            return {
                "status": "success",
                "found": True,
                "sandbox_id": sandbox_id,
                "handle": handle.to_dict(),
            }
        except Exception as e:
            return {"status": "error", "message": f"sandbox_find_by_id failed: {e}"}

    async def _execute_task_report_read(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute task_report_read tool"""
        try:
            import json
            from pathlib import Path
            from app.config.paths import get_memory_subpath

            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "task_id is required"}

            report_path = Path(get_memory_subpath("task_reports")) / f"{task_id}.json"
            if not report_path.exists():
                return {
                    "status": "error",
                    "message": f"No report found for task '{task_id}'",
                }

            report = json.loads(report_path.read_text(encoding="utf-8"))
            return {
                "status": "success",
                "task_id": task_id,
                "report": report,
            }
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to read task report: {str(e)}",
            }

    async def _execute_scheduler_resume_task(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute scheduler_resume_task tool"""
        try:
            from app.scheduler.models import Task, TaskType, TaskPriority, TaskResources
            from app.scheduler.session_storage import SessionStorage

            task_id = args.get("task_id")
            max_additional = args.get("max_additional_iterations", 10)

            # Validate original task exists and is agentic
            original_task = self.scheduler.get_task(task_id)
            if original_task is None:
                return {"status": "error", "message": f"Task '{task_id}' not found"}

            if original_task.type != TaskType.INTERNAL_ASSIGNMENT:
                return {
                    "status": "error",
                    "message": f"Task '{task_id}' is not an internal_assignment task (type: {original_task.type.value})",
                }

            if original_task.status.value not in ("failed", "completed"):
                # Also check session status for timed_out
                storage = SessionStorage()
                session = storage.load_session(task_id)
                if session is None or session.status not in ("failed", "timed_out"):
                    return {
                        "status": "error",
                        "message": f"Task '{task_id}' is not in a resumable state (status: {original_task.status.value})",
                    }

            # Verify session exists
            storage = SessionStorage()
            session = storage.load_session(task_id)
            if session is None:
                return {
                    "status": "error",
                    "message": f"No session found for task '{task_id}'",
                }

            # Create resume task
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            resume_task_id = f"{task_id}_resume_{timestamp}"

            original_config = original_task.config.copy()
            original_config["resume_from_task_id"] = task_id
            original_config["max_iterations"] = max_additional

            resume_task = Task(
                id=resume_task_id,
                type=TaskType.INTERNAL_ASSIGNMENT,
                priority=original_task.priority,
                config=original_config,
                resources=original_task.resources,
                description=f"Resume of {task_id}",
                created_by="user",
            )

            success = self.scheduler.add_task(resume_task)
            if success:
                return {
                    "status": "success",
                    "message": f"Resume task '{resume_task_id}' created",
                    "resume_task_id": resume_task_id,
                    "original_task_id": task_id,
                    "max_iterations": max_additional,
                }
            else:
                return {"status": "error", "message": f"Failed to create resume task"}

        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to resume task: {str(e)}",
            }

    async def _execute_reply_to_task(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute reply_to_task tool — resume a WAITING_FOR_INPUT task with the user's answer."""
        task_id = args.get("task_id", "").strip()
        reply = args.get("reply", "").strip()
        if not task_id:
            return {"status": "error", "message": "task_id is required"}
        if not reply:
            return {"status": "error", "message": "reply is required"}

        if not self.scheduler:
            return {"status": "error", "message": "Scheduler not available"}

        result = self.scheduler.resume_task_with_reply(task_id, reply)
        if result.get("success"):
            return {
                "status": "success",
                "message": f"Task '{task_id}' resumed — agent will continue with your reply",
                "task_id": task_id,
            }
        return {"status": "error", "message": result.get("error", "Unknown error")}

    # ========================================================================
    # Resource Pool Tools
    # ========================================================================

    def _get_resource_manager(self):
        """Get the ResourceManager from the scheduler's executor, lazy-initializing if needed."""
        return self.scheduler.executor._get_resource_manager()

    async def _execute_get_recent_events(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Return recent events from the persistent event log."""
        since = args.get("since_timestamp")
        types = args.get("types")
        limit = min(int(args.get("limit", 50)), 500)
        include_data = bool(args.get("include_data", False))

        events = self._event_log.get_recent(
            since=since,
            types=types,
            limit=limit,
            include_data=include_data,
        )
        return {
            "status": "success",
            "count": len(events),
            "events": events,
            "latest_timestamp": events[-1]["timestamp"] if events else None,
        }

    async def _execute_get_attention_summary(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Return a grouped attention summary bucketed by urgency level.

        Reads events from the persistent event log filtered by hitl_level,
        groups them into blocking / alerts / digest buckets, and returns
        a token-compact representation the MCP client LLM can act on.
        """
        from datetime import datetime, timedelta

        since = args.get("since")
        min_level = int(args.get("min_level", 1))

        # Default window: last 24 hours
        if not since:
            since = (datetime.now() - timedelta(hours=24)).isoformat()

        # Pull all events with data (needed for task_id in blocking items)
        all_events = self._event_log.get_recent(
            since=since,
            limit=500,
            include_data=True,
        )

        blocking = []   # level 4-5
        alerts = []     # level 3
        digest = []     # level 1-2
        noise_count = 0

        for e in all_events:
            level = e.get("hitl_level", 0)
            if level == 0:
                noise_count += 1
                continue
            if level < min_level:
                continue

            event_type = e.get("event_type", "")
            data = e.get("data") or {}
            blurb = e.get("title") or event_type

            # Determine source label
            source = data.get("created_by") or data.get("agent_id") or (
                "scheduler" if "task" in event_type else "system"
            )

            item: Dict[str, Any] = {
                "id": e.get("id"),
                "level": level,
                "from": source,
                "blurb": blurb,
                "created_at": e.get("timestamp"),
            }

            # blocking is exclusively for tasks actively waiting for user input RIGHT NOW.
            # All other high-level events go to alerts regardless of hitl_level.
            if event_type == "task_waiting_for_input":
                task_id = data.get("task_id")
                if task_id:
                    try:
                        from app.scheduler.models import TaskStatus
                        task = self.scheduler.get_task(task_id)
                        if task is None or task.status != TaskStatus.WAITING_FOR_INPUT:
                            continue  # task resolved or removed — drop stale blocking item
                    except Exception:
                        continue  # can't verify status → assume resolved, drop it
                    item["reply_with"] = "reply_to_task"
                    item["task_id"] = task_id
                else:
                    continue  # no task_id → can't verify, drop it
                question = data.get("question") or data.get("pending_question")
                if question:
                    item["blurb"] = f"Waiting: {question}"
                if level >= 4:
                    blocking.append(item)
                else:
                    alerts.append(item)
            elif level >= 4:
                # Non-waiting events at blocking level → demote to alerts
                # (they are noteworthy but don't require user action to unblock anyone)
                alerts.append(item)
            elif level == 3:
                alerts.append(item)
            else:
                digest.append(item)

        # Deduplicate blocking by task_id — keep only the latest event per waiting task
        seen_task_ids: set = set()
        deduped_blocking = []
        for item in reversed(blocking):  # newest first
            tid = item.get("task_id")
            if tid and tid in seen_task_ids:
                continue
            if tid:
                seen_task_ids.add(tid)
            deduped_blocking.append(item)
        blocking = list(reversed(deduped_blocking))  # restore chronological order

        # Cap digest at 10 items (keep newest)
        digest = digest[-10:]

        # Cursor = latest event timestamp in the returned set
        all_returned = blocking + alerts + digest
        cursor = max(
            (e["created_at"] for e in all_returned if e.get("created_at")),
            default=since,
        )

        return {
            "status": "success",
            "blocking": blocking,
            "alerts": alerts,
            "digest": digest,
            "digest_count": len(digest),
            "noise_count": noise_count,
            "cursor": cursor,
        }

    async def _execute_config_doctor(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run the config doctor and return a structured validation report."""
        import asyncio
        try:
            from app.config.doctor import ConfigDoctor
            doctor = ConfigDoctor()

            # Run in executor so blocking I/O (URL probes) doesn't stall the event loop
            loop = asyncio.get_event_loop()
            report = await loop.run_in_executor(None, doctor.run_all_checks)
            data = report.to_dict()
            data["status_label"] = {
                "pass": "All checks passed",
                "warn": "Warnings found — some features may be degraded",
                "error": "Errors found — tasks will likely fail at runtime",
            }.get(data["status"], data["status"])
            return data
        except Exception as e:
            return {"status": "error", "message": f"Config doctor failed: {e}"}

    async def _execute_config_doctor_context_probe(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run the external context discovery capability script via ConfigDoctor."""
        import asyncio
        try:
            from app.config.doctor import ConfigDoctor
            doctor = ConfigDoctor()
            resource_id = args.get("resource_id")
            all_enabled_local = bool(args.get("all_enabled_local", False))
            ladder = args.get("ladder")
            connect_timeout = int(args.get("connect_timeout", 10))
            read_timeout = int(args.get("read_timeout", 120))

            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None,
                lambda: doctor.run_context_probe(
                    resource_id=resource_id,
                    all_enabled_local=all_enabled_local,
                    ladder=ladder,
                    connect_timeout=connect_timeout,
                    read_timeout=read_timeout,
                ),
            )
            return result
        except Exception as e:
            return {"status": "error", "message": f"Context probe failed: {e}"}

    async def _execute_config_healer(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Suggest (and optionally apply) config improvements driven by runtime data.

        action="doctor_improve"  — analyse and return suggestions without applying
        action="doctor_apply"    — apply auto_apply=True suggestions, return what changed
                                   pass auto_only=False to apply all suggestions
        """
        import asyncio
        action = args.get("action", "doctor_improve")
        auto_only = args.get("auto_only", True)

        try:
            from app.config.doctor import ConfigHealer
            healer = ConfigHealer()

            loop = asyncio.get_event_loop()

            if action == "doctor_improve":
                report = await loop.run_in_executor(None, healer.suggest_improvements)
                data = report.to_dict()
                data["summary_text"] = report.summary()
                return data

            elif action == "doctor_apply":
                def _run():
                    imp_report = healer.suggest_improvements()
                    messages = healer.apply_improvements(imp_report, auto_only=bool(auto_only))
                    return imp_report, messages

                imp_report, messages = await loop.run_in_executor(None, _run)
                data = imp_report.to_dict()
                data["applied_messages"] = messages
                data["summary_text"] = imp_report.summary()
                return data

            elif action == "preflight":
                from app.setup.preflight import PreflightChecker
                checker = PreflightChecker()
                items = checker.check_all()
                summary = checker.summary(items)
                return {
                    "status": "success",
                    "summary": summary,
                    "items": [
                        {
                            "name": i.name,
                            "source": i.source,
                            "status": i.status,
                            "detail": i.detail,
                            "hint": i.hint,
                            "manual": i.manual,
                        }
                        for i in items
                    ],
                }

            else:
                return {"status": "error", "message": f"Unknown action '{action}'"}

        except Exception as e:
            return {"status": "error", "message": f"Config healer failed: {e}"}

    # --- Eval actions (doctor_eval_run, doctor_eval_history, doctor_eval_summary, doctor_health) ---

    async def _execute_doctor_eval_run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run an eval suite or scenario against a resource.

        Args:
            resource_id: required — ID of the LLM resource to test
            suite: optional — suite ID (e.g. "qualification_fast")
            scenario_id: optional — individual scenario ID
            repeats: optional — number of times to repeat (default 1)
            tool_schema_mode: optional — "full" | "lean" | "either"
            integration_checks: optional — list of backend checks to include
            store_result: optional — persist to eval_log.jsonl (default true)
        """
        resource_id = str(args.get("resource_id", "")).strip()
        suite_id = (args.get("suite") or "").strip() or None
        scenario_id = (args.get("scenario_id") or "").strip() or None
        repeats = int(args.get("repeats", 1))
        tool_schema_mode = (args.get("tool_schema_mode") or "").strip() or None
        integration_checks = args.get("integration_checks")
        store_result = args.get("store_result", True)

        if not resource_id:
            return {"status": "error", "message": "resource_id is required"}
        if not suite_id and not scenario_id:
            return {"status": "error", "message": "Exactly one of suite or scenario_id is required"}

        try:
            from app.scheduler.evals.runner import EvalRunner
            from app.scheduler.evals.scenarios import get_scenario
            from app.scheduler.evals.suites import get_suite
            from app.scheduler.resource_pool import get_shared_resource_manager

            rm = get_shared_resource_manager()
            resource = rm._resources.get(resource_id)
            if resource is None:
                return {"status": "error", "message": f"Resource '{resource_id}' not found"}

            runner = EvalRunner()

            if scenario_id:
                scenario = get_scenario(scenario_id)
                records = []
                for _ in range(repeats):
                    record = await runner.run_scenario(
                        resource=resource,
                        scenario=scenario,
                        resource_id=resource_id,
                        store_result=store_result,
                    )
                    records.append(record)
            else:
                suite = get_suite(suite_id)
                # Copy the list to avoid mutating the shared suite definition
                scenario_ids = list(suite.default_scenarios)

                # Add integration scenarios if requested
                # Match against task_family or requires_backends (not raw tags)
                if integration_checks:
                    from app.scheduler.evals.scenarios import ALL_SCENARIOS
                    checks_set = set(integration_checks)
                    for sid, s in ALL_SCENARIOS.items():
                        if (
                            s.task_family in checks_set
                            or checks_set.intersection(getattr(s, "requires_backends", None) or [])
                        ) and sid not in scenario_ids:
                            scenario_ids.append(sid)

                records = await runner.run_suite(
                    resource=resource,
                    scenario_ids=scenario_ids,
                    resource_id=resource_id,
                    repeats=repeats,
                    tool_schema_mode=tool_schema_mode,
                    store_result=store_result,
                )

            # Build response
            results = []
            for r in records:
                results.append({
                    "scenario_id": r.scenario_id,
                    "success": r.success,
                    "duration_seconds": round(r.duration_seconds, 2),
                    "iterations_used": r.iterations_used,
                    "checks": r.checks,
                    "error": r.error,
                })

            total = len(results)
            passed = sum(1 for r in results if r["success"])

            return {
                "status": "success",
                "resource_id": resource_id,
                "model": resource.model,
                "suite": suite_id,
                "total_scenarios": total,
                "passed": passed,
                "failed": total - passed,
                "results": results,
            }

        except Exception as e:
            return {"status": "error", "message": f"Eval run failed: {e}"}

    async def _execute_config_doctor_mcp_surface(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Report full-vs-lean tool payload sizes and behavioral notes."""
        try:
            sizes = self.get_tools_lean_json_size()
            return {
                "status": "success",
                "summary": {
                    "full_bytes": sizes["full_bytes"],
                    "lean_bytes": sizes["lean_bytes"],
                    "reduction_pct": sizes["reduction_pct"],
                    "per_tool": sizes["per_tool"],
                    "per_tool_lean": sizes["per_tool_lean"],
                },
                "behavior": {
                    "prompt_difference": (
                        "tool_schema_mode='lean' strips description and default fields from each "
                        "tool definition before it is sent to the model. This is not the agentic "
                        "system prompt — it only affects the tool JSON payload size."
                    ),
                },
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}


    async def _execute_config_doctor_smoke_history(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Backward-compatible wrapper for legacy smoke-history action."""
        try:
            rm = self._get_resource_manager()
            resource_id = (args.get("resource_id") or "").strip() or None
            limit = int(args.get("limit") or 20)
            limit = max(1, min(limit, 200))
            rows = rm.get_agentic_smoke_history(resource_id=resource_id, limit=limit)
            return {
                "status": "success",
                "resource_id": resource_id,
                "count": len(rows),
                "items": rows,
            }
        except Exception as e:
            return {"status": "error", "message": f"doctor_smoke_history failed: {e}"}

    async def _execute_config_doctor_mcp_surface_eval(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Backward-compatible wrapper for legacy full-vs-lean compare action."""
        try:
            resource_id = (args.get("resource_id") or "").strip()
            if not resource_id:
                return {"status": "error", "message": "resource_id is required"}
            profile = (args.get("profile") or "fast_gate").strip() or "fast_gate"
            repeats = max(1, min(int(args.get("repeats") or 1), 10))
            integration_checks = args.get("integration_checks") or None
            from app.scheduler.agentic_smoke_test import AgenticSmokeTest
            tester = AgenticSmokeTest()
            result = await tester.compare_tool_schema_modes(
                resource_id=resource_id,
                profile=profile,
                integration_checks=integration_checks,
                repeats=repeats,
            )
            result["status"] = "success"
            return result
        except Exception as e:
            return {"status": "error", "message": f"doctor_mcp_surface_eval failed: {e}"}

    async def _execute_doctor_eval_history(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Query evaluation history from eval_log.jsonl.

        Args:
            resource_id: optional — filter by resource
            suite: optional — filter by suite
            scenario_id: optional — filter by scenario
            category: optional — filter by category (health/qualification/characterization)
            limit: optional — max records (default 50)
        """
        resource_id = (args.get("resource_id") or "").strip() or None
        suite = (args.get("suite") or "").strip() or None
        scenario_id = (args.get("scenario_id") or "").strip() or None
        category = (args.get("category") or "").strip() or None
        limit = int(args.get("limit", 50))

        try:
            from app.scheduler.evals.store import EvalStore
            store = EvalStore()
            records = store.query(
                resource_id=resource_id,
                suite=suite,
                scenario_id=scenario_id,
                category=category,
                limit=limit,
            )

            results = [r.to_dict() for r in records]
            return {
                "status": "success",
                "count": len(results),
                "records": results,
            }

        except Exception as e:
            return {"status": "error", "message": f"Eval history failed: {e}"}

    async def _execute_doctor_eval_summary(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Return aggregated capability summary for a resource.

        Args:
            resource_id: required — resource to summarize
            window_days: optional — lookback window (default 30)
        """
        resource_id = str(args.get("resource_id", "")).strip()
        window_days = int(args.get("window_days", 30))

        if not resource_id:
            return {"status": "error", "message": "resource_id is required"}

        try:
            from app.scheduler.evals.store import EvalStore
            store = EvalStore()

            # Try cached summary first
            summary = store.load_summary(resource_id)

            # Recompute if stale or missing
            if summary is None or summary.total_evals == 0:
                summary = store.compute_summary(resource_id, window_days=window_days)
                store.save_summary(summary)

            return {
                "status": "success",
                "summary": summary.to_dict(),
            }

        except Exception as e:
            return {"status": "error", "message": f"Eval summary failed: {e}"}

    async def _execute_doctor_health(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """System health check — config validity, endpoint reachability, backend status.

        No required params. Returns a structured health report.
        """
        report = {
            "status": "success",
            "checks": [],
        }

        # 1. Config validity
        try:
            from app.scheduler.resource_pool import get_shared_resource_manager
            rm = get_shared_resource_manager()
            resources = rm._resources
            enabled = [r for r in resources.values() if r.enabled]
            report["checks"].append({
                "name": "config_valid",
                "status": "pass",
                "message": f"{len(resources)} resources loaded, {len(enabled)} enabled",
            })
        except Exception as e:
            report["checks"].append({
                "name": "config_valid",
                "status": "fail",
                "message": str(e),
            })

        # 2. Endpoint reachability (probe local server)
        try:
            import requests
            from app.scheduler.resource_pool import get_shared_resource_manager
            rm = get_shared_resource_manager()
            local_resources = [
                r for r in rm._resources.values()
                if r.enabled and r.base_url and "localhost" in r.base_url
            ]
            if local_resources:
                r = local_resources[0]
                headers = {"Authorization": f"Bearer {r.api_key}"} if r.api_key else {}
                base = r.base_url.rstrip("/")
                resp = requests.get(f"{base}/models", headers=headers, timeout=5)
                if resp.status_code == 200:
                    models = resp.json().get("data", [])
                    report["checks"].append({
                        "name": "endpoint_reachable",
                        "status": "pass",
                        "message": f"{r.base_url} — {len(models)} models loaded",
                    })
                else:
                    report["checks"].append({
                        "name": "endpoint_reachable",
                        "status": "fail",
                        "message": f"{r.base_url} returned {resp.status_code}",
                    })
            else:
                report["checks"].append({
                    "name": "endpoint_reachable",
                    "status": "skip",
                    "message": "No local endpoints configured",
                })
        except Exception as e:
            report["checks"].append({
                "name": "endpoint_reachable",
                "status": "fail",
                "message": str(e),
            })

        # 3. Eval freshness
        try:
            from app.scheduler.evals.store import EvalStore
            store = EvalStore()
            from datetime import datetime, timedelta
            summaries = store.list_summaries()
            stale = []
            for rid, s in summaries.items():
                if s.last_evaluated_at:
                    try:
                        last = datetime.fromisoformat(s.last_evaluated_at)
                        if datetime.utcnow() - last > timedelta(days=7):
                            stale.append(rid)
                    except Exception:
                        pass
            report["checks"].append({
                "name": "eval_freshness",
                "status": "warn" if stale else "pass",
                "message": f"{len(summaries)} resources evaluated, {len(stale)} stale (>7 days)" if stale else f"{len(summaries)} resources evaluated, all fresh",
                "stale_resources": stale,
            })
        except Exception as e:
            report["checks"].append({
                "name": "eval_freshness",
                "status": "skip",
                "message": str(e),
            })

        # 3b. Loaded-model mapping — is the resource pool's priority ordering
        # aligned with what's actually resident in VRAM right now? Added
        # 2026-07-21 after a live incident where acquire() walked past 3
        # loaded 27-35B local models to try 3 unloaded ones (2 errored).
        # doctor_health is an inherently manual/infrequent diagnostic call,
        # so this always forces a fresh `lms ps` check rather than relying
        # on acquire()'s lazy 24h cache.
        try:
            import json as _json
            from app.scheduler.resource_pool import get_shared_resource_manager
            rm = get_shared_resource_manager()
            refreshed = rm.refresh_loaded_models_now()
            loaded_ids = set(refreshed["loaded_resource_ids"])
            local_resources = {r.id: r for r in rm._resources.values() if r.type == "local"}
            configured_loaded = sorted(loaded_ids & set(local_resources.keys()))
            configured_unloaded = sorted(set(local_resources.keys()) - loaded_ids)

            # Orphaned: models `lms ps` reports as loaded that don't match
            # ANY local resource's `model` field — VRAM spent on something
            # the pool can't route to at all (confirmed incident: 18.85GB
            # for google/gemma-4-31b-qat before it was registered).
            import subprocess as _subprocess
            orphaned = []
            try:
                proc = _subprocess.run(["lms", "ps", "--json"], capture_output=True, text=True, timeout=8.0)
                if proc.returncode == 0:
                    lms_loaded = _json.loads(proc.stdout)
                    configured_models = {r.model for r in local_resources.values()}
                    for entry in lms_loaded if isinstance(lms_loaded, list) else []:
                        ident = entry.get("identifier") or entry.get("modelKey")
                        if ident and ident not in configured_models:
                            orphaned.append(ident)
            except Exception:
                pass

            issues = []
            if orphaned:
                issues.append(f"{len(orphaned)} loaded model(s) have NO resource_pool entry: {orphaned}")
            # Flag if a low-priority (worse) resource is loaded while a
            # strictly better-priority sibling of similar capability sits
            # cold — informational only, not scored as an error, since it's
            # often intentional.
            report["checks"].append({
                "name": "loaded_model_mapping",
                "status": "warn" if orphaned else "pass",
                "message": (
                    f"{len(configured_loaded)}/{len(local_resources)} configured local resources "
                    f"currently loaded: {configured_loaded}. Unloaded: {configured_unloaded}."
                    + (f" ORPHANED (loaded, unregistered): {orphaned}" if orphaned else "")
                ),
                "loaded": configured_loaded,
                "unloaded": configured_unloaded,
                "orphaned_loaded_models": orphaned,
                "checked_at": refreshed["checked_at"],
            })
        except Exception as e:
            report["checks"].append({
                "name": "loaded_model_mapping",
                "status": "skip",
                "message": str(e),
            })

        # 4. Scheduler status
        try:
            if hasattr(self, "scheduler") and self.scheduler:
                stats = self.scheduler.statistics
                report["checks"].append({
                    "name": "scheduler_running",
                    "status": "pass",
                    "message": f"Running since {stats.get('started_at', '?')}, {stats.get('tasks_executed', 0)} tasks executed",
                })
            else:
                report["checks"].append({
                    "name": "scheduler_running",
                    "status": "skip",
                    "message": "Scheduler not available",
                })
        except Exception as e:
            report["checks"].append({
                "name": "scheduler_running",
                "status": "skip",
                "message": str(e),
            })

        # 5. Network provider (Headscale mesh, Phase 1) — gated on
        # network_provider.json's enabled flag so this skips cleanly on any
        # install that hasn't set up Headscale yet.
        try:
            from app.config.config_loader import load_layered_json_config
            net_cfg = load_layered_json_config("config/network_provider.json")
            if not net_cfg.get("enabled"):
                report["checks"].append({
                    "name": "network_provider",
                    "status": "skip",
                    "message": "Network provider not enabled (config/network_provider.json: enabled=false)",
                })
            else:
                from app.services.provider_contracts import get_registry
                net = get_registry().resolve_network_provider()
                nodes = net.list_nodes()
                import socket
                self_hostname = socket.gethostname()
                self_node = next(
                    (n for n in nodes if n.get("hostname") == self_hostname), None
                )
                self_online = bool(self_node and self_node.get("online"))
                report["checks"].append({
                    "name": "network_provider",
                    "status": "pass" if self_online else "warn",
                    "message": (
                        f"{len(nodes)} node(s) registered on {net_cfg.get('provider', 'headscale')} "
                        f"tailnet; self-node ({self_hostname}) online={self_online}"
                    ),
                })
        except Exception as e:
            report["checks"].append({
                "name": "network_provider",
                "status": "skip",
                "message": str(e),
            })

        # Overall status
        any_fail = any(c["status"] == "fail" for c in report["checks"])
        any_warn = any(c["status"] == "warn" for c in report["checks"])
        report["overall"] = "fail" if any_fail else "warn" if any_warn else "healthy"

        return report

    async def _execute_audit_get(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Return audit records of external boundary crossings."""
        try:
            from app.mcp.adapters.audit_log import get as _audit_get
            task_id = args.get("task_id")
            limit = int(args.get("limit", 50))
            records = _audit_get(task_id=task_id, limit=limit)

            # Summarise token totals
            total_tokens = sum(r.get("tokens_total", 0) for r in records)
            by_tier = {}
            for r in records:
                t = r.get("tier", "unknown")
                by_tier[t] = by_tier.get(t, 0) + 1

            return {
                "status": "success",
                "filter_task_id": task_id,
                "record_count": len(records),
                "total_tokens": total_tokens,
                "calls_by_tier": by_tier,
                "records": records,
            }
        except Exception as e:
            return {"status": "error", "message": f"audit_get failed: {e}"}

    async def _execute_registry_refresh(self) -> Dict[str, Any]:
        """Refresh the public model registry cache from LiteLLM + OpenRouter."""
        try:
            from app.scheduler.model_registry import get_registry
            registry = get_registry()
            count = await asyncio.get_event_loop().run_in_executor(None, registry.refresh)
            return {
                "status": "success",
                "message": f"Model registry refreshed: {count} models cached.",
                "updated_at": registry.updated_at_iso(),
                "count": count,
            }
        except Exception as exc:
            return {"status": "error", "message": f"Registry refresh failed: {exc}"}

    async def _execute_tool_manage(self, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Manage user custom tools in the dynamic tool registry (personal layer)."""
        try:
            registry = self.scheduler.executor._get_agentic_executor()._tool_registry
        except AttributeError:
            return {"status": "error", "message": "Tool registry not available."}

        if action == "capability_list":
            system_tools = [t.to_dict() for t in registry.list_all_tools() if t.created_by == "system"]
            user_tools = [t.to_dict() for t in registry.list_user_tools()]
            return {
                "status": "success",
                "entity_type": "tool_capabilities",
                "hint": "This lists TOOL capabilities. For LLM resource-pool entries, call config(action='resource_status').",
                "system_tools": len(system_tools),
                "user_tools": len(user_tools),
                "system": [{"name": t["name"], "category": t.get("category",""), "description": t["description"][:80]} for t in system_tools],
                "user": user_tools,
            }

        if action == "capability_get":
            tool_name = args.get("tool_name")
            if not tool_name:
                return {"status": "error", "message": "tool_name is required."}
            tool = registry.get_tool(tool_name)
            if not tool:
                return {"status": "error", "message": f"Tool '{tool_name}' not found."}
            return {"status": "success", "tool": tool.to_dict()}

        if action == "capability_add":
            from app.scheduler.capability_registry import CapabilityDefinition
            tool_name = args.get("tool_name")
            description = args.get("description")
            if not tool_name or not description:
                return {"status": "error", "message": "tool_name and description are required."}
            tool = CapabilityDefinition(
                name=tool_name,
                description=description,
                parameters=args.get("parameters") or {"type": "object", "properties": {}, "required": []},
                executor=args.get("executor") or {"type": "builtin"},
                danger_level=args.get("danger_level") or "low",
                category=args.get("category") or "",
                created_by="user",
            )
            registry.add_tool(tool)
            return {
                "status": "success",
                "message": f"Tool '{tool_name}' registered in personal tool layer (~/.memory/config/dynamic_tools.json).",
                "tool": tool.to_dict(),
            }

        if action == "capability_remove":
            tool_name = args.get("tool_name")
            if not tool_name:
                return {"status": "error", "message": "tool_name is required."}
            tool = registry.get_tool(tool_name)
            if not tool:
                return {"status": "error", "message": f"Tool '{tool_name}' not found."}
            if tool.created_by == "system":
                return {"status": "error", "message": f"'{tool_name}' is a system capability and cannot be removed. Restrict it via role capabilities instead."}
            removed = registry.remove_tool(tool_name)
            return {
                "status": "success" if removed else "error",
                "message": f"Tool '{tool_name}' removed." if removed else f"Failed to remove '{tool_name}'.",
            }

        return {"status": "error", "message": f"Unknown tool action: {action}"}

    async def _execute_resource_add_or_edit(
        self, args: Dict[str, Any], edit: bool = False
    ) -> Dict[str, Any]:
        """Add or edit a resource in ~/.memory/config/resource_pool.json (user personal layer).

        All writes go to the personal layer — it wins over the system config/resource_pool.json
        via the layered config merge. Context limits must be supplied explicitly.
        """
        from pathlib import Path
        from app.config.config_loader import MEMORY_CONFIG_DIR

        resource_id = args.get("resource_id")
        if not resource_id:
            return {
                "status": "error",
                "message": (
                    "resource_id is required.\n\n"
                    "To add a resource:\n"
                    "  config(action='resource_add', resource_id='my_resource', type='local'|'api',\n"
                    "         provider='openai', base_url='http://...', model='model-id',\n"
                    "         tier='free'|'free_api'|'paid', priority=1,\n"
                    "         enabled=true,\n"
                    "         context_limit=32768, output_limit=8192, input_limit=null,\n"
                    "         api_key='...'|null, description='...')\n\n"
                    "enabled        — REQUIRED. Must be true or the resource is silently excluded.\n"
                    "priority       — REQUIRED for selection order. Lower number = selected first (1 wins over 10).\n"
                    "                 Check resource_status for the real selection_order (it uses the pool's own ranking:\n"
                    "                 health, quota, load penalty) and not_selectable (why each other resource is skipped).\n"
                    "                 llm_config.json task_assignments are NOT read by routing and override nothing.\n"
                    "context_limit  — total context window in tokens (check model card)\n"
                    "output_limit   — max tokens the model can generate per response\n"
                    "input_limit    — max input tokens per request if asymmetric (e.g. free-tier APIs)\n"
                    "                 Leave null to derive from context_limit - output_limit.\n"
                    "rate_limit     — optional {max_calls_per_window, window_seconds, min_interval_seconds}\n"
                    "                 to cap call frequency against a provider's real limit.\n"
                    "budget         — optional {max_calls_per_window, window_seconds, reserved_for_user_pct}\n"
                    "                 agents get (100 - reserved_for_user_pct)% of the window; default 20%\n"
                    "                 reserved for the user's own direct use of this resource."
                ),
            }

        # Always write to the personal override file — wins over system config via layered merge
        personal_path = Path(MEMORY_CONFIG_DIR) / "resource_pool.json"
        try:
            if personal_path.exists():
                import json as _json
                personal_cfg = _json.loads(personal_path.read_text(encoding="utf-8"))
            else:
                personal_cfg = {"resources": {}}
        except Exception as e:
            return {"status": "error", "message": f"Failed to load personal resource_pool.json: {e}"}

        resources = personal_cfg.setdefault("resources", {})

        if edit:
            # For edit, also check system config so we can read the current full entry
            system_path = Path("config/resource_pool.json")
            system_resources = {}
            try:
                if system_path.exists():
                    import json as _json
                    system_cfg = _json.loads(system_path.read_text(encoding="utf-8"))
                    system_resources = system_cfg.get("resources", {})
            except Exception:
                pass

            if resource_id not in resources and resource_id not in system_resources:
                return {
                    "status": "error",
                    "message": f"Resource '{resource_id}' not found. Use resource_status to list resources.",
                }
            # Start from personal override if it exists, then fall back to system entry
            existing = dict(resources.get(resource_id) or system_resources.get(resource_id) or {})
        else:
            existing = {}

        # Required fields for new resources
        if not edit:
            missing = [f for f in ("context_limit", "output_limit") if args.get(f) is None]
            if missing:
                return {
                    "status": "error",
                    "message": (
                        f"Missing required fields: {missing}\n\n"
                        "context_limit and output_limit must be provided explicitly.\n"
                        "Check the model card for the correct values.\n"
                        "  context_limit — total context window in tokens\n"
                        "  output_limit  — max output tokens per response\n"
                        "  input_limit   — max input tokens (null = context_limit - output_limit)"
                    ),
                }

        FIELDS = [
            "type", "provider", "base_url", "model", "api_key", "api_key_env", "tier",
            "priority", "enabled", "description", "account_group",
            "context_limit", "output_limit", "input_limit",
            "agentic_capable", "dynamic_discovery",
            "message_format", "completions_path", "timeout",
            # rate_limit: {"max_calls_per_window", "window_seconds", "min_interval_seconds"}
            # budget: {"max_calls_per_window", "window_seconds", "reserved_for_user_pct"}
            # Both are nested dicts already understood by ResourceManager._parse_resource
            # (app/scheduler/resource_pool.py) — this tool just never passed them through,
            # which is why zero resources ever had a budget/rate_limit configured despite
            # the enforcement mechanism (_is_budget_available/_is_rate_limited) existing.
            "rate_limit", "budget",
        ]
        entry = dict(existing)
        for f in FIELDS:
            if f in args:
                val = args[f]
                if val is None and f == "input_limit":
                    entry.pop(f, None)  # null input_limit = omit (derive at runtime)
                elif val is not None:
                    entry[f] = val

        resources[resource_id] = entry

        try:
            import json as _json
            personal_path.parent.mkdir(parents=True, exist_ok=True)
            personal_path.write_text(
                _json.dumps(personal_cfg, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:
            return {"status": "error", "message": f"Failed to save personal resource_pool.json: {e}"}

        # Auto-write sandbox env when both api_key_env and api_key are provided —
        # keeps runtime config self-contained so orchestration doesn't require
        # manual env-file editing. The sandbox env file is loaded by ResourceManager
        # alongside system env vars.
        sandbox_env_path = None
        env_key = entry.get("api_key_env")
        env_value = entry.get("api_key")
        if env_key and env_value:
            try:
                from app.scheduler.resource_pool import ResourceManager as _RM
                sandbox_env_path = _RM.SANDBOX_ENV_FILE
                existing_env = {}
                if sandbox_env_path.exists():
                    for line in sandbox_env_path.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, _, v = line.partition("=")
                            existing_env[k.strip()] = v.strip()
                existing_env[env_key] = env_value
                sandbox_env_path.parent.mkdir(parents=True, exist_ok=True)
                lines = [f"{k}={v}" for k, v in sorted(existing_env.items())]
                sandbox_env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            except Exception as e:
                self.logger.warning(f"Failed to auto-write sandbox env: {e}")

        # Reload resource manager
        try:
            self._on_resource_pool_config_change()
        except Exception as e:
            return {
                "status": "warning",
                "message": f"Config saved but resource manager reload failed: {e}",
                "resource_id": resource_id,
            }

        verb = "updated" if edit else "added"
        return {
            "status": "success",
            "message": f"Resource '{resource_id}' {verb} in personal config and resource manager reloaded.",
            "resource_id": resource_id,
            "saved_to": str(personal_path),
            "context_limit": entry.get("context_limit"),
            "output_limit": entry.get("output_limit"),
            "input_limit": entry.get("input_limit"),
            "model": entry.get("model"),
        }

    async def _execute_resource_pool_status(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute resource_pool_status tool"""
        try:
            rm = self._get_resource_manager()
            status = rm.get_status()
            # Annotate each resource with its agentic_capable flag if tested
            for res_id, info in status.items():
                capable = rm.get_agentic_capable(res_id)
                info["agentic_capable"] = capable  # None = not yet tested

            # Warn on resources where enabled is None/missing — silently excluded
            disabled_warnings = [
                rid for rid, info in status.items()
                if info.get("enabled") is None
            ]

            # Effective selection order: the pool's own ranking and eligibility (health,
            # quota, load penalty, quota-aware priority), not a raw-priority sort.
            order_rows = rm.selection_order()
            selection_order = [
                f"{r['position']}. {r['id']} (rank={r['effective_priority']}, configured_priority={r['configured_priority']}, "
                f"model={r['model']}, tier={r['tier']}" + (", cold-load penalty" if r["cold_load_penalty"] else "") + ")"
                for r in order_rows if r["eligible"]
            ]
            not_selectable = {r["id"]: r["excluded_because"] for r in order_rows if not r["eligible"]}

            # Show task_assignment overrides that bypass priority
            overrides = {}
            try:
                import json as _json
                from pathlib import Path as _Path
                _llm_cfg_path = _Path(__file__).parent.parent.parent / "config" / "llm_config.json"
                _personal_path = _Path.home() / ".memory" / "config" / "llm_config.json"
                for _p in [_llm_cfg_path, _personal_path]:
                    if _p.exists():
                        _d = _json.loads(_p.read_text())
                        _ta = _d.get("task_assignments", {})
                        for k, v in _ta.items():
                            if isinstance(v, str):  # only pinned resource IDs, not dicts
                                overrides[k] = v
            except Exception:
                pass

            from app.scheduler.resource_manager_hint import resource_manager_hint
            rm_hint = await resource_manager_hint()

            response = {
                "status": "success",
                "resources": status,
                "count": len(status),
                "selection_order": selection_order,
                "not_selectable": not_selectable,
                "task_assignments_ignored_by_routing": overrides or None,
                "task_assignments_note": (
                    "llm_config.json task_assignments are written by the installer but NOT read by any routing code; "
                    "they do not override priority." if overrides else None
                ),
                "warnings": (
                    [f"⚠ enabled=null (silently excluded — set enabled:true to activate): {', '.join(disabled_warnings)}"]
                    if disabled_warnings else []
                ),
                "_hint": "priority: lower number = selected first. task_assignment_overrides bypass priority for named task types.",
            }
            if rm_hint is not None:
                # Pool-only installs get no extra keys. With the credential manager configured, label
                # this list as the local mirror and point at the catalog of record (no secrets here).
                response["resource_manager"] = rm_hint
                if rm_hint.get("available"):
                    response["pool_label"] = rm_hint["pool_role"]
                else:
                    response["warnings"] = list(response["warnings"]) + [rm_hint["warning"]]
            return response
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to get resource pool status: {str(e)}",
            }

    async def _execute_resource_pool_approve(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute resource_pool_approve tool"""
        try:
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Missing resource_id"}

            rm = self._get_resource_manager()

            # Verify resource exists
            if resource_id not in rm._resources:
                return {
                    "status": "error",
                    "message": f"Resource '{resource_id}' not found. Use resource_pool_status to see available resources.",
                }

            rm.approve_paid_resource(resource_id)
            asyncio.create_task(self._sse_notifier.broadcast({
                "event_type": "resource_event",
                "severity": "info",
                "title": f"Resource '{resource_id}' approved",
                "data": {"resource_id": resource_id, "action": "approved"},
            }))
            return {
                "status": "success",
                "message": f"Paid resource '{resource_id}' approved for agentic use",
                "resource_id": resource_id,
            }
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to approve resource: {str(e)}",
            }

    async def _execute_resource_pool_revoke(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute resource_pool_revoke tool"""
        try:
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Missing resource_id"}

            rm = self._get_resource_manager()
            rm.revoke_paid_resource(resource_id)
            asyncio.create_task(self._sse_notifier.broadcast({
                "event_type": "resource_event",
                "severity": "warning",
                "title": f"Resource '{resource_id}' revoked",
                "data": {"resource_id": resource_id, "action": "revoked"},
            }))
            return {
                "status": "success",
                "message": f"Paid resource '{resource_id}' approval revoked",
                "resource_id": resource_id,
            }
        except Exception as e:
            return {
                "status": "error",
                "message": f"Failed to revoke resource: {str(e)}",
            }

    async def _execute_resource_pool_smoke_test(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run the agentic smoke test on a specific resource."""
        extra = args.get("parameters") if isinstance(args.get("parameters"), dict) else {}
        merged = dict(extra)
        merged.update({k: v for k, v in args.items() if v is not None})

        resource_id = str(merged.get("resource_id", "")).strip()
        profile = (merged.get("profile") or "fast_gate").strip() or "fast_gate"
        full = bool(merged.get("full", False))
        role_id = (merged.get("role_id") or "").strip() or None
        dynamic_goal = (merged.get("dynamic_goal") or "").strip() or None
        dynamic_tools = merged.get("dynamic_available_tools")
        dynamic_expected_tool = (merged.get("dynamic_expected_tool") or "").strip() or None
        dynamic_planning_prompt = (merged.get("dynamic_planning_prompt") or "").strip() or None
        dynamic_system_prompt = (merged.get("dynamic_system_prompt") or "").strip() or None
        integration_checks = merged.get("integration_checks")
        debug_artifact = bool(merged.get("debug_artifact", False))
        issue_note = (merged.get("issue_note") or "").strip() or None
        if not resource_id:
            return {"status": "error", "message": "resource_id is required"}

        try:
            from app.scheduler.agentic_smoke_test import AgenticSmokeTest
            tester = AgenticSmokeTest()
            result = await tester.run(
                resource_id=resource_id,
                profile=profile,
                full=full,
                role_id=role_id,
                dynamic_goal=dynamic_goal,
                dynamic_available_tools=dynamic_tools,
                dynamic_expected_tool=dynamic_expected_tool,
                dynamic_planning_prompt=dynamic_planning_prompt,
                dynamic_system_prompt=dynamic_system_prompt,
                integration_checks=integration_checks,
                debug_artifact=debug_artifact,
                issue_note=issue_note,
            )

            # Persist agentic_capable flag to ResourceManager
            try:
                from app.scheduler.resource_pool import get_shared_resource_manager
                rm = get_shared_resource_manager()
                rm.set_agentic_capable(resource_id, result.agentic_capable)
            except Exception:
                pass

            data = result.to_dict()
            data["status"] = "success"
            return data
        except Exception as e:
            return {"status": "error", "message": f"Smoke test failed: {e}"}

    async def _execute_llm_direct_chat(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Direct single-turn LLM call routed through the resource pool.

        Picks the fastest available free-tier resource using benchmark data.
        Falls back to any enabled resource if no free resource is available.

        Args:
            system_prompt: system instruction for the model
            message:       user message
            resource_id:   optional — pin to a specific resource
            max_tokens:    optional, default 512
        """
        system_prompt = (args.get("system_prompt") or "").strip()
        message = (args.get("message") or "").strip()
        pinned_id = (args.get("resource_id") or "").strip() or None
        max_tokens = int(args.get("max_tokens") or 512)

        if not message:
            return {"status": "error", "message": "message is required"}

        try:
            rm = self._get_resource_manager()
            status = rm.get_status()

            # Pick the best resource: pinned > fastest benchmark > highest priority enabled
            resource_id = pinned_id
            if not resource_id:
                # Try benchmark data: sort free/enabled resources by median_duration_s
                try:
                    bench_stats = self.scheduler._benchmark_store.analyze(min_samples=3)
                    free_enabled = {
                        rid for rid, info in status.items()
                        if info.get("enabled") and info.get("status") in ("available", "idle")
                        and info.get("tier") in ("free", "local")
                    }
                    for s in sorted(bench_stats, key=lambda x: x.median_duration_s):
                        if s.resource_id in free_enabled:
                            resource_id = s.resource_id
                            break
                except Exception:
                    pass

            if not resource_id:
                # Fallback: highest-priority enabled resource
                enabled = [
                    (rid, info) for rid, info in status.items()
                    if info.get("enabled") and info.get("status") in ("available", "idle")
                ]
                if not enabled:
                    return {"status": "error", "message": "No available resources in pool"}
                resource_id = min(enabled, key=lambda x: x[1].get("priority", 999))[0]

            # Resolve connection config from ResourceManager (has merged personal layer + api_key)
            from app.llm.unified_client import UnifiedLLMClient
            with rm._lock:
                res_obj = rm._resources.get(resource_id)
            if res_obj is None:
                return {"status": "error", "message": f"Resource not found: {resource_id}"}
            if not res_obj.base_url:
                return {"status": "error", "message": f"Resource {resource_id} has no base_url configured"}

            resource_config = {
                "base_url": res_obj.base_url,
                "model": res_obj.model,
                "provider": res_obj.provider,
                "api_key": res_obj.api_key,
                "api_key_env": res_obj.api_key_env,
                "output_limit": min(max_tokens, res_obj.output_limit),
                "message_format": "openai",
            }

            # Build messages
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": message})

            client = UnifiedLLMClient()
            resp = await client.call_async(messages=messages, resource_config=resource_config)
            reply = UnifiedLLMClient._extract_text(resp, "openai")

            return {
                "status": "success",
                "reply": reply,
                "resource_id": resource_id,
                "model": status.get(resource_id, {}).get("model", resource_config.get("model", "")),
            }

        except Exception as e:
            return {"status": "error", "message": f"llm_direct_chat failed: {e}"}

    async def _execute_resource_chat(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Let a standalone agent use pool models without holding a key.

        One question goes to N distinct models picked by the pool's own ranking (health, quota, rate limits),
        or to the exact resource_ids given. Each call is recorded in the pool's usage ledger. A resource that
        fails is reported as failed in its own row -- nothing is retried on another model, so the caller sees
        exactly which model answered. max_data_scope defaults to own_network: a third-party model (OpenRouter,
        Gemini, ...) only receives the question when the caller says max_data_scope=third_party.
        """
        import asyncio
        import time as _time
        from app.llm.unified_client import UnifiedLLMClient
        from app.scheduler.resource_pool import DATA_SCOPES, ResourceBusyError, ResourceTier

        message = (args.get("message") or "").strip()
        system_prompt = (args.get("system_prompt") or "").strip()
        if not message:
            return {"status": "error", "message": "message is required"}
        scope = args.get("max_data_scope") or "own_network"
        if scope not in DATA_SCOPES:
            return {"status": "error", "message": f"max_data_scope must be one of {list(DATA_SCOPES)}"}
        tier_name = args.get("tier") or "free_api"
        if tier_name not in ("free", "free_api"):
            return {"status": "error", "message": "tier must be 'free' or 'free_api' (paid resources are not reachable here)"}
        try:
            n_models = int(args.get("models") or 1)
            max_tokens = int(args.get("max_tokens") or 1024)
        except (TypeError, ValueError):
            return {"status": "error", "message": "models and max_tokens must be integers"}
        if not 1 <= n_models <= 8:
            return {"status": "error", "message": "models must be between 1 and 8"}
        max_tokens = max(16, min(max_tokens, 8192))
        provider = (args.get("provider") or "").strip().lower() or None
        pinned = args.get("resource_ids") or []
        if pinned and (not isinstance(pinned, list) or not all(isinstance(x, str) for x in pinned)):
            return {"status": "error", "message": "resource_ids must be a list of resource id strings"}

        rm = self._get_resource_manager()
        fit = {"min_context": len(message + system_prompt) // 3 + max_tokens, "max_data_scope": scope}
        picked = []
        if pinned:
            for rid in pinned:
                with rm._lock:
                    res = rm._resources.get(rid)
                if res is None:
                    return {"status": "error", "message": f"Resource not found: {rid}"}
                reason = rm._exclusion_reason(res, [ResourceTier.FREE, ResourceTier.FREE_API], fit["min_context"], 0, None,
                                              max_data_scope=scope)
                if reason is not None:
                    return {"status": "error", "message": f"{rid} cannot serve this request: {reason}"}
                picked.append(res)
        else:
            skip, seen_models = set(), set()
            tiers = [ResourceTier(tier_name)]
            for _ in range(500):
                res = rm.acquire(tier_preference=tiers, exclude_ids=skip, **fit)
                if res is None:
                    break
                skip.add(res.id)
                if (provider and (res.provider or "").lower() != provider) or res.model in seen_models:
                    continue
                seen_models.add(res.model)
                picked.append(res)
                if len(picked) == n_models:
                    break
        if not picked:
            return {"status": "error", "message": (
                f"no pool resource qualifies (tier={tier_name}, provider={provider or 'any'}, max_data_scope={scope}, "
                f"needs ~{fit['min_context']} tokens of context). A third-party provider needs max_data_scope=third_party.")}

        messages = ([{"role": "system", "content": system_prompt}] if system_prompt else []) + [{"role": "user", "content": message}]

        async def ask(res):
            cfg = {"base_url": res.base_url, "model": res.model, "api_key": res.api_key, "provider": res.provider,
                   "output_limit": min(max_tokens, res.output_limit or max_tokens), "message_format": "openai"}
            row = {"resource_id": res.id, "model": res.model, "provider": res.provider}
            t0 = _time.time()
            try:
                async with rm.slot(res.id, owner="resource_chat", max_wait_s=30):
                    data = await UnifiedLLMClient().call_async(messages=messages, resource_config=cfg, model_override=res.model)
            except ResourceBusyError as e:
                row.update(status="error", error=f"busy: {e}")
                return row
            except Exception as e:
                rm.record_usage(res.id, success=False, error_message=str(e), task_class="mcp.resource_chat")
                row.update(status="error", error=f"{type(e).__name__}: {e}")
                return row
            rm.record_usage(res.id, success=True, token_usage=data.get("usage"), model_served=res.model,
                            duration_ms=(_time.time() - t0) * 1000, task_class="mcp.resource_chat")
            choice = (data.get("choices") or [{}])[0]
            row.update(status="success", reply=(choice.get("message") or {}).get("content") or "",
                       finish_reason=choice.get("finish_reason"), usage=data.get("usage"),
                       duration_s=round(_time.time() - t0, 1))
            return row

        rows = await asyncio.gather(*(ask(r) for r in picked))
        ok = sum(1 for r in rows if r["status"] == "success")
        return {"status": "success" if ok else "error", "answered": ok, "asked": len(rows), "results": rows}

    # ── Role Hub ─────────────────────────────────────────────────────

    async def _execute_role_hub(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Unified role management hub — routes action to the appropriate role handler."""
        action = args.get("action", "")

        if action == "list":
            return await self._execute_role_list({})
        if action == "get":
            role_id = args.get("role_id")
            if not role_id:
                return {"status": "error", "message": "role_id is required for action=get"}
            return await self._execute_role_get({"role_id": role_id})
        if action == "create":
            return await self._execute_role_create(args)
        if action == "edit":
            return await self._execute_role_edit(args)
        if action == "persona_list":
            return await self._execute_role_persona_list(args)
        if action == "persona_score":
            return await self._execute_role_persona_score(args)
        if action == "growth_snapshot":
            return await self._execute_role_growth_snapshot(args)
        if action == "growth_history":
            return await self._execute_role_growth_history(args)
        if action == "growth_propose":
            return await self._execute_role_growth_propose(args)
        if action == "growth_validate":
            return await self._execute_role_growth_validate(args)
        if action == "growth_recall":
            return await self._execute_role_growth_recall(args)
        if action == "design_start":
            return await self._execute_role_design_start({
                "description": args.get("description", "")
            })
        if action == "design_answer":
            session_id = args.get("session_id")
            answer = args.get("answer")
            if not session_id or answer is None:
                return {"status": "error", "message": "session_id and answer are required for action=design_answer"}
            return await self._execute_role_design_answer({
                "session_id": session_id,
                "answer": answer,
            })

        # Help menu — include error when action was omitted so the model gets
        # a clear signal that it must pass action= rather than looping on help.
        _help = {
            "status": "help",
            "actions": {
                "list":          "List all saved roles",
                "get":           "Full role spec — params: role_id",
                "create":        "Save role — params: session_id? | role?, capabilities?, model_preference?, policy?, notify_on_completion?",
                "edit":          "Patch an existing role — params: role_id, capabilities? (replaces), capabilities_add? (appends), capabilities_remove? (removes), model_preference?, description?, notify_on_completion?, policy?",
                "persona_list":      "List personas from persona module — params: filter?",
                "persona_score":     "Score a role with persona module — params: role? or role_id",
                "growth_snapshot":   "Current growth state for a role — params: role_id",
                "growth_history":    "List saved growth snapshot versions — params: role_id",
                "growth_propose":    "Evaluate signals and generate a growth proposal — params: role_id, signals",
                "growth_validate":   "Accept or reject a growth proposal — params: role_id, proposal, decision (accept|reject)",
                "growth_recall":     "Recall/rollback to a snapshot version — params: role_id, version, pin?(bool)",
                "design_start":  "Begin Nine Chapter interview — params: description?",
                "design_answer": "Submit answer / advance interview — params: session_id, answer",
            },
            "flow": "design_start → design_answer × N → synthesis → user confirms → create",
            "capability_categories": ["memory", "file", "exec", "web", "browser", "terminal", "orchestration"],
            "example": 'role(action="edit", role_id="researcher", capabilities_add=["pubmed_mcp"])',
        }
        if not action:
            return {
                **_help,
                "error": "Missing required parameter: 'action'",
                "you_called": "role()",
                "fix": 'role(action="list")  # to list all roles',
            }
        return _help

    # ── Role System Tools ────────────────────────────────────────────

    async def _execute_role_design_start(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Start a new role design session, optionally pre-filled from an agency-agents file."""
        from app.roles.role_designer import RoleDesignSession
        file_path = args.get("file_path")
        if file_path:
            try:
                session = RoleDesignSession.from_agency_agent(file_path)
            except Exception as e:
                return {"status": "error", "message": f"Import failed: {e}"}
        else:
            session = RoleDesignSession()
            description = args.get("description", "")
            if description:
                session.answers["intro"] = description
        session.save()
        return {
            "session_id": session.session_id,
            "step": session.current_step,
            "question": session.current_question(),
            "progress": session.progress(),
            "imported_from": file_path or None,
        }

    async def _execute_role_design_answer(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Submit an answer to the current role design step."""
        from app.roles.role_designer import RoleDesignSession
        session_id = args.get("session_id")
        answer = args.get("answer", "")
        if not session_id:
            return {"status": "error", "message": "Missing session_id"}
        session = RoleDesignSession.load(session_id)
        if session is None:
            return {"status": "error", "message": f"Session '{session_id}' not found"}
        next_step, payload = session.submit_answer(answer)
        result = {
            "session_id": session_id,
            "step": next_step,
            "progress": session.progress(),
        }
        result.update(payload)
        if next_step == "complete":
            # RoleDesignSession.submit_answer() now persists the role itself
            # (see role_designer.py) -- it's the session's own responsibility,
            # not this one caller's. Just report what it already did rather
            # than saving a second time here.
            persisted = payload.get("_persisted") or {}
            if persisted.get("saved"):
                saved_path = persisted["path"]
                result["saved"] = True
                result["path"] = saved_path
                result["role_id"] = payload.get("id")
                result["message"] = (
                    f"Role '{payload.get('name')}' saved to {saved_path}. "
                    "It is now available in the role library."
                )
            else:
                result["saved"] = False
                result["save_error"] = persisted.get("error", "unknown")
                result["next_action"] = (
                    f"Auto-save failed ({result['save_error']}). Call role_create with "
                    f"session_id='{session_id}' to save manually."
                )
        return result

    async def _execute_role_create(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Save a role config (from a design session or provided directly)."""
        from app.roles.role_designer import RoleDesignSession
        from app.services.provider_contracts import PersonaSpec, get_registry
        session_id = args.get("session_id")
        role_data = args.get("role")

        if not role_data and (args.get("persona_spec") or args.get("persona_file")):
            try:
                registry = get_registry()
                persona = registry.resolve_persona_provider()
                raw_spec = args.get("persona_spec") or {}
                if args.get("persona_file"):
                    raw_spec = dict(raw_spec)
                    raw_spec["persona_file"] = args.get("persona_file")

                spec = PersonaSpec(
                    name=str(raw_spec.get("name", "Imported Persona")),
                    purpose=str(raw_spec.get("purpose", "Persona-generated role")),
                    capabilities=list(raw_spec.get("capabilities", ["memory"])),
                    persona_file=raw_spec.get("persona_file"),
                    metadata=raw_spec.get("metadata", {}),
                )
                role_data = persona.generate(spec)
            except Exception as e:
                return {"status": "error", "message": f"Persona module generation failed: {e}"}

        if session_id and not role_data:
            session = RoleDesignSession.load(session_id)
            if session is None:
                return {"status": "error", "message": f"Session '{session_id}' not found"}
            role_data = session._build_role_spec()

        if not role_data:
            return {"status": "error", "message": "Provide session_id or role data"}

        # Apply optional overrides
        if args.get("model_preference") is not None:
            role_data["model_preference"] = args["model_preference"]
        if args.get("capabilities") is not None:
            role_data["capabilities"] = args["capabilities"]
        elif args.get("tool_access") is not None:  # backwards compat
            role_data["capabilities"] = args["tool_access"]
        if args.get("notify_on_completion") is not None:
            role_data["notify_on_completion"] = args["notify_on_completion"]
        if args.get("policy") is not None:
            role_data["policy"] = args["policy"]

        path = self._role_manager.save(role_data)
        return {
            "status": "success",
            "role_id": role_data.get("id"),
            "name": role_data.get("name"),
            "nine_chapter_score": role_data.get("nine_chapter_score"),
            "path": path,
        }

    async def _execute_role_edit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Patch an existing role in-place — only supplied fields are changed."""
        role_id = args.get("role_id")
        if not role_id:
            return {"status": "error", "message": "role_id is required for action=edit"}
        role_data = self._role_manager.get(role_id)
        if role_data is None:
            return {"status": "error", "message": f"Role '{role_id}' not found"}

        # capabilities: full replace
        if args.get("capabilities") is not None:
            role_data["capabilities"] = list(args["capabilities"])

        # capabilities_add: append without duplicates
        if args.get("capabilities_add"):
            current = list(role_data.get("capabilities") or [])
            for t in args["capabilities_add"]:
                if t not in current:
                    current.append(t)
            role_data["capabilities"] = current

        # capabilities_remove: remove entries
        if args.get("capabilities_remove"):
            remove_set = set(args["capabilities_remove"])
            role_data["capabilities"] = [
                t for t in (role_data.get("capabilities") or [])
                if t not in remove_set
            ]

        # other patchable fields
        for field in ("model_preference", "description", "notify_on_completion", "policy"):
            if args.get(field) is not None:
                role_data[field] = args[field]

        path = self._role_manager.save(role_data)
        return {
            "status": "success",
            "role_id": role_id,
            "capabilities": role_data.get("capabilities"),
            "path": path,
        }

    async def _execute_role_persona_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List persona catalog via PersonaModule provider interface."""
        from app.services.provider_contracts import get_registry
        try:
            provider = get_registry().resolve_persona_provider()
            filter_obj = args.get("filter") or {}
            personas = provider.list_personas(filter_obj)
            return {
                "status": "success",
                "provider": provider.get_version().provider_name,
                "count": len(personas),
                "personas": [p.__dict__ if hasattr(p, "__dict__") else p for p in personas],
            }
        except Exception as e:
            return {"status": "error", "message": f"Persona module list failed: {e}"}

    async def _execute_role_persona_score(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Score role definition via PersonaModule provider interface."""
        from app.services.provider_contracts import get_registry
        try:
            role_data = args.get("role")
            role_id = args.get("role_id")
            if role_data is None and role_id:
                role_data = self._role_manager.get(role_id)
            if role_data is None:
                return {"status": "error", "message": "role or role_id is required"}

            provider = get_registry().resolve_persona_provider()
            score = provider.score(role_data)
            return {
                "status": "success",
                "provider": provider.get_version().provider_name,
                "role_id": role_data.get("id"),
                "score": score.__dict__ if hasattr(score, "__dict__") else score,
            }
        except Exception as e:
            return {"status": "error", "message": f"Persona module score failed: {e}"}

    async def _execute_role_growth_snapshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Return current growth state for a role via GrowthModule provider."""
        from app.services.provider_contracts import get_registry
        role_id = args.get("role_id")
        if not role_id:
            return {"status": "error", "message": "role_id is required"}
        try:
            provider = get_registry().resolve_growth_provider()
            snap = provider.snapshot(role_id)
            return {
                "status": "success",
                "provider": provider.get_version().provider_name,
                "role_id": snap.role_id,
                "timestamp": snap.timestamp,
                "dimensions": snap.dimensions,
                "metadata": snap.metadata,
            }
        except Exception as e:
            return {"status": "error", "message": f"Growth snapshot failed: {e}"}

    async def _execute_role_growth_history(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List available growth snapshots for a role."""
        from app.services.provider_contracts import get_registry
        role_id = args.get("role_id")
        if not role_id:
            return {"status": "error", "message": "role_id is required"}
        limit = int(args.get("limit") or 20)
        offset = int(args.get("offset") or 0)
        try:
            provider = get_registry().resolve_growth_provider()
            if not hasattr(provider, "list_snapshots"):
                return {"status": "error", "message": "growth provider does not support snapshot history"}
            items = provider.list_snapshots(role_id)
            total = len(items)
            page = items[offset: offset + limit]
            result = {
                "status": "success",
                "provider": provider.get_version().provider_name,
                "role_id": role_id,
                "total": total,
                "count": len(page),
                "offset": offset,
                "snapshots": page,
            }
            if offset + limit < total:
                result["hint"] = f"Pass offset={offset + limit} for older snapshots."
            return result
        except NotImplementedError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {"status": "error", "message": f"Growth history failed: {e}"}

    async def _execute_role_growth_propose(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Evaluate growth signals and generate a proposal via GrowthModule provider."""
        from app.services.provider_contracts import get_registry
        role_id = args.get("role_id")
        signals = args.get("signals")
        if not role_id or signals is None:
            return {"status": "error", "message": "role_id and signals are required"}
        try:
            provider = get_registry().resolve_growth_provider()
            evaluation = provider.evaluate(role_id, signals)
            proposal = provider.propose(role_id, evaluation)
            return {
                "status": "success",
                "provider": provider.get_version().provider_name,
                **proposal,
            }
        except Exception as e:
            return {"status": "error", "message": f"Growth propose failed: {e}"}

    async def _execute_role_growth_validate(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Accept or reject a growth proposal via GrowthModule provider."""
        from app.services.provider_contracts import get_registry
        role_id = args.get("role_id")
        proposal = args.get("proposal")
        decision = args.get("decision", "reject")
        if not role_id or proposal is None:
            return {"status": "error", "message": "role_id and proposal are required"}
        if decision not in ("accept", "reject"):
            return {"status": "error", "message": "decision must be 'accept' or 'reject'"}
        try:
            provider = get_registry().resolve_growth_provider()
            result = provider.validate(role_id, proposal, decision)
            return {"status": "success", "provider": provider.get_version().provider_name, **result}
        except Exception as e:
            return {"status": "error", "message": f"Growth validate failed: {e}"}

    async def _execute_role_growth_recall(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Recall/rollback a role growth state to a previous snapshot version."""
        from app.services.provider_contracts import get_registry
        role_id = args.get("role_id")
        version = args.get("version")
        pin = bool(args.get("pin", False))
        if not role_id:
            return {"status": "error", "message": "role_id is required"}
        if version is None:
            return {"status": "error", "message": "version is required"}
        try:
            version = int(version)
        except Exception:
            return {"status": "error", "message": "version must be an integer"}
        try:
            provider = get_registry().resolve_growth_provider()
            if not hasattr(provider, "recall_snapshot"):
                return {"status": "error", "message": "growth provider does not support snapshot recall"}
            result = provider.recall_snapshot(role_id, version, pin=pin)
            return {"status": "success", "provider": provider.get_version().provider_name, **result}
        except NotImplementedError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {"status": "error", "message": f"Growth recall failed: {e}"}

    # ── Skill Blueprint Hub ──────────────────────────────────────────

    async def _execute_skill_hub(self, args: Dict[str, Any]) -> Dict[str, Any]:
        from app.services.provider_contracts import get_registry
        action = args.get("action", "")
        try:
            provider = get_registry().resolve_skill_provider()
        except Exception as e:
            return {"status": "error", "message": f"Skill provider unavailable: {e}"}

        def _bp_dict(bp):
            return {
                "id": bp.id, "name": bp.name, "description": bp.description,
                "category": bp.category, "danger_level": bp.danger_level,
                "version": bp.version, "tags": bp.tags, "source": bp.source,
                "template_vars": bp.template_vars, "test_args": bp.test_args,
            }

        if action == "catalog":
            bps = provider.catalog(args.get("filter"))
            return {"status": "success", "count": len(bps), "blueprints": [_bp_dict(b) for b in bps]}

        if action == "get":
            skill_id = args.get("skill_id")
            if not skill_id:
                return {"status": "error", "message": "skill_id is required"}
            bp = provider.blueprint(skill_id)
            if bp is None:
                return {"status": "error", "message": f"Blueprint '{skill_id}' not found"}
            full = _bp_dict(bp)
            full["parameters"] = bp.parameters
            full["executor_template"] = bp.executor_template
            return {"status": "success", "blueprint": full}

        if action == "search":
            query = args.get("query", "")
            bps = provider.search(query)
            return {"status": "success", "count": len(bps), "blueprints": [_bp_dict(b) for b in bps]}

        if action == "install":
            skill_id = args.get("skill_id")
            if not skill_id:
                return {"status": "error", "message": "skill_id is required"}
            try:
                result = provider.install(skill_id, args.get("env") or {})
                return {"status": "success", "skill_id": result.skill_id,
                        "installed_at": result.installed_at, "tool_entry": result.tool_entry}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        if action == "install_blueprint":
            blueprint = args.get("blueprint")
            if not blueprint:
                return {"status": "error", "message": "blueprint dict is required"}
            try:
                result = provider.install_blueprint(blueprint, args.get("env") or {})
                return {"status": "success", "skill_id": result.skill_id,
                        "installed_at": result.installed_at,
                        "blueprint_saved_at": result.blueprint_saved_at}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        if action == "uninstall":
            skill_id = args.get("skill_id")
            if not skill_id:
                return {"status": "error", "message": "skill_id is required"}
            removed = provider.uninstall(skill_id)
            return {"status": "success" if removed else "not_found", "skill_id": skill_id}

        if action == "test":
            skill_id = args.get("skill_id")
            if not skill_id:
                return {"status": "error", "message": "skill_id is required"}
            result = provider.test(skill_id)
            return {"status": "success", "skill_id": result.skill_id,
                    "passed": result.passed, "output": result.output, "error": result.error}

        if action == "list_installed":
            from app.config.paths import get_memory_path
            import pathlib, json as _json
            tools_file = pathlib.Path(get_memory_path()) / "config" / "dynamic_tools.json"
            if not tools_file.exists():
                return {"status": "success", "tools": [], "count": 0}
            data = _json.loads(tools_file.read_text())
            tools = [{"name": t.get("name"), "category": t.get("category"),
                      "danger_level": t.get("danger_level"), "created_by": t.get("created_by"),
                      "version": t.get("version")} for t in data.get("tools", [])]
            return {"status": "success", "tools": tools, "count": len(tools)}

        # Help menu
        return {
            "status": "help",
            "actions": {
                "catalog":           "List available blueprints — params: filter?{category,tags,query}",
                "get":               "Full blueprint detail — params: skill_id",
                "search":            "Search by name/description/tag — params: query",
                "install":           "Render template + install — params: skill_id, env?",
                "install_blueprint": "Install agent-provided blueprint — params: blueprint, env?",
                "uninstall":         "Remove from personal layer — params: skill_id",
                "test":              "Run test_args and verify — params: skill_id",
                "list_installed":    "List tools in dynamic_tools.json",
            },
            "external_adoption": (
                "To install an external tool as a skill: dispatch an agent with "
                "docs/skills/skill_installer_prompt.md + the target URL/repo. "
                "The agent generates a blueprint and calls action='install_blueprint'."
            ),
        }

    async def _execute_role_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """List roles as a compact index — id, name, purpose, capabilities only."""
        roles = self._role_manager.list_roles()
        return {
            "roles": roles,
            "count": len(roles),
            "hint": "Use role(action='get', role_id='...') for full spec including system_prompt and policy.",
        }

    async def _execute_role_get(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Get a role config by ID."""
        role_id = args.get("role_id")
        if not role_id:
            return {"status": "error", "message": "Missing role_id"}
        role = self._role_manager.get(role_id)
        if role is None:
            return {"status": "error", "message": f"Role '{role_id}' not found"}
        # Truncate system_prompt by default — it can be several KB
        include_full_prompt = args.get("include_full_prompt", False)
        result = dict(role)
        sp = result.get("system_prompt") or ""
        if sp and not include_full_prompt and len(sp) > 500:
            result["system_prompt"] = sp[:500] + "…"
            result["system_prompt_truncated"] = True
            result["hint"] = "system_prompt truncated. Pass include_full_prompt=true to get the full text."
        return result

    # ── LLM Configuration Tools ──────────────────────────────────────

    # ========================================================================
    # Generic Config Tool
    # ========================================================================

    def _load_config_file(self, path: str) -> Dict[str, Any]:
        """Load a JSON config file from disk"""
        import json

        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _save_config_file(self, path: str, data: Dict[str, Any]) -> None:
        """Save a JSON config file to disk"""
        import json

        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")

    def _resolve_path(self, config: Dict[str, Any], path: str) -> Any:
        """Navigate dot-notation path into a nested dict. Raises KeyError on miss."""
        current = config
        for key in path.split("."):
            if isinstance(current, dict):
                current = current[key]
            else:
                raise KeyError(key)
        return current

    def _set_path(self, config: Dict[str, Any], path: str, value: Any) -> None:
        """Set a value at a dot-notation path, creating intermediate dicts as needed."""
        keys = path.split(".")
        current = config
        for key in keys[:-1]:
            if key not in current or not isinstance(current[key], dict):
                current[key] = {}
            current = current[key]
        current[keys[-1]] = value

    def _matches_sensitive(self, path: str, patterns: List[str]) -> bool:
        """Check if a dot-path matches any sensitive key pattern (supports * wildcards)."""
        import fnmatch

        for pattern in patterns:
            if fnmatch.fnmatch(path, pattern):
                return True
        return False

    def _redact_sensitive(
        self, config: Any, sensitive_keys: List[str], prefix: str = ""
    ) -> Any:
        """Deep-copy config with sensitive values redacted."""
        if isinstance(config, dict):
            result = {}
            for k, v in config.items():
                full_path = f"{prefix}.{k}" if prefix else k
                if self._matches_sensitive(full_path, sensitive_keys):
                    result[k] = "***REDACTED***" if isinstance(v, str) else v
                else:
                    result[k] = self._redact_sensitive(v, sensitive_keys, full_path)
            return result
        elif isinstance(config, list):
            return [
                self._redact_sensitive(item, sensitive_keys, prefix) for item in config
            ]
        return config

    def _on_llm_config_change(self) -> None:
        """Hook called after LLM config is modified — resets pipeline and reloads resource manager."""
        try:
            if hasattr(self, "scheduler") and hasattr(self.scheduler, "executor"):
                self.scheduler.executor.reset_pipeline()
        except Exception:
            pass  # non-critical
        self._on_resource_pool_config_change()

    def _on_resource_pool_config_change(self) -> None:
        """Hook called after resource pool config is modified — reloads resource manager."""
        try:
            if hasattr(self, "scheduler") and hasattr(self.scheduler, "executor"):
                executor = self.scheduler.executor
                if (
                    hasattr(executor, "_resource_manager")
                    and executor._resource_manager
                ):
                    executor._resource_manager.reload_config()
        except Exception:
            pass  # non-critical

    def _on_tool_catalog_change(self) -> None:
        """Hook called after capability_catalog config is modified — no in-memory state to reload."""
        pass  # capability_catalog.json is read on each capability-resolution call; no cache to invalidate

    def _on_agentic_tools_change(self) -> None:
        """Hook called after agentic_tools config is modified — reloads tool registry."""
        try:
            if hasattr(self, "scheduler") and hasattr(self.scheduler, "executor"):
                executor = self.scheduler.executor
                if hasattr(executor, "_tool_registry") and executor._tool_registry:
                    from app.scheduler.capability_registry import CapabilityRegistry

                    executor._tool_registry = CapabilityRegistry()
                    executor._tool_registry.set_memory_service(self.memory_service)
                    self.logger.info("Agentic tools config reloaded")
        except Exception:
            pass  # non-critical

    def _on_agentic_prompts_change(self) -> None:
        """Hook called after agentic_prompts config is modified — reloads prompt manager."""
        try:
            if hasattr(self, "scheduler") and hasattr(self.scheduler, "executor"):
                executor = self.scheduler.executor
                if (
                    hasattr(executor, "_planning_manager")
                    and executor._planning_manager
                ):
                    from app.scheduler.planning_prompt_manager import (
                        PlanningPromptManager,
                    )

                    executor._planning_manager = PlanningPromptManager()
                    self.logger.info("Agentic prompts config reloaded")
        except Exception:
            pass  # non-critical

    def _on_scheduler_config_change(self) -> None:
        """Hook called after scheduler config is modified — reseeds default tasks."""
        try:
            if hasattr(self, "scheduler"):
                self.scheduler.reseed_default_tasks()
        except Exception:
            pass  # non-critical

    def _on_notifications_config_change(self) -> None:
        """Hook called after notifications config is modified — reloads all push adapters."""
        try:
            if hasattr(self, "_push_manager"):
                self._push_manager.reload()
        except Exception:
            pass  # non-critical

    async def _execute_config(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch config actions: help, get, set."""
        action = args.get("action")
        module_name = args.get("module")

        # --- sync_local_models ---
        if action == "sync_local_models":
            resource_id = args.get("path") or module_name or "lmstudio"
            try:
                rm = self.scheduler.executor._resource_manager
                synced = rm.sync_local_server_models(resource_id)
                statuses = rm.get_status()
                entries = {rid: statuses[rid] for rid in synced if rid in statuses}
                return {
                    "status": "success",
                    "server": resource_id,
                    "synced_count": len(synced),
                    "entries": entries,
                }
            except Exception as e:
                return {"status": "error", "message": str(e)}

        # --- resource pool actions ---
        if action == "resource_add" or action == "resource_edit":
            return await self._execute_resource_add_or_edit(args, edit=(action == "resource_edit"))
        if action == "resource_status":
            return await self._execute_resource_pool_status({})
        if action == "resource_approve":
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Parameter 'resource_id' is required."}
            return await self._execute_resource_pool_approve({"resource_id": resource_id})
        if action == "resource_revoke":
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Parameter 'resource_id' is required."}
            return await self._execute_resource_pool_revoke({"resource_id": resource_id})
        if action == "resource_smoke_test":
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Parameter 'resource_id' is required."}
            return await self._execute_resource_pool_smoke_test(args)
        if action == "resource_chat":
            return await self._execute_resource_chat(args)
        if action == "llm_models":
            resource_id = args.get("resource_id")
            if not resource_id:
                return {"status": "error", "message": "Parameter 'resource_id' is required."}
            return await self._execute_llm_list_available_models({"resource_id": resource_id})
        if action == "registry_refresh":
            return await self._execute_registry_refresh()

        # --- embedding pool ---
        if action == "embedding_pool_status":
            try:
                from app.memory.embedding_pool import get_embedding_pool
                pool = get_embedding_pool()
                return {"status": "success", "resources": pool.list_resources()}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        # --- custom tool management ---
        if action in ("capability_list", "capability_get", "capability_add", "capability_remove"):
            return await self._execute_tool_manage(action, args)

        # --- doctor / healer ---
        if action == "doctor":
            return await self._execute_config_doctor({})
        if action == "doctor_context_probe":
            return await self._execute_config_doctor_context_probe(args)
        if action in ("doctor_improve", "doctor_apply"):
            return await self._execute_config_healer(args)

        # --- eval actions ---
        if action == "doctor_eval_run":
            return await self._execute_doctor_eval_run(args)
        if action == "doctor_eval_history":
            return await self._execute_doctor_eval_history(args)
        if action == "doctor_eval_summary":
            return await self._execute_doctor_eval_summary(args)
        if action == "doctor_health":
            return await self._execute_doctor_health(args)
        if action == "doctor_mcp_surface":
            return await self._execute_config_doctor_mcp_surface(args)
        # backward-compat aliases for pre-eval-engine actions
        if action == "doctor_smoke_history":
            return await self._execute_doctor_eval_history(args)
        if action == "doctor_mcp_surface_eval":
            return await self._execute_doctor_eval_run(args)

        # --- modules list ---
        if action == "modules":
            modules = {}
            for name, meta in self._config_modules.items():
                modules[name] = {
                    "description": meta["description"],
                    "file": meta["file"],
                }
            return {"status": "success", "modules": modules}

        # --- help ---
        if action == "help" or not action:
            if not module_name:
                # List all modules
                modules = {}
                for name, meta in self._config_modules.items():
                    modules[name] = {
                        "description": meta["description"],
                        "file": meta["file"],
                    }
                return {
                    "status": "success",
                    "modules": modules,
                    "actions": {
                        "get":                   "Read config — params: module, path?",
                        "set":                   "Write config — params: module, path, value",
                        "list":                  "Show config structure — params: module",
                        "delete":                "Remove config key — params: module, path",
                        "validate":              "Validate config — params: module",
                        "modules":               "List all config modules",
                        "sync_local_models":     "Sync models from local server — params: resource_id",
                        "resource_status":       "List all LLM resource-pool entries + approval state (use this for 'show resources in pool'). This is the local pool; when the ai-credential-manager is configured the reply adds resource_manager{} pointing at the authoritative catalog",
                        "resource_add":          "Add a new resource — params: resource_id, type, provider, base_url, model, tier, context_limit, output_limit, input_limit?, ...",
                        "resource_edit":         "Edit an existing resource — params: resource_id + any fields to update",
                        "resource_approve":      "Approve a resource — params: resource_id",
                        "resource_revoke":       "Revoke a resource — params: resource_id",
                        "resource_smoke_test":   "Run agentic smoke checks — required: resource_id; optional: role_id, dynamic_goal, dynamic_available_tools, dynamic_expected_tool, dynamic_planning_prompt, dynamic_system_prompt, debug_artifact, issue_note",
                        "resource_chat":         "Ask one or several pool models the same question and get each answer back (keys stay in MoJo; quota and rate limits are enforced) — params: message, system_prompt?, provider? (e.g. openrouter), models? (how many distinct models, default 1), resource_ids? (pin exact resources), tier? (free|free_api, default free_api), max_data_scope? (local_host|own_network|third_party, default own_network), max_tokens?",
                        "llm_models":            "List live models from server — params: resource_id",
                        "registry_refresh":      "Refresh public model registry cache (LiteLLM + OpenRouter) — auto-populates context/token limits for known models",
                        "capability_list":       "List tool capabilities (system built-ins + user custom) — NOT the LLM resource pool",
                        "capability_get":        "Get full capability definition — params: tool_name",
                        "capability_add":        "Register a custom capability to personal layer — params: tool_name, description, parameters?, executor?, danger_level?, category?",
                        "capability_remove":     "Remove a user-created capability — params: tool_name (system capabilities are protected)",
                        "doctor":                "Full config pre-flight report",
                        "doctor_context_probe":  "Run cached empirical context-limit discovery script — params: resource_id? | all_enabled_local? | ladder? | connect_timeout? | read_timeout?",
                        "doctor_improve":        "Suggest config improvements from runtime data (benchmark history, failure patterns) — no changes written",
                        "doctor_apply":          "Apply auto-safe config improvements — params: auto_only? (default true; false applies all suggestions)",
                        "doctor_eval_run":       "Run eval suite or scenario — params: resource_id, suite? | scenario_id?, repeats?, tool_schema_mode?, integration_checks?, store_result?",
                        "doctor_eval_history":   "Query eval history — params: resource_id?, suite?, scenario_id?, category?, limit?",
                        "doctor_eval_summary":   "Capability summary for a resource — params: resource_id, window_days?",
                        "doctor_health":         "System health check — config validity, endpoint reachability, backend status",
                        "preflight":             "Check system dependencies and MCP tool installation status (use scripts/preflight.py for interactive install)",
                    },
                    "example": 'config(action="resource_status")',
                }
            # Show specific module structure
            if module_name not in self._config_modules:
                return {
                    "status": "error",
                    "message": f"Unknown module '{module_name}'. Available: {list(self._config_modules.keys())}",
                }
            meta = self._config_modules[module_name]
            try:
                data = self._load_config_file(meta["file"])
                redacted = self._redact_sensitive(data, meta.get("sensitive_keys", []))
                return {
                    "status": "success",
                    "module": module_name,
                    "description": meta["description"],
                    "file": meta["file"],
                    "current_config": redacted,
                }
            except Exception as e:
                return {"status": "error", "message": f"Failed to load config: {e}"}

        # --- get / set require a module ---
        if not module_name:
            return {
                "status": "error",
                "message": "Parameter 'module' is required for get/set actions.",
            }
        if module_name not in self._config_modules:
            return {
                "status": "error",
                "message": f"Unknown module '{module_name}'. Available: {list(self._config_modules.keys())}",
            }
        meta = self._config_modules[module_name]

        # --- get ---
        if action == "get":
            try:
                from app.config.config_loader import load_layered_json_config
                data = load_layered_json_config(meta["file"])
                path = args.get("path")
                if path:
                    try:
                        value = self._resolve_path(data, path)
                        if self._matches_sensitive(path, meta.get("sensitive_keys", [])):
                            value = "***REDACTED***"
                        return {
                            "status": "success",
                            "module": module_name,
                            "path": path,
                            "value": value,
                        }
                    except KeyError:
                        return {
                            "status": "error",
                            "message": f"Path '{path}' not found in {module_name} config.",
                        }
                else:
                    # No path — return top-level keys with type hints only.
                    # Full values can be large (llm_config has many model defs).
                    redacted = self._redact_sensitive(data, meta.get("sensitive_keys", []))
                    preview = {}
                    for k, v in redacted.items():
                        if isinstance(v, dict):
                            preview[k] = f"{{object, {len(v)} keys}}"
                        elif isinstance(v, list):
                            preview[k] = f"[list, {len(v)} items]"
                        elif isinstance(v, str) and len(v) > 120:
                            preview[k] = v[:120] + "…"
                        else:
                            preview[k] = v
                    return {
                        "status": "success",
                        "module": module_name,
                        "config": preview,
                        "keys": preview,  # backward-compat alias
                        "hint": f"Use path='<key>' to get the full value. E.g. config(action='get', module='{module_name}', path='<key>')",
                    }
            except Exception as e:
                return {"status": "error", "message": f"Failed to load config: {e}"}

        # --- set ---
        if action == "set":
            path = args.get("path")
            if not path:
                return {
                    "status": "error",
                    "message": "Parameter 'path' is required for action=set.",
                }
            if "value" not in args:
                return {
                    "status": "error",
                    "message": "Parameter 'value' is required for action=set.",
                }
            value = args["value"]
            validate = args.get("validate", True)

            try:
                from app.config.config_loader import (
                    load_layered_json_config,
                    load_runtime_layer,
                    save_runtime_config,
                )

                # Read merged config for old_value + validation context
                merged = load_layered_json_config(meta["file"])
                try:
                    old_value = self._resolve_path(merged, path)
                except KeyError:
                    old_value = None

                # Smart validation: LLM model changes on openai-compatible providers
                if module_name == "llm" and validate and _is_llm_model_path(path):
                    parts = path.split(".")
                    if len(parts) >= 2:
                        interface_name = parts[1]
                        iface = merged.get("api_models", {}).get(interface_name, {})
                        if iface.get("provider") == "openai":
                            result = await self._validate_model_available(
                                base_url=iface["base_url"],
                                model=value,
                                api_key=iface.get("api_key"),
                            )
                            if result["error"]:
                                return {
                                    "status": "error",
                                    "message": f"Validation failed: {result['error']}",
                                }
                            if not result["available"]:
                                return {
                                    "status": "error",
                                    "message": f"Model '{value}' is not loaded in the server.",
                                    "available_models": result["models"],
                                }

                # Apply change to runtime layer only (never touch codebase default)
                runtime_data = load_runtime_layer(meta["file"])
                self._set_path(runtime_data, path, value)
                runtime_path = save_runtime_config(meta["file"], runtime_data)

                # Fire change hook
                if meta.get("on_change"):
                    meta["on_change"]()

                # Broadcast config_changed event
                asyncio.create_task(self._sse_notifier.broadcast({
                    "event_type": "config_changed",
                    "module": module_name,
                    "path": path,
                    "old_value": old_value,
                    "new_value": value,
                    "severity": "info",
                    "title": f"Config {module_name}.{path} updated",
                }))

                return {
                    "status": "success",
                    "module": module_name,
                    "path": path,
                    "old_value": old_value,
                    "new_value": value,
                    "saved_to": runtime_path,
                    "message": f"Updated {module_name}.{path}: {old_value!r} -> {value!r} (runtime layer)",
                }
            except Exception as e:
                return {"status": "error", "message": f"Failed to set config: {e}"}

        if action == "delete":
            path = args.get("path")
            if not path:
                return {
                    "status": "error",
                    "message": "Parameter 'path' is required for action=delete.",
                }
            try:
                from app.config.config_loader import (
                    load_layered_json_config,
                    load_runtime_layer,
                    save_runtime_config,
                )

                merged = load_layered_json_config(meta["file"])
                try:
                    old_value = self._resolve_path(merged, path)
                except KeyError:
                    return {
                        "status": "error",
                        "message": f"Path '{path}' not found in config.",
                    }

                # Delete from runtime layer only
                runtime_data = load_runtime_layer(meta["file"])
                parts = path.split(".")
                target = runtime_data
                for part in parts[:-1]:
                    if part not in target:
                        return {
                            "status": "error",
                            "message": f"Path '{path}' not found in runtime layer — nothing to delete.",
                        }
                    target = target[part]
                key = parts[-1]
                if key not in target:
                    return {
                        "status": "error",
                        "message": f"Key '{key}' not found in runtime layer at '{'.'.join(parts[:-1])}' — nothing to delete.",
                    }
                del target[key]
                runtime_path = save_runtime_config(meta["file"], runtime_data)

                if meta.get("on_change"):
                    meta["on_change"]()

                # Broadcast config_changed event
                asyncio.create_task(self._sse_notifier.broadcast({
                    "event_type": "config_changed",
                    "module": module_name,
                    "path": path,
                    "action": "delete",
                    "old_value": old_value,
                    "severity": "info",
                    "title": f"Config {module_name}.{path} deleted",
                }))

                return {
                    "status": "success",
                    "module": module_name,
                    "path": path,
                    "deleted_value": old_value,
                    "saved_to": runtime_path,
                    "message": f"Deleted {module_name}.{path} from runtime layer",
                }
            except Exception as e:
                return {"status": "error", "message": f"Failed to delete config: {e}"}

        return {
            "status": "error",
            "message": f"Unknown action '{action}'. Use: help, get, set, delete.",
        }

    # ========================================================================
    # LLM Server Discovery (kept separate — queries external service)
    # ========================================================================

    async def _validate_model_available(
        self, base_url: str, model: str, api_key: str | None = None
    ) -> Dict[str, Any]:
        """Query an OpenAI-compatible /models endpoint to check if a model is loaded.

        Returns dict with keys: available (bool), models (list of model IDs), error (str|None)
        """
        import json as _json
        import urllib.request
        import urllib.error

        url = f"{base_url.rstrip('/')}/models"
        req = urllib.request.Request(url, method="GET")
        if api_key:
            req.add_header("Authorization", f"Bearer {api_key}")

        def _fetch():
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status != 200:
                        return {
                            "available": False,
                            "models": [],
                            "error": f"Server returned HTTP {resp.status}",
                        }
                    data = _json.loads(resp.read().decode())
                    model_ids = [m.get("id", "") for m in data.get("data", [])]
                    return {
                        "available": model in model_ids,
                        "models": model_ids,
                        "error": None,
                    }
            except Exception as e:
                return {
                    "available": False,
                    "models": [],
                    "error": f"Failed to query models endpoint: {e}",
                }

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _fetch)

    async def _execute_llm_list_available_models(
        self, args: Dict[str, Any]
    ) -> Dict[str, Any]:
        """List models available in an OpenAI-compatible server"""
        try:
            from app.config.config_loader import load_layered_json_config
            llm_config = load_layered_json_config(self._config_modules["llm"]["file"])
            interface_name = args.get("interface_name") or llm_config.get(
                "default_interface"
            )
            api_models = llm_config.get("api_models", {})

            if interface_name not in api_models:
                return {
                    "status": "error",
                    "message": f"Interface '{interface_name}' not found. Available: {list(api_models.keys())}",
                }

            iface = api_models[interface_name]
            openai_compatible_providers = {"openai", "openai-compatible", "local_api", "deepseek", "groq", "deepinfra", "xai", "lmstudio"}
            if iface.get("provider") not in openai_compatible_providers and not iface.get("base_url"):
                return {
                    "status": "error",
                    "message": f"Interface '{interface_name}' uses provider '{iface.get('provider')}', which does not support OpenAI-compatible model listing.",
                }

            result = await self._validate_model_available(
                base_url=iface["base_url"],
                model="",  # not checking a specific model
                api_key=iface.get("api_key"),
            )
            if result["error"]:
                return {"status": "error", "message": result["error"]}

            return {
                "status": "success",
                "interface": interface_name,
                "base_url": iface["base_url"],
                "models": result["models"],
                "count": len(result["models"]),
            }
        except Exception as e:
            return {"status": "error", "message": f"Failed to list models: {e}"}

    # ========================================================================
    # Hub Dispatchers
    # ========================================================================

    async def _execute_memory(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Memory management hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "memory",
            "actions": {
                "end_conversation": "Archive current conversation topic",
                "list_conversations": "Recent conversation history — params: limit?",
                "remove_conversation": "Delete a conversation message — params: id",
                "remove_conversations": "Bulk delete recent conversations — params: count",
                "add_documents": "Add reference material — params: documents",
                "list_documents": "Recent documents — params: limit?",
                "remove_document": "Delete a document — params: id",
                "stats": "Memory tier statistics",
                "toggle_multi_model": "Switch embedding mode — params: enabled",
            },
            "example": 'memory(action="list_conversations", limit=5)',
        }

        if not action or action == "help":
            return HELP

        if action == "end_conversation":
            return await self._execute_end_conversation({})
        elif action == "list_conversations":
            return await self._execute_list_recent_conversations({"limit": args.get("limit", 10)})
        elif action == "remove_conversation":
            id_ = args.get("id")
            if not id_:
                return {"status": "error", "message": "Parameter 'id' is required."}
            return await self._execute_remove_conversation_message({"message_id": id_})
        elif action == "remove_conversations":
            count = args.get("count")
            if not count:
                return {"status": "error", "message": "Parameter 'count' is required."}
            return await self._execute_remove_recent_conversations({"count": count})
        elif action == "add_documents":
            docs = args.get("documents")
            if not docs:
                return {"status": "error", "message": "Parameter 'documents' is required."}
            return await self._execute_add_documents({"documents": docs})
        elif action == "list_documents":
            return await self._execute_list_recent_documents({"limit": args.get("limit", 10)})
        elif action == "remove_document":
            id_ = args.get("id")
            if not id_:
                return {"status": "error", "message": "Parameter 'id' is required."}
            return await self._execute_remove_document({"document_id": id_})
        elif action == "stats":
            return await self._execute_get_memory_stats({})
        elif action == "toggle_multi_model":
            enabled = args.get("enabled")
            if enabled is None:
                return {"status": "error", "message": "Parameter 'enabled' is required."}
            return await self._execute_toggle_multi_model({"enabled": enabled})
        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_knowledge(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Knowledge hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "knowledge",
            "actions": {
                "list_repos": "List registered repos",
                "add_repo": "Register a repo — params: name, url, ssh_key_path, branch?",
                "get_file": "Read file from repo — params: repo, path, git_hash?",
            },
            "example": 'knowledge(action="list_repos")',
        }

        if not action or action == "help":
            return HELP

        if action == "list_repos":
            return await self._execute_knowledge_list_repos({})
        elif action == "add_repo":
            for param in ("name", "url", "ssh_key_path"):
                if not args.get(param):
                    return {"status": "error", "message": f"Parameter '{param}' is required."}
            return await self._execute_knowledge_add_repo({
                "repo_name": args["name"],
                "repo_url": args["url"],
                "ssh_key_path": args["ssh_key_path"],
                "branch": args.get("branch", "main"),
            })
        elif action == "get_file":
            for param in ("repo", "path"):
                if not args.get(param):
                    return {"status": "error", "message": f"Parameter '{param}' is required."}
            return await self._execute_knowledge_get_file({
                "repo_name": args["repo"],
                "file_path": args["path"],
                "git_hash": args.get("git_hash"),
            })
        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_project(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Project hub dispatcher. Thin wrapper over app/scheduler/project_tracker.py
        — the single implementation also used by CapabilityRegistry's
        project_* tools (reachable only from inside this scheduler's own
        dispatch loop). This hub is the externally-reachable twin, so a
        human, this assistant, or any MCP client (including a remote
        opencode/herdr session) sees the same project state."""
        from app.scheduler import project_tracker as pt

        action = args.get("action")

        HELP = {
            "tool": "project",
            "actions": {
                "list": "List every tracked project",
                "get": "Full detail for one project — params: project_id",
                "create": "Create a project — params: project_id, name, goal, owner_role_id?",
                "add_item": "Add a checklist item — params: project_id, item_id, kind, title, status?, notes?",
                "update_item_status": "Update a checklist item — params: project_id, item_id, status, notes?, task_id?",
                "set_current_state": "Set the short 'as of now' status summary — params: project_id, current_state",
                "set_category": "Set portfolio classification — params: project_id, category",
                "set_workspace": "Link a coding-agent workspace — params: project_id, git_url, project_label",
                "archive": "Mark a project archived — params: project_id, reason?",
            },
            "example": 'project(action="list")',
        }

        if not action or action == "help":
            return HELP

        try:
            if action == "list":
                # Compact index rows only -- the full to_dict() per project
                # (every item, every note) hit 96-109K chars with just 10
                # projects in real use 2026-10-03, contributing to a
                # calling task choking its own context and timing out.
                # Use action='get' for one project's full detail, same
                # convention as RoleManager.list_roles() vs .get(role_id).
                projects = []
                for p in pt.list_projects():
                    total = len(p.items)
                    done = sum(1 for it in p.items if it.status == "done")
                    projects.append({
                        "id": p.id, "name": p.name, "status": p.status,
                        "category": p.category, "owner_role_id": p.owner_role_id,
                        "current_state": p.current_state,
                        "items_done": f"{done}/{total}",
                    })
                return {"projects": projects}
            elif action == "get":
                project_id = args.get("project_id")
                if not project_id:
                    return {"status": "error", "message": "Parameter 'project_id' is required."}
                project = pt.load_project(project_id)
                if project is None:
                    return {"status": "error", "message": f"Project {project_id!r} not found."}
                return project.to_dict()
            elif action == "create":
                for param in ("project_id", "name", "goal"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.create_project(
                    args["project_id"], args["name"], args["goal"],
                    owner_role_id=args.get("owner_role_id"),
                )
                return project.to_dict()
            elif action == "add_item":
                for param in ("project_id", "item_id", "kind", "title"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.add_item(
                    args["project_id"], args["item_id"], args["kind"], args["title"],
                    status=args.get("status", "todo"), notes=args.get("notes"),
                )
                return project.to_dict()
            elif action == "update_item_status":
                for param in ("project_id", "item_id", "status"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.update_item_status(
                    args["project_id"], args["item_id"], args["status"],
                    notes=args.get("notes"), task_id=args.get("task_id"),
                )
                return project.to_dict()
            elif action == "set_current_state":
                for param in ("project_id", "current_state"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.set_current_state(args["project_id"], args["current_state"])
                return project.to_dict()
            elif action == "set_category":
                for param in ("project_id", "category"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.set_category(args["project_id"], args["category"])
                return project.to_dict()
            elif action == "set_workspace":
                for param in ("project_id", "git_url", "project_label"):
                    if not args.get(param):
                        return {"status": "error", "message": f"Parameter '{param}' is required."}
                project = pt.set_workspace(args["project_id"], args["git_url"], args["project_label"])
                return project.to_dict()
            elif action == "archive":
                project_id = args.get("project_id")
                if not project_id:
                    return {"status": "error", "message": "Parameter 'project_id' is required."}
                project = pt.archive_project(project_id, reason=args.get("reason"))
                return project.to_dict()
            else:
                return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}
        except ValueError as e:
            return {"status": "error", "message": str(e)}

    async def _execute_scheduler_hub(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Scheduler hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "scheduler",
            "actions": {
                "add":            "Schedule a task — params: task_id, type, goal, cron?, priority?, role_id?, ...",
                "list":           "List tasks — params: status?, priority?, limit?",
                "get":            "Task detail — params: task_id",
                "remove":         "Remove a task — params: task_id",
                "purge":          "Bulk remove old tasks — params: before_date?",
                "cleanup":        "Kill zombies + archive stale failed tasks — params: zombie_minutes?(default 120), failed_days?(default 7), dry_run?(default false)",
                "status":         "Daemon + queue stats",
                "daemon_start":   "Start the scheduler daemon",
                "daemon_stop":    "Stop the scheduler daemon",
                "daemon_restart": "Restart the scheduler daemon — reloads core .py modules by default so code changes take effect (pass reload_modules=false for fast restart without reload)",
                "list_tools":     "Tools available to scheduled agents",
                "runs":           "Run history ledger (every run, any outcome) — params: task_id?, limit?(default 20), summary?(true = per-task counts, last success, last error), hours?(summary window, default 168)",
            },
            "note": "To reply to a waiting task use reply_to_task(task_id=..., reply=...) directly.",
            "example": 'scheduler(action="list", status="waiting_for_input")',
        }

        if not action or action == "help":
            if not action:
                return {
                    **HELP,
                    "error": "Missing required parameter: 'action'",
                    "you_called": "scheduler()",
                    "fix": 'scheduler(action="list")  # to list tasks',
                }
            return HELP

        if action == "add":
            # Normalise hub params → internal format
            add_args = dict(args)
            # 'type' → 'task_type'
            if "task_type" not in add_args or not add_args.get("task_type"):
                add_args["task_type"] = add_args.get("type")
            # 'goal' → config.goal; 'role_id' → config.role_id
            config = add_args.get("config") or {}
            if not isinstance(config, dict):
                config = {}
            if add_args.get("goal") and "goal" not in config:
                config["goal"] = add_args["goal"]
            if add_args.get("role_id") and "role_id" not in config:
                config["role_id"] = add_args["role_id"]
            if add_args.get("available_tools") and "available_tools" not in config:
                config["available_tools"] = add_args["available_tools"]
            if add_args.get("max_iterations") and "max_iterations" not in config:
                config["max_iterations"] = add_args["max_iterations"]
            if add_args.get("deadline_review") is not None and "deadline_review" not in config:
                config["deadline_review"] = bool(add_args["deadline_review"])
            if add_args.get("pinned_resource") and "pinned_resource" not in config:
                config["pinned_resource"] = add_args["pinned_resource"]
            # max_duration_seconds was accepted by _execute_scheduler_add_task's
            # config-popping logic (see its "Extract max_duration_seconds..."
            # comment) but never reachable through this hub — silently dropped
            # whenever passed as a scheduler(action="add", ...) kwarg. Found live
            # 2026-07-30 dispatching a coding_agent task that needed a longer
            # budget than the 600s default.
            if add_args.get("max_duration_seconds") is not None and "max_duration_seconds" not in config:
                try:
                    config["max_duration_seconds"] = int(add_args["max_duration_seconds"])
                except (TypeError, ValueError):
                    return {
                        "status": "error",
                        "message": f"'max_duration_seconds' must be an integer, got {add_args['max_duration_seconds']!r}",
                    }
            # Sandbox/project targeting — see project_registry.py. project_label is
            # the preferred form ("agent+stack+repo", e.g. "opencode+python+mcp-buffer");
            # it resolves to a git_url automatically and avoids hardcoding server_id.
            for _key in ("project_label", "repo", "git_url", "server_id",
                         "sandbox_required", "sandbox_backend", "sandbox_name", "working_dir",
                         "prepare_hook", "hook_params", "post_task_hook", "post_task_hook_params"):
                if add_args.get(_key) is not None and _key not in config:
                    config[_key] = add_args[_key]
            add_args["config"] = config
            # Map 'cron' shorthand → 'cron_expression' expected by _execute_scheduler_add_task
            if add_args.get("cron") and "cron_expression" not in add_args:
                add_args["cron_expression"] = add_args["cron"]
            return await self._execute_scheduler_add_task(add_args)
        elif action == "list":
            return await self._execute_scheduler_list_tasks(args)
        elif action == "get":
            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "Parameter 'task_id' is required."}
            return await self._execute_scheduler_get_task({"task_id": task_id})
        elif action == "remove":
            task_id = args.get("task_id")
            if not task_id:
                return {"status": "error", "message": "Parameter 'task_id' is required."}
            return await self._execute_scheduler_remove_task({"task_id": task_id})
        elif action == "purge":
            return await self._execute_scheduler_purge_tasks({"before_date": args.get("before_date")})
        elif action == "cleanup":
            return await self._execute_scheduler_cleanup(args)
        elif action == "status":
            return await self._execute_scheduler_daemon_status({})
        elif action == "daemon_start":
            return await self._execute_scheduler_start_daemon({})
        elif action == "daemon_stop":
            return await self._execute_scheduler_stop_daemon({})
        elif action == "daemon_restart":
            return await self._execute_scheduler_restart_daemon({})
        elif action == "list_tools":
            return await self._execute_scheduler_list_assistant_tools({})
        elif action == "runs":
            return await self._execute_scheduler_runs(args)
        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_dream(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Dream hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "dream",
            "actions": {
                "process":        "Run dreaming pipeline — params: conversation_id, quality?",
                "list":           "List dreaming archives",
                "get":            "Retrieve archive — params: conversation_id, version?",
                "upgrade":        "Quality upgrade — params: conversation_id, target_quality",
                "distill_inbox":  "Run inbox distillation for a date — params: date? (YYYY-MM-DD, default yesterday)",
            },
            "example": 'dream(action="list")',
        }

        if not action or action == "help":
            return HELP

        if action == "process":
            conv_id = args.get("conversation_id")
            if not conv_id:
                return {"status": "error", "message": "Parameter 'conversation_id' is required."}
            return await self._execute_dreaming_process({
                "conversation_id": conv_id,
                "quality": args.get("quality"),
            })
        elif action == "list":
            return await self._execute_dreaming_list_archives({})
        elif action == "get":
            conv_id = args.get("conversation_id")
            if not conv_id:
                return {"status": "error", "message": "Parameter 'conversation_id' is required."}
            return await self._execute_dreaming_get_archive({
                "conversation_id": conv_id,
                "version": args.get("version"),
            })
        elif action == "upgrade":
            for param in ("conversation_id", "target_quality"):
                if not args.get(param):
                    return {"status": "error", "message": f"Parameter '{param}' is required."}
            return await self._execute_dreaming_upgrade_quality({
                "conversation_id": args["conversation_id"],
                "target_quality": args["target_quality"],
            })
        elif action == "distill_inbox":
            return await self._execute_dreaming_distill_inbox(args)
        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_dialog(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Dialog hub — direct conversational access to a role."""
        from app.scheduler.role_chat import RoleChatSession, list_chat_sessions

        action = args.get("action", "chat")
        role_id = args.get("role_id", "")

        HELP = {
            "tool": "dialog",
            "actions": {
                "chat":     "Talk to a role — params: role_id, message, session_id?",
                "history":  "View session history — params: role_id, session_id?",
                "sessions": "List all sessions for a role — params: role_id",
            },
            "example": 'dialog(action="chat", role_id="researcher", message="What did you find about Trivy?")',
            "note": "The role will NOT accept new task assignments in chat mode. Use scheduler for that.",
        }

        if not action or action == "help":
            return HELP

        if not role_id:
            return {"status": "error", "message": "Parameter 'role_id' is required."}

        if action == "chat":
            message = args.get("message", "")
            if not message:
                return {"status": "error", "message": "Parameter 'message' is required for chat action."}

            session = RoleChatSession(
                role_id=role_id,
                session_id=args.get("session_id"),
            )

            # Pass ResourceManager if available via scheduler executor
            rm = None
            try:
                executor = getattr(self.scheduler, "executor", None)
                if executor is not None:
                    rm = executor._get_resource_manager()
            except Exception:
                pass

            result = await session.exchange(message=message, resource_manager=rm)
            return result

        elif action == "history":
            session_id = args.get("session_id")
            session = RoleChatSession(role_id=role_id, session_id=session_id)
            data = session._load_session()
            return {
                "session_id": data.get("session_id"),
                "role_id": role_id,
                "started_at": data.get("started_at"),
                "last_active": data.get("last_active"),
                "exchanges": data.get("exchanges", []),
                "turn_count": len(data.get("exchanges", [])),
            }

        elif action == "sessions":
            sessions = list_chat_sessions(role_id)
            return {
                "role_id": role_id,
                "sessions": sessions,
                "count": len(sessions),
            }

        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_dreaming_distill_inbox(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Run inbox distillation for a given date (default: yesterday)."""
        from datetime import date, timedelta
        try:
            from app.dreaming.inbox_distillation import run_inbox_distillation
            from app.scheduler.executor import TaskExecutor

            date_str = args.get("date")
            if date_str:
                target_date = date.fromisoformat(date_str)
            else:
                target_date = date.today() - timedelta(days=1)

            quality = args.get("quality", "basic")
            executor = TaskExecutor()
            pipeline = executor._get_dreaming_pipeline(quality)
            result = await run_inbox_distillation(
                target_date=target_date,
                event_log=self._event_log,
                pipeline=pipeline,
                quality_level=quality,
            )
            return {"status": "success", "date": target_date.isoformat(), "result": result}
        except Exception as e:
            return {"status": "error", "message": f"Inbox distillation failed: {e}"}

    async def _execute_agent_hub(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Agent hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "agent",
            "actions": {
                "list_types": "Available agent types",
                "start":      "Start an agent — params: agent_id, type, ...",
                "stop":       "Stop an agent — params: agent_id",
                "status":     "Agent status — params: agent_id",
                "list":       "All running agents",
                "restart":    "Restart an agent — params: agent_id",
                "destroy":    "Destroy an agent — params: agent_id",
                "action":     "Send action to agent — params: agent_id, action, params",
            },
            "note": "For MoJo internal agentic tasks use scheduler(action='add', type='internal_assignment', role_id=...).",
            "example": 'agent(action="list")',
        }

        if not action or action == "help":
            return HELP

        agent_id = args.get("agent_id")

        # Normalise: MCP schema uses 'type' and 'agent_id'; internal methods use 'agent_type' and 'identifier'
        agent_type = args.get("agent_type") or args.get("type")

        # For lifecycle actions that don't require knowing the type up-front,
        # look it up from the registry so callers only need to pass agent_id.
        if not agent_type and agent_id and action in ("stop", "restart", "destroy", "status"):
            found = await self.agent_registry.find_manager_for_agent(agent_id)
            if found:
                agent_type = found[0]
            else:
                return {
                    "status": "error",
                    "message": f"No running agent found with id '{agent_id}'. Use agent(action='list') to see available agents.",
                }

        normalised = {**args, "agent_type": agent_type, "identifier": agent_id}

        if action == "list_types":
            return await self._execute_agent_list_types({})
        elif action == "start":
            return await self._execute_agent_start(normalised)
        elif action == "stop":
            if not agent_id:
                return {"status": "error", "message": "Parameter 'agent_id' is required."}
            return await self._execute_agent_stop(normalised)
        elif action == "status":
            if not agent_id:
                return {"status": "error", "message": "Parameter 'agent_id' is required."}
            return await self._execute_agent_status(normalised)
        elif action == "list":
            return await self._execute_agent_list(normalised)
        elif action == "restart":
            if not agent_id:
                return {"status": "error", "message": "Parameter 'agent_id' is required."}
            return await self._execute_agent_restart(normalised)
        elif action == "destroy":
            if not agent_id:
                return {"status": "error", "message": "Parameter 'agent_id' is required."}
            return await self._execute_agent_destroy(normalised)
        elif action == "action":
            if not agent_id:
                return {"status": "error", "message": "Parameter 'agent_id' is required."}
            raw_params = args.get("params") or {}
            if isinstance(raw_params, str):
                import json as _json
                try:
                    raw_params = _json.loads(raw_params)
                except Exception:
                    raw_params = {}
            sub_action = raw_params.get("action")
            sub_params = {k: v for k, v in raw_params.items() if k != "action"}
            return await self._execute_agent_action({
                "agent_type": agent_type,
                "action": sub_action,
                "params": sub_params,
            })
        else:
            return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_external_agent(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """External agent hub dispatcher."""
        action = args.get("action")

        HELP = {
            "tool": "external_agent",
            "actions": {
                # HITL bridge — for coding agents connected to MoJo via MCP
                "ask_user": "Inject a question into the HITL inbox and pause — params: task_id, question, options?",
                "check_reply": "Poll for user reply to a previous ask_user — params: task_id",
                "run_task": "Spawn headless Claude Code for a task — params: prompt, working_dir?, task_id?, model?",
                # Coding agent backend management
                "google": "Google Workspace API proxy — params: service, resource, method, params?, json_body?, format?, ...",
                "backend_servers": "List all configured coding agent backends (OpenCode, Claude Code, ...)",
                "backend_health": "Check if a backend is reachable — params: server_id?",
                "backend_session_list": "List all sessions on a backend — params: server_id?",
                "backend_session_create": "Create a new coding session — params: server_id?",
                "backend_session_message": "Send a message and get a response — params: session_id, content, server_id?",
                "backend_session_messages": "Get full message history — params: session_id, server_id?",
                "backend_session_delete": "Delete a session — params: session_id, server_id?",
                "backend_session_run": "Dispatch a long-running coding session task — params: prompt, backend_type?, server_id?, working_dir?, task_id?, session_id?, start_new?, opencode_url?, use_sandbox? Set start_new=True to spawn a fresh per-task OpenCode in working_dir.",
            },
            "future": ["github", "slack", "notion"],
            "example": 'external_agent(action="ask_user", task_id="cc-task-1", question="Use approach A or B?")',
        }

        if not action or action == "help":
            return HELP

        if action == "ask_user":
            return await self._execute_external_agent_ask_user(args)

        if action == "check_reply":
            return self._execute_external_agent_check_reply(args)

        if action == "run_task":
            return await self._execute_external_agent_run_task(args)

        if action == "google":
            for param in ("service", "resource", "method"):
                if not args.get(param):
                    return {"status": "error", "message": f"Parameter '{param}' is required for google action."}
            return await self._execute_google_service(args)

        if action == "backend_session_run":
            return await self._execute_backend_session_run(args)

        if action.startswith("sandbox"):
            return await self._execute_sandbox(action, args)

        if action.startswith("backend") or action.startswith("opencode"):
            # opencode_* prefix kept as a backward-compat alias
            return await self._execute_backend(action, args)

        return {**HELP, "error": f"Unknown action '{action}'. See 'actions' above."}

    async def _execute_external_agent_ask_user(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Inject a question from an external coding agent into the HITL inbox."""
        from app.scheduler.hitl_bridge import ask_user as hitl_ask_user
        task_id = (args.get("task_id") or "").strip()
        question = (args.get("question") or "").strip()
        options = args.get("options")
        result = hitl_ask_user(self.scheduler.queue, task_id, question, options)

        # hitl_bridge.ask_user() only writes the task into WAITING_FOR_INPUT in
        # the queue — it does not log a task_waiting_for_input event, so this
        # never reached attention.blocking or any push adapter (Discord, etc.)
        # Mirror the broadcast core.py's own agent-pause path sends, so an
        # external agent's ask_user is indistinguishable from an internal
        # role's ask_user from the user's side.
        if result.get("status") == "waiting":
            try:
                await self.scheduler._broadcast({
                    "event_type": "task_waiting_for_input",
                    "task_id": task_id,
                    "task_type": "external_agent",
                    "question": question,
                    "choices": options,
                    "severity": "warning",
                    "title": f"Agent is waiting for your input on task {task_id}",
                    "notify_user": True,
                    "context": {
                        "role_id": "",
                        "goal_preview": question[:300],
                        "dashboard_url": "",
                        "description": question,
                    },
                    "data": {
                        "task_id": task_id,
                        "question": question,
                    },
                })
            except Exception:
                pass  # non-critical — the task is still visible via task_sessions either way

        return result

    def _execute_external_agent_check_reply(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Poll for user reply to a previous ask_user call."""
        from app.scheduler.hitl_bridge import check_reply as hitl_check_reply
        task_id = (args.get("task_id") or "").strip()
        return hitl_check_reply(self.scheduler.queue, task_id)

    async def _execute_external_agent_run_task(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Spawn headless Claude Code for a task with MoJo as MCP server."""
        import shutil
        import subprocess
        import json
        import tempfile

        prompt = (args.get("prompt") or "").strip()
        working_dir = (args.get("working_dir") or "").strip()
        model = (args.get("model") or "").strip()
        task_id = (args.get("task_id") or "").strip()

        if not prompt:
            return {"status": "error", "message": "prompt is required"}

        # Generate a unique task_id if not provided
        if not task_id:
            import time as _time
            task_id = f"ext-cc-{int(_time.time())}"

        # Resolve working directory
        working_dir = os.path.expanduser(working_dir) if working_dir else os.path.expanduser("~")
        if not os.path.isdir(working_dir):
            return {"status": "error", "message": f"working_dir does not exist: {working_dir}"}

        # Find claude binary
        claude_bin = os.getenv("CLAUDE_BIN") or shutil.which("claude") or ""
        if not claude_bin:
            return {
                "status": "error",
                "message": "claude binary not found. Install Claude Code CLI or set CLAUDE_BIN env var.",
            }

        # Generate MCP config pointing back to this MoJo instance
        mcp_config = self._generate_claude_code_mcp_config()

        # Create stub task so ask_user calls have a home in the inbox
        from app.scheduler.models import Task, TaskType, TaskStatus
        existing = self.scheduler.queue.get(task_id)
        if existing is None:
            stub = Task(
                id=task_id,
                type=TaskType.EXTERNAL_AGENT,
                status=TaskStatus.RUNNING,
                description=f"Headless Claude Code: {prompt[:80]}",
                config={
                    "ext_agent_hitl": True,
                    "source": "headless_claude_code",
                    "goal": prompt,
                    "working_dir": working_dir,
                },
            )
            self.scheduler.queue.add(stub)

        # Inject task context into prompt so Claude Code knows its task_id
        mojo_context = (
            f"\n\n---\n"
            f"[MoJo context] Your task_id is '{task_id}'. "
            f"When you need human input, call: "
            f"external_agent(action='ask_user', task_id='{task_id}', question='...'). "
            f"Then poll: external_agent(action='check_reply', task_id='{task_id}') "
            f"until you get a reply."
        )
        full_prompt = prompt + mojo_context

        # Write MCP config to a temp file (not deleted immediately — subprocess needs it)
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".mcp.json", delete=False, prefix="mojo_"
        )
        json.dump(mcp_config, tmp)
        tmp.flush()
        tmp.close()
        config_file = tmp.name

        cmd = [claude_bin, "-p", full_prompt, "--dangerously-skip-permissions",
               "--mcp-config", config_file]
        if model:
            cmd.extend(["--model", model])

        try:
            process = subprocess.Popen(
                cmd,
                cwd=working_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except Exception as e:
            return {"status": "error", "message": f"Failed to spawn Claude Code: {e}"}

        # Record PID in task config
        task = self.scheduler.queue.get(task_id)
        if task:
            task.config["pid"] = process.pid
            self.scheduler.queue.update(task)

        return {
            "status": "started",
            "task_id": task_id,
            "pid": process.pid,
            "working_dir": working_dir,
            "mcp_config_file": config_file,
            "note": (
                "Claude Code is running headlessly with MoJo as MCP server. "
                "It will call external_agent(action='ask_user') if it needs input."
            ),
            "monitor_with": f'scheduler(action="get", task_id="{task_id}")',
        }

    def _generate_claude_code_mcp_config(self) -> Dict[str, Any]:
        """Build the .mcp.json config that points headless Claude Code at this MoJo instance."""
        port = int(os.getenv("SERVER_PORT", "8000"))
        api_key = os.getenv("MCP_API_KEY", "")
        base_url = os.getenv("MOJO_BASE_URL", f"http://localhost:{port}")
        mcp_url = f"{base_url.rstrip('/')}/"
        config: Dict[str, Any] = {
            "mcpServers": {
                "mojo": {
                    "url": mcp_url,
                }
            }
        }
        if api_key:
            config["mcpServers"]["mojo"]["headers"] = {"MCP-API-Key": api_key}
        return config

    async def _execute_backend_session_run(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch a long-running coding session as a CODING_SESSION scheduler task."""
        import time as _time

        prompt = (args.get("prompt") or "").strip()
        backend_type = (args.get("backend_type") or "opencode").strip()
        if not prompt:
            return {"status": "error", "message": "prompt is required"}

        task_id = (args.get("task_id") or f"cs-{int(_time.time())}").strip()
        working_dir = (args.get("working_dir") or "").strip()
        server_id = (args.get("server_id") or "").strip()
        session_id = (args.get("session_id") or "").strip()
        sandbox_id = (args.get("sandbox_id") or "").strip()
        opencode_url = (args.get("opencode_url") or "").strip()
        use_sandbox = args.get("use_sandbox", True)
        start_new = bool(args.get("start_new", False))

        from app.scheduler.models import Task, TaskType, TaskStatus

        existing = self.scheduler.queue.get(task_id)
        if existing is None:
            task = Task(
                id=task_id,
                type=TaskType.CODING_SESSION,
                status=TaskStatus.PENDING,
                description=f"[{backend_type}] {prompt[:80]}",
                config={
                    "backend_type": backend_type,
                    "sandbox_id": sandbox_id,
                    "server_id": server_id,
                    "prompt": prompt,
                    "working_dir": working_dir,
                    "session_id": session_id,
                    "opencode_url": opencode_url,
                    "use_sandbox": use_sandbox,
                    "start_new": start_new,
                },
            )
            self.scheduler.queue.add(task)

        return {
            "status": "dispatched",
            "task_id": task_id,
            "backend_type": backend_type,
            "monitor_with": f'scheduler(action="get", task_id="{task_id}")',
        }

    async def _execute_sandbox(self, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Sandbox lifecycle management via app.sandbox.SandboxManager."""
        try:
            from app.sandbox.manager import SandboxManager
        except ImportError as e:
            return {"status": "error", "message": f"sandbox module not available: {e}"}

        mgr = SandboxManager()

        try:
            if action == "sandbox_create":
                repo_url = (args.get("repo_url") or "").strip()
                if not repo_url:
                    return {"status": "error", "message": "repo_url is required"}
                entry = mgr.create(
                    repo_url=repo_url,
                    agent_type=(args.get("agent_type") or "opencode").strip(),
                    sandbox_id=(args.get("sandbox_id") or None),
                    existing_dir=(args.get("existing_dir") or None),
                    password=(args.get("password") or None),
                )
                return {"status": "ok", "sandbox": entry.to_dict()}

            elif action == "sandbox_start":
                sid = (args.get("sandbox_id") or "").strip()
                if not sid:
                    return {"status": "error", "message": "sandbox_id is required"}
                entry = mgr.start(sid)
                return {"status": "ok", "sandbox": entry.to_dict()}

            elif action == "sandbox_stop":
                sid = (args.get("sandbox_id") or "").strip()
                if not sid:
                    return {"status": "error", "message": "sandbox_id is required"}
                entry = mgr.stop(sid)
                return {"status": "ok", "sandbox": entry.to_dict()}

            elif action == "sandbox_status":
                sid = (args.get("sandbox_id") or "").strip()
                if not sid:
                    return {"status": "error", "message": "sandbox_id is required"}
                entry = mgr.status(sid)
                return {"status": "ok", "sandbox": entry.to_dict()}

            elif action == "sandbox_list":
                entries = mgr.list()
                return {
                    "status": "ok",
                    "count": len(entries),
                    "sandboxes": [e.to_dict() for e in entries],
                }

            elif action == "sandbox_destroy":
                sid = (args.get("sandbox_id") or "").strip()
                if not sid:
                    return {"status": "error", "message": "sandbox_id is required"}
                mgr.destroy(sid)
                return {"status": "ok", "destroyed": sid}

            else:
                return {"status": "error", "message": f"Unknown sandbox action '{action}'"}

        except ValueError as e:
            return {"status": "error", "message": str(e)}
        except Exception as e:
            return {"status": "error", "message": f"{type(e).__name__}: {e}"}

    async def _execute_backend(self, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Coding agent backend actions via coding-agent-mcp-tool.

        Accepts both backend_* (canonical) and opencode_* (backward-compat alias) prefixes.
        """
        try:
            from coding_agent_mcp.backends import BackendRegistry
            from coding_agent_mcp.config.loader import load_config
        except ImportError:
            return {"status": "error", "message": "coding-agent-mcp-tool not installed. Run: pip install -e submodules/coding-agent-mcp-tool/"}

        try:
            config = load_config()
            registry = BackendRegistry()
            registry.reload(config.servers, config.default_server)
        except Exception as e:
            return {"status": "error", "message": f"Failed to load backend config: {e}"}

        server_id = args.get("server_id")

        # Normalise opencode_* aliases → backend_*
        normalised = action.replace("opencode_", "backend_", 1) if action.startswith("opencode_") else action

        try:
            if normalised == "backend_servers":
                return {"status": "ok", "servers": registry.list_all()}

            if normalised == "backend_health":
                backend = registry.get(server_id)
                return await backend.health()

            if normalised == "backend_session_list":
                backend = registry.get(server_id)
                sessions = await backend.list_sessions()
                return {"status": "ok", "sessions": sessions}

            if normalised == "backend_session_create":
                backend = registry.get(server_id)
                session = await backend.create_session()
                return {"status": "ok", "session": session}

            if normalised == "backend_session_message":
                session_id = args.get("session_id")
                content = args.get("content")
                if not session_id or not content:
                    return {"status": "error", "message": "session_id and content are required"}
                backend = registry.get(server_id)
                result = await backend.send_message(session_id, content)
                return {"status": "ok", "result": result}

            if normalised == "backend_session_messages":
                session_id = args.get("session_id")
                if not session_id:
                    return {"status": "error", "message": "session_id is required"}
                backend = registry.get(server_id)
                messages = await backend.get_messages(session_id)
                return {"status": "ok", "messages": messages}

            if normalised == "backend_session_delete":
                session_id = args.get("session_id")
                if not session_id:
                    return {"status": "error", "message": "session_id is required"}
                backend = registry.get(server_id)
                result = await backend.delete_session(session_id)
                return {"status": "ok", "result": result}

            return {"status": "error", "message": f"Unknown backend action: {action}"}

        except Exception as e:
            return {"status": "error", "message": str(e)}
