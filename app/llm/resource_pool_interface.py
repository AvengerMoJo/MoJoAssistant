"""
ResourcePoolLLMInterface — dreaming pipeline LLM adapter backed by ResourceManager.

Implements the duck-typed generate_response(query, context) interface expected
by DreamingPipeline (chunker + synthesizer) using the same ResourceManager +
UnifiedLLMClient stack that AgenticExecutor uses for agentic tasks.

This replaces LLMInterface(config_file="config/llm_config.json") in
TaskExecutor._get_dreaming_pipeline(), eliminating the split-brain risk where
the dreaming LLM could silently use a stale model from llm_config.json after
resource_pool.json has been updated.
"""

from __future__ import annotations

import asyncio
import time
import logging
from typing import List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from app.scheduler.resource_pool import ResourceManager

logger = logging.getLogger(__name__)


class DreamingLLMError(RuntimeError):
    """An LLM call made for the dreaming pipeline failed or returned nothing usable.

    generate_response() used to log such failures and return "" -- which the pipeline cannot
    tell from an empty answer, so a run with no working LLM archived empty results and
    reported success (2026-10-08: global dreaming "completed" for a week with no new archive).
    """


class ResourcePoolLLMInterface:
    """
    LLM interface for the dreaming pipeline backed by ResourceManager.

    Usage:
        rm = get_shared_resource_manager()
        llm = ResourcePoolLLMInterface(rm)
        pipeline = DreamingPipeline(llm_interface=llm, quality_level="basic")
    """

    def __init__(
        self,
        resource_manager: "ResourceManager",
        tier_preference: Optional[List] = None,
        max_tokens: int = 16000,
        min_output_tokens: int = 0,
        timeout_seconds: float = 900.0,
        max_data_scope: str = "own_network",
        queue_wait_seconds: float = 3600.0,
        resource_id: Optional[str] = None,
        task_class: str = "memory.dreaming",
    ) -> None:
        """
        Args:
            resource_manager: Shared ResourceManager instance to acquire LLM resources from.
            tier_preference: Ordered list of ResourceTier values; None uses ResourceManager default.
            max_tokens: Hard cap on output tokens per call.
        """
        self._rm = resource_manager
        self._tier_preference = tier_preference  # None = ResourceManager default
        self._max_tokens = max_tokens
        self._min_output = min_output_tokens  # a resource that cannot emit this many tokens is not offered
        # Per-call wait. A nightly run sends ~200 messages in one prompt to a local 35B model; the old
        # fixed 120s cut every call off (2026-10-09: first honest failure of the nightly job).
        self._timeout = timeout_seconds
        # The text sent here is the owner's conversations and task transcripts: it must not leave the
        # owner's own machines/network unless dreaming.max_data_scope says so.
        self._max_data_scope = max_data_scope
        self._queue_wait = queue_wait_seconds
        # dreaming.resource_id: run dreaming on this one resource (e.g. a non-thinking or local model).
        # If it cannot take the call the run fails; no other resource is substituted.
        self._resource_id = resource_id
        # Default task class for prompt-profile matching; a caller can narrow it per call.
        self._task_class = task_class

    # Callers may pass task_class= and schema= to generate_response (checked with getattr by the pipeline,
    # because other LLM interfaces do not take them).
    accepts_call_profile = True

    def generate_response(self, query: str, context: Optional[str] = None, *,
                          task_class: Optional[str] = None, schema: Optional[dict] = None) -> str:
        """
        Synchronous wrapper around async _generate so the dreaming pipeline
        (which calls us synchronously) works without modification.

        task_class: narrows the prompt-profile match (e.g. "memory.dreaming.chunk").
        schema: JSON schema of the reply; sent as a constrained response_format when the resource's
        profile says so.
        """
        try:
            try:
                asyncio.get_running_loop()
                in_async_context = True
            except RuntimeError:
                in_async_context = False
            if in_async_context:
                # We're inside a running loop -- run in a worker thread with its own loop so this
                # call can wait for the answer without deadlocking that loop.
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, self._generate(query, task_class, schema))
                    return future.result(timeout=self._timeout)
            return asyncio.run(self._generate(query, task_class, schema))
        except DreamingLLMError:
            raise
        except (TimeoutError, RuntimeError, OSError) as e:
            logger.error(f"ResourcePoolLLMInterface.generate_response failed: {e}")
            raise DreamingLLMError(f"LLM call failed after waiting up to {self._timeout:g}s: {type(e).__name__}: {e}") from e

    async def _generate(self, query: str, task_class: Optional[str] = None, schema: Optional[dict] = None) -> str:
        from app.llm.unified_client import UnifiedLLMClient
        from app.scheduler.resource_pool import ResourceBusyError, ResourceTier

        # Acquire a suitable resource
        # Only resources whose context window really holds this prompt plus the reply budget are offered
        # (~3 chars/token is deliberately pessimistic for mixed text and JSON).
        fit = {"min_context": len(query) // 3 + self._max_tokens, "min_output": self._min_output,
               "max_data_scope": self._max_data_scope}
        from app.scheduler.prompt_profiles import excluded_for, resolve_call_profile
        task_class = task_class or self._task_class
        from app.scheduler.prompt_profiles import load_profiles
        profiles = load_profiles()
        excluded = excluded_for(self._rm._resources.values(), task_class, profiles)
        if self._resource_id and self._resource_id in excluded:
            raise DreamingLLMError(f"dreaming.resource_id {self._resource_id!r} is excluded for {task_class}: "
                                   f"{excluded[self._resource_id]}")
        if self._resource_id:
            resource = self._rm.acquire_by_id(self._resource_id)
            if resource is None:
                raise DreamingLLMError(f"dreaming.resource_id {self._resource_id!r} is not available "
                                       "(missing, disabled, rate-limited or unreachable); no other resource was tried")
            if resource.context_limit < fit["min_context"] or resource.output_limit < fit["min_output"]:
                raise DreamingLLMError(f"{resource.id} is too small for this call (context {resource.context_limit} < "
                                       f"{fit['min_context']} or output {resource.output_limit} < {fit['min_output']})")
        elif self._tier_preference:
            from app.scheduler.resource_pool import ResourceTier as RT
            tiers = [RT(t) if isinstance(t, str) else t for t in self._tier_preference]
            resource = self._rm.acquire(tier_preference=tiers, exclude_ids=set(excluded), **fit)
        else:
            resource = self._rm.acquire(exclude_ids=set(excluded), **fit)

        if resource is None:
            raise DreamingLLMError(
                f"no LLM resource available for dreaming (needs {fit['min_context']} tokens of context, "
                f"{fit['min_output']} of output, data scope up to {fit['max_data_scope']})")

        profile = resolve_call_profile(resource, task_class, profiles)
        if profile.prompt_suffix:
            query = f"{query}\n\n{profile.prompt_suffix}"
        config_max_tokens = min(resource.output_limit or self._max_tokens, self._max_tokens)
        resource_config = {
            "base_url": resource.base_url,
            "model": resource.model,
            "api_key": resource.api_key,
            "output_limit": config_max_tokens,
            # The client's own 16000 sanity cap would silently clamp the configured dreaming budget.
            "max_tokens_cap": config_max_tokens,
            "message_format": "openai",
            "provider": resource.provider,
            "timeout": self._timeout,
        }
        extra = profile.request_fields(schema, schema_name=(task_class or "reply").replace(".", "_"))
        if extra:
            resource_config["extra_payload"] = extra
        if profile.applied:
            logger.info(f"ResourcePoolLLMInterface: {resource.id} for {task_class} uses profiles {profile.applied}"
                        + (f", request fields {sorted(extra)}" if extra else ""))
        client = UnifiedLLMClient()
        messages = [{"role": "user", "content": query}]
        try:
            # Wait in line behind other callers of the same local model instead of piling onto it.
            async with self._rm.slot(resource.id, owner="dreaming", max_wait_s=self._queue_wait):
                _t0 = time.time()
                data = await client.call_async(
                    messages=messages,
                    resource_config=resource_config,
                    model_override=resource.model,
                )
        except ResourceBusyError as e:
            raise DreamingLLMError(f"{e}; the model stayed busy with other work") from e
        except (TimeoutError, ConnectionError, OSError) as e:
            self._rm.record_usage(resource.id, success=False, error_message=str(e), task_class="memory.dreaming")
            logger.error(f"ResourcePoolLLMInterface._generate failed: {e}")
            raise DreamingLLMError(f"{resource.id}: {type(e).__name__}: {e}") from e

        self._rm.record_usage(resource.id, success=True, token_usage=data.get("usage"), model_served=resource.model,
                              duration_ms=(time.time() - _t0) * 1000, task_class="memory.dreaming")
        choices = data.get("choices", [])
        content = (choices[0].get("message", {}).get("content", "") or "") if choices else ""
        finish = choices[0].get("finish_reason") if choices else None
        if not content.strip():
            usage = data.get("usage") or {}
            reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            why = (f"finish_reason={finish}, {usage.get('completion_tokens')} completion tokens "
                   f"({reasoning} spent on reasoning) against a {config_max_tokens}-token output budget")
            hint = (" -- a thinking model used its whole output budget on reasoning; raise dreaming.max_output_tokens "
                    "or use a non-thinking resource") if finish == "length" else ""
            raise DreamingLLMError(f"{resource.id} returned an empty completion ({why}){hint}")
        logger.info(f"ResourcePoolLLMInterface: {resource.id} answered with {len(content)} chars (finish_reason={finish})")
        if finish == "length":
            logger.warning(f"ResourcePoolLLMInterface: {resource.id} hit its output limit; the reply may be truncated")
        return content
