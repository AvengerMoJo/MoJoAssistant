"""
Executor registry — pluggable handler dispatch for HITLOrchestrator.

ExecutorContext: shared lazy state passed to every handler.
TaskHandler: ABC each handler implements.
HandlerRegistry: TaskType → TaskHandler map; dispatch entry point.
"""
# [hitl-orchestrator: generic]
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Optional

from app.scheduler.models import Task, TaskResult, TaskType
from app.config.paths import get_memory_subpath
from app.scheduler.log_util import emit


class TaskHandler(ABC):
    """Pluggable handler for one task type."""

    @abstractmethod
    async def execute(self, task: Task, ctx: "ExecutorContext") -> TaskResult:
        ...


class HandlerRegistry:
    """Maps TaskType to TaskHandler. New type = one register() call."""

    def __init__(self) -> None:
        self._handlers: Dict[TaskType, TaskHandler] = {}

    def register(self, task_type: TaskType, handler: TaskHandler) -> None:
        self._handlers[task_type] = handler

    async def dispatch(self, task: Task, ctx: "ExecutorContext") -> TaskResult:
        task = self._infer_type(task)
        handler = self._handlers.get(task.type)
        if handler is None:
            raise ValueError(f"No handler registered for task type: {task.type}")
        return await handler.execute(task, ctx)

    @staticmethod
    def _infer_type(task: Task) -> Task:
        """
        Correct common task type mismatches at dispatch time.

        custom + goal (no command) → internal_assignment
        external_agent + goal (no operation) → internal_assignment

        Both patterns arise when a task is created with the wrong type but
        the config clearly signals an agentic intent (goal + optional role_id).
        """
        cfg = task.config or {}
        has_goal = bool(cfg.get("goal"))
        has_role = bool(cfg.get("role_id"))

        if task.type == TaskType.CUSTOM and has_goal and not cfg.get("command"):
            import copy
            t = copy.copy(task)
            t.type = TaskType.INTERNAL_ASSIGNMENT
            return t

        if task.type == TaskType.EXTERNAL_AGENT and (has_goal or has_role) and not cfg.get("operation"):
            import copy
            t = copy.copy(task)
            t.type = TaskType.INTERNAL_ASSIGNMENT
            return t

        return task


class ExecutorContext:
    """
    Shared lazy state for all task handlers.

    Handlers receive this instead of a TaskExecutor reference — keeps the
    registry generic and the HITLOrchestrator layer free of host-app imports.
    """

    def __init__(
        self,
        logger=None,
        llm_config_path: Optional[str] = None,
        memory_service=None,
        mcp_client_manager=None,
        scheduler=None,
    ) -> None:
        self.logger = logger
        self.llm_config_path = llm_config_path or "config/llm_config.json"
        self._memory_service = memory_service
        self._mcp_client_manager = mcp_client_manager
        self._scheduler = scheduler

        # Lazy-initialized shared objects
        self._dreaming_pipeline = None
        self._cached_quality_level: Optional[str] = None
        self._resource_manager = None
        self._agentic_executor = None
        self._agent_registry = None
        self._coding_agent_executor = None

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def log(self, message: str, level: str = "info") -> None:
        emit(self.logger, "Executor", message, level)

    # ------------------------------------------------------------------
    # Lazy resource accessors
    # ------------------------------------------------------------------

    def get_resource_manager(self):
        if self._resource_manager is None:
            from app.scheduler.resource_pool import get_shared_resource_manager
            self._resource_manager = get_shared_resource_manager(logger=self.logger)
        return self._resource_manager

    def get_agentic_executor(self):
        if self._agentic_executor is None:
            from app.scheduler.agentic_executor import AgenticExecutor
            self._agentic_executor = AgenticExecutor(
                resource_manager=self.get_resource_manager(),
                logger=self.logger,
                memory_service=self._memory_service,
                mcp_client_manager=self._mcp_client_manager,
                scheduler=self._scheduler,
            )
        return self._agentic_executor

    def get_agent_registry(self):
        if self._agent_registry is None:
            from app.mcp.agents.registry import AgentRegistry
            self._agent_registry = AgentRegistry(logger=self.logger)
        return self._agent_registry

    def get_coding_agent_executor(self):
        if self._coding_agent_executor is None:
            from app.scheduler.coding_agent_executor import CodingAgentExecutor
            self._coding_agent_executor = CodingAgentExecutor(
                resource_manager=self.get_resource_manager(),
                logger=self.logger,
                memory_service=self._memory_service,
            )
        return self._coding_agent_executor

    def get_dreaming_pipeline(self, quality_level: str = "basic", storage_path: Optional[Path] = None,
                              source: str = "conversation", role_id: Optional[str] = None):
        """Dreaming pipeline.

        Without storage_path: the shared global pipeline (archives under ~/.memory/dreams). It is one
        object used by concurrent tasks, so callers must never reassign its `.storage`.
        With storage_path (a role's knowledge_units dir): a NEW pipeline bound to that store. Mutating
        the shared pipeline's storage for a role is what made a global dream write into Scott's
        knowledge on 2026-10-10.
        """
        from app.dreaming.pipeline import DreamingPipeline
        # The LLM's data scope depends on where the text came from, so only the owner-conversation pipeline
        # is shared; anything else gets its own pipeline bound to the scope for that source (and role).
        if storage_path is not None or source != "conversation":
            from app.services.storage_factory import resolve_storage_backend
            return DreamingPipeline(
                llm_interface=self._build_dreaming_llm(source, role_id),
                quality_level=quality_level,
                storage=resolve_storage_backend(storage_path=Path(storage_path or get_memory_subpath("dreams"))),
                logger=self.logger,
            )
        if self._dreaming_pipeline is None or self._cached_quality_level != quality_level:
            self._dreaming_pipeline = DreamingPipeline(
                llm_interface=self._build_dreaming_llm("conversation"),
                quality_level=quality_level,
                logger=self.logger,
                storage_path=Path(get_memory_subpath("dreams")),
            )
            self._cached_quality_level = quality_level
        return self._dreaming_pipeline

    def _build_dreaming_llm(self, source: str = "conversation", role_id: Optional[str] = None) -> Any:
        from app.llm.llm_interface import LLMInterface
        try:
            from app.scheduler.resource_pool import ResourceManager
            from app.llm.resource_pool_interface import ResourcePoolLLMInterface
            rm = self.get_resource_manager()
            if rm and rm._resources:
                from app.config.config_loader import load_layered_json_config
                from app.scheduler.dreaming_scope import resolve_scope
                dreaming_cfg = (load_layered_json_config("config/scheduler_config.json") or {}).get("dreaming") or {}
                role_scope = None
                if role_id and source != "conversation":
                    from app.roles.role_manager import RoleManager
                    role_scope = (RoleManager().get(role_id) or {}).get("data_scope")
                scope = resolve_scope(dreaming_cfg, source, role_scope)
                return ResourcePoolLLMInterface(rm, max_tokens=int(dreaming_cfg.get("max_output_tokens", 16000)),
                                                min_output_tokens=int(dreaming_cfg.get("min_output_tokens", 0)),
                                                timeout_seconds=float(dreaming_cfg.get("llm_timeout_seconds", 900)),
                                                max_data_scope=scope,
                                                queue_wait_seconds=float(dreaming_cfg.get("queue_wait_seconds", 3600)),
                                                resource_id=dreaming_cfg.get("resource_id"))
        except ValueError:
            raise  # a bad dreaming scope/limit in config must fail the run, not quietly use another LLM path
        except Exception as e:
            self.log(
                f"ResourcePool LLM unavailable, falling back to llm_config: {e}", "warning"
            )
        return LLMInterface(config_file=self.llm_config_path)

    def reset_pipeline(self) -> None:
        self._dreaming_pipeline = None
        self._cached_quality_level = None
