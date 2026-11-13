"""
LLM Resource Pool

Manages available LLM endpoints with rate limiting, budget tracking,
and tier-based selection for agentic tasks.
"""

import asyncio
import contextlib
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional
from app.config.paths import get_memory_subpath
from app.scheduler.log_util import emit
from app.scheduler.models import DEFAULT_TIER_PREFERENCE
from app.scheduler.model_registry import get_registry, lookup_model
from app.scheduler import resource_health, resource_quota


# Where a request's data goes. Ordered: a caller that allows a scope allows every scope before it.
DATA_SCOPES = ("local_host", "own_network", "third_party")


def _is_address_of_this_host(ip: str) -> bool:
    """True when ip is assigned to one of this machine's interfaces (a bind only succeeds for those)."""
    import socket
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.bind((ip, 0))
        return True
    except OSError:
        return False


def derive_data_scope(base_url: str) -> str:
    """local_host (loopback or an address of this machine), own_network (private address or a bare/.lan/.local host name),
    otherwise third_party. A tunnel through a public name is third_party: its operator sees the
    traffic. A resource can override this with an explicit data_scope."""
    import ipaddress
    from urllib.parse import urlparse
    host = (urlparse(base_url or "").hostname or "").lower()
    if not host:
        return "third_party"
    if host == "localhost" or host.endswith(".localhost"):
        return "local_host"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or _is_address_of_this_host(host):
            return "local_host"
        # 100.64.0.0/10 is the Tailscale/CGNAT range: the owner's own tailnet.
        in_tailnet = ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")
        return "own_network" if (ip.is_private or ip.is_link_local or in_tailnet) else "third_party"
    except ValueError:
        pass
    if "." not in host or host.endswith((".local", ".lan", ".internal", ".home.arpa")):
        return "own_network"
    return "third_party"


class ResourceTier(Enum):
    FREE = "free"
    FREE_API = "free_api"
    PAID = "paid"


class ResourceStatus(Enum):
    AVAILABLE = "available"
    RATE_LIMITED = "rate_limited"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DISABLED = "disabled"
    UNREACHABLE = "unreachable"
    AUTH_FAILED = "auth_failed"
    MODEL_MISSING = "model_missing"


@dataclass
class RateLimit:
    max_calls_per_window: int = 0
    window_seconds: int = 3600
    min_interval_seconds: float = 0.0


@dataclass
class Budget:
    max_calls_per_window: int = 0
    window_seconds: int = 18000  # 5 hours
    reserved_for_user_pct: float = 20.0


class ResourceBusyError(RuntimeError):
    """A model's request slots stayed taken for longer than the caller was willing to wait."""


@dataclass
class LLMResource:
    id: str
    type: str  # "local", "api"
    provider: str  # "openai", etc.
    base_url: str
    model: str
    tier: ResourceTier
    priority: int = 1
    # True: the owner set `priority` by hand; the daily AutoTuner must not rewrite it.
    priority_pinned: bool = False
    enabled: bool = True
    api_key: Optional[str] = field(default=None, repr=False)
    api_key_env: Optional[str] = None
    context_limit: int = 32768
    output_limit: int = 8192
    input_limit: Optional[int] = None  # explicit per-request input cap (e.g. free-tier APIs)
    # Where context/output limits came from: "config" (written in resource_pool.json), or
    # "registry" (live model metadata from the public registry; overrides the written numbers).
    limits_source: str = "config"
    # What the connection can do, for prompt_profiles matching: {"thinking": "always|optional|none",
    # "structured_output": "json_schema|json_object|none", ...}. Free-form; written in resource_pool.json.
    traits: Dict[str, str] = field(default_factory=dict)
    description: str = ""
    account_group: Optional[str] = None
    capabilities: List[str] = field(default_factory=list)
    rate_limit: Optional[RateLimit] = None
    budget: Optional[Budget] = None
    # Profile: lets the pool pick the right brain for a task, not just by priority.
    size_gb: Optional[float] = None  # model file size on disk
    vram_gb: Optional[float] = None  # estimated GPU memory when loaded (lms --estimate-only)
    task_types: List[str] = field(default_factory=list)  # e.g. agentic, small, vision, code
    load_mode: str = "cloud"  # resident (kept loaded), on_demand (needs approval), cloud
    approval: str = "none"  # none, hitl (ask the user before loading or paying)
    credential_route: Optional[str] = None  # route id in the credential service, when keys come from there
    # Use-it-or-lose-it: rank at this priority while every quota window has room.
    # Renewing quota that goes unspent is simply lost, so a subscription should be
    # spent before alternatives; once any window is exhausted the resource is out
    # of rotation entirely and this no longer matters.
    priority_while_quota: Optional[int] = None
    # Opt-in: {"min_headroom_pct": N, "horizon_seconds": S} -- see harvest_candidates().
    harvest: Optional[Dict[str, Any]] = None
    # Name of a shared quota pool (top-level "quota_pools"): a limit that belongs to the
    # ACCOUNT, not one model (e.g. 1000 free-model calls/day across all OpenRouter :free models).
    quota_pool: Optional[str] = None
    quota_source: Optional[Dict[str, Any]] = None  # read the provider's own quota (percent-metered plans)
    quotas: List["resource_quota.QuotaWindow"] = field(default_factory=list)  # renewing allowance windows; ALL must have room
    # Opt-in pacing (resource_quota.parse_pace): priority_while_quota applies only while no window is above its pace line.
    pace: Optional[Dict[str, Any]] = None
    config_error: Optional[str] = None  # set (and the resource disabled) when its config could not be applied
    max_concurrent_requests: Optional[int] = None  # request slots; unset = 1 for a local model, unlimited for an API
    timeout_seconds: Optional[float] = None  # how long one call may wait for the reply; unset = the client default (300 s)
    health_check_model: bool = True  # False: this provider's listing does not use the configured model id
    health_check: bool = True  # False: provider has no usable listing endpoint; never probe it
    health_path: str = "/models"  # endpoint under base_url the liveness probe GETs
    # "completion": the listing check cannot see a key the provider refuses for inference, so one
    # resource per health_group (an account) also sends a 1-token completion, at most every
    # health_probe_interval_s; a refused key gates every resource of the group.
    health_probe: Optional[str] = None
    health_group: Optional[str] = None
    health_probe_interval_s: float = 21600.0
    # Where this resource's traffic goes (see DATA_SCOPES); derived from base_url unless configured.
    data_scope: str = "third_party"
    # Key held by the credential engine instead of this machine's config/env. When set, reading `api_key`
    # asks the engine (lease, audited) and raises CredentialEngineError if it cannot -- no env fallback.
    credential_engine: bool = False
    key_source: Optional[Any] = field(default=None, repr=False)

    def __getattribute__(self, name):
        if name == "api_key":
            source = object.__getattribute__(self, "key_source")
            if source is not None:
                return source()
        return object.__getattribute__(self, name)


@dataclass
class UsageRecord:
    call_timestamps: Deque[float] = field(default_factory=deque)
    total_calls: int = 0
    last_call_at: Optional[float] = None
    consecutive_errors: int = 0
    # Set when record_usage() classifies a failure as quota_exhausted with a
    # provider-stated reset time (see provider_errors.classify_provider_error).
    # Takes precedence over the blind consecutive_errors/300s breaker in
    # _compute_status() — a provider that says "resets at 15:04:03" should be
    # trusted over a flat 5-minute guess.
    rate_limited_until: Optional[float] = None
    # Timestamps of calls the provider served, for renewing quota windows.
    # Unlike call_timestamps (in-memory, all attempts, resets on restart) this
    # is persisted: a weekly or monthly allowance must survive a restart.
    quota_calls: Deque[float] = field(default_factory=deque)
    # How many times the breaker reopened this resource and it failed again
    # without a single success in between. Doubles the wait each time, so a
    # resource that is simply broken stops being retried every 5 minutes.
    failed_recoveries: int = 0


class ResourceManager:
    """Manages LLM resource selection, rate limiting, and budget tracking."""

    SANDBOX_ENV_FILE = Path(get_memory_subpath("resource_pool.env"))
    USAGE_FILE = Path(get_memory_subpath("resource_pool_usage.json"))
    # Append-only: each pick where an allowance that would have ranked ahead was used up and something else served.
    # The utilization report reads it -- a cap hit alone does not show refused demand, an overflow does.
    OVERFLOW_LOG_FILE = Path(get_memory_subpath("state", "resource_overflow.jsonl"))
    SHADOW_LOG_FILE = Path(get_memory_subpath("state", "engine_shadow.jsonl"))
    _shadow = None  # engine_shadow.ShadowSelector when shadow_engine_selection is on (class default: off)
    META_FILE = Path(get_memory_subpath("resource_pool_meta.json"))
    KNOWN_IDS_FILE = Path(get_memory_subpath("resource_pool_known_ids.json"))
    SMOKE_LOG_FILE = Path(get_memory_subpath("resource_pool_smoke_log.jsonl"))

    # Bug found live 2026-07-21: acquire() sorted candidates by static
    # `priority` alone, with zero signal for whether a local model is
    # actually resident in VRAM. This routed tasks to cold models while
    # already-loaded ones sat idle, causing real ConnectTimeout/400 failures
    # (confirmed: a Paul dispatch walked past 3 loaded 27-35B local models
    # to try 3 unloaded ones, 2 of which errored). Meanwhile the GPU sits at
    # ~99.9% VRAM, so a "higher priority but cold" pick isn't just slower —
    # it may not even have room to load. Loaded-state is now folded into
    # selection as an effective-priority penalty (see get_loaded_resource_ids
    # / acquire), not an absolute override — an unloaded resource can still
    # win if its real priority is far enough ahead, since unloading/reloading
    # is a legitimate outcome, not something to prevent outright.
    LOAD_PENALTY = 10
    # A local model that is generating or has queued requests (from ANY client of
    # the server, not just this process) is busy: rank it behind idle alternatives so
    # overflow goes elsewhere. Large enough to put busy locals behind cloud resources.
    BUSY_PENALTY = 100
    BUSY_CACHE_TTL_SECONDS = 3.0
    # Loaded-state is checked via `lms ps` (LMStudio CLI), which is cheap but
    # not free — don't shell out on every acquire() call. Refresh lazily,
    # at most once per this TTL, or on-demand via refresh_loaded_models_now()
    # (wired into doctor_health, which is an inherently manual/infrequent
    # diagnostic call so an unconditional refresh there is fine).
    # Residency feeds the memory gate and the cold-load penalty, so it must be fresh;
    # a shared 3s `lms ps` read keeps the cost to one cheap call per few seconds.
    LOADED_MODEL_CACHE_TTL_SECONDS = 5
    LMS_PS_TIMEOUT_SECONDS = 8.0

    def __init__(self, config_path: str = "config/resource_pool.json", logger=None):
        self._config_path = config_path
        self._logger = logger
        self._lock = threading.RLock()
        self._resources: Dict[str, LLMResource] = {}
        self._usage: Dict[str, UsageRecord] = {}
        self._approved_paid: set = set()
        # Round-robin counters per account_group
        self._group_counters: Dict[str, int] = {}
        self._health: Dict[str, "resource_health.ProbeResult"] = {}
        self._busy_resource_ids: set = set()
        self._memory_ceiling_gb: Optional[float] = None
        self._shadow = None  # engine_shadow.ShadowSelector when shadow_engine_selection is on
        self._group_probe: Dict[str, tuple] = {}  # health_group -> (checked_at, ProbeResult)
        self._quota_pools: Dict[str, List["resource_quota.QuotaWindow"]] = {}
        self._quota_pool_errors: Dict[str, str] = {}
        self._network_preference: tuple = self.NETWORK_SCOPES
        self._pool_calls: Dict[str, Deque[float]] = {}
        self._lms_ps_cache = None
        self._busy_checked_at: Optional[float] = None
        # Request slots per served model (base_url|model): how many requests are in flight, who waits (FIFO),
        # and how long each owner (a task id) has spent waiting -- kept out of that task's time budget.
        self._slot_active: Dict[str, int] = {}
        self._slot_waiters: Dict[str, Deque[object]] = {}
        self._queue_wait: Dict[str, float] = {}
        self._waiting_since: Dict[int, tuple] = {}  # id(ticket) -> (owner, started) while a caller is in line
        # State the user was last told about, and how many consecutive probes agree on the latest state.
        # Latest provider-reported quota per resource: {"windows": [...], "fetched_at": ts, "error": str|None}
        self._provider_quota: Dict[str, Dict[str, Any]] = {}
        self._notified_state: Dict[str, str] = {}
        self._probe_streak: Dict[str, tuple] = {}
        self._sandbox_env: Dict[str, str] = {}
        self._config_mtime_ns: Optional[int] = None
        self._runtime_mtime_ns: Optional[int] = None
        self._env_mtime_ns: Optional[int] = None
        # Smoke test results: resource_id → {"value": bool, "tested_at": ISO str}
        # Stale entries (older than AGENTIC_CAPABLE_TTL_DAYS) are treated as None
        # so a working model is never permanently blocked by an old failed test.
        self._agentic_capable: Dict[str, Any] = {}
        # Loaded-model cache: resource_id -> True for every LOCAL resource
        # currently resident in LMStudio's VRAM, per `lms ps --json`.
        # Non-local (API/paid) resources are never in this set and are
        # never penalized by it (see acquire()).
        self._loaded_resource_ids: set = set()
        self._loaded_models_checked_at: Optional[float] = None
        self._load_sandbox_env()
        self._load_usage()
        self._load_meta()
        self._load_config()
        self.prune_orphan_usage()

    PRUNED_USAGE_FILE_NAME = "resource_pool_usage_pruned.json"
    # A record is pruned only if its resource is unconfigured AND it has been idle this long, so a
    # resource that is briefly absent from a config (an edit, a partial layer) keeps its history.
    PRUNE_MIN_IDLE_SECONDS = 14 * 86400

    def prune_orphan_usage(self) -> List[str]:
        """Drop usage records for resources that are no longer in the config and have been idle 14+ days.

        Removed or renamed resources left records behind (72 usage keys against 31 live
        resources on 2026-10-08), which skews any usage or cost analysis. Pruned records
        are appended to a sidecar file with a timestamp, never discarded. Nothing is
        pruned when no resources loaded (a failed config read must not wipe history).
        """
        with self._lock:
            if not self._resources:
                return []
            cutoff = time.time() - self.PRUNE_MIN_IDLE_SECONDS
            orphans = [
                rid for rid, u in self._usage.items()
                if rid not in self._resources and (u.last_call_at is None or u.last_call_at < cutoff)
            ]
            if not orphans:
                return []
            archive_path = self.USAGE_FILE.parent / self.PRUNED_USAGE_FILE_NAME
            try:
                archive = json.loads(archive_path.read_text(encoding="utf-8")) if archive_path.exists() else {}
            except ValueError:
                archive = {}
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            for rid in orphans:
                u = self._usage[rid]
                archive.setdefault(rid, []).append({
                    "pruned_at": stamp, "total_calls": u.total_calls, "last_call_at": u.last_call_at,
                    "rate_limited_until": u.rate_limited_until,
                })
            archive_path.write_text(json.dumps(archive, indent=2), encoding="utf-8")
            for rid in orphans:
                del self._usage[rid]
            self._persist_usage()
        self._log(f"Pruned {len(orphans)} orphan usage record(s) (archived in {self.PRUNED_USAGE_FILE_NAME}): {sorted(orphans)}")
        return orphans

    def _load_sandbox_env(self):
        """Load API keys from the sandbox env file (~/.memory/resource_pool.env)."""
        self._sandbox_env.clear()
        if not self.SANDBOX_ENV_FILE.exists():
            self._env_mtime_ns = None
            return
        for line in self.SANDBOX_ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                self._sandbox_env[key.strip()] = value.strip()
        self._env_mtime_ns = self.SANDBOX_ENV_FILE.stat().st_mtime_ns

    def _load_usage(self):
        """Restore persisted usage stats from disk."""
        if not self.USAGE_FILE.exists():
            return
        try:
            data = json.loads(self.USAGE_FILE.read_text(encoding="utf-8"))
            for rid, rec in data.items():
                if rid == "__quota_pools__":
                    continue
                self._usage[rid] = UsageRecord(
                    total_calls=rec.get("total_calls", 0),
                    last_call_at=rec.get("last_call_at"),
                    # Reset on startup — stale errors from a dead process must not
                    # permanently block resources on the next server start.
                    consecutive_errors=4 if rec.get("failed_recoveries", 0) else 0,
                    # A restart is not evidence the resource got fixed: keep the
                    # longer wait, and let one trial call decide.
                    failed_recoveries=rec.get("failed_recoveries", 0),
                    # NOT reset — a provider-stated quota reset time is a real
                    # fact about the provider, not a process-local counter that
                    # a crashed process could have corrupted. Restarting
                    # mojoassistant should not un-rate-limit a still-exhausted
                    # provider.
                    rate_limited_until=rec.get("rate_limited_until"),
                    quota_calls=deque(rec.get("quota_calls", [])),
                )
            for pname, stamps in (data.get("__quota_pools__") or {}).items():
                self._pool_calls[pname] = deque(stamps)
            self._log(f"Loaded usage stats for {len(data)} resource(s)")
        except Exception as e:
            self._log(f"Failed to load usage stats: {e}", "warning")

    def _persist_usage(self):
        """Persist lightweight usage stats to disk."""
        try:
            data = {}
            for rid, usage in self._usage.items():
                data[rid] = {
                    "total_calls": usage.total_calls,
                    "last_call_at": usage.last_call_at,
                    "consecutive_errors": usage.consecutive_errors,
                    "failed_recoveries": usage.failed_recoveries,
                    "rate_limited_until": usage.rate_limited_until,
                    "quota_calls": list(usage.quota_calls),
                }
            data["__quota_pools__"] = {n: list(d) for n, d in self._pool_calls.items()}
            self.USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
            self.USAGE_FILE.write_text(
                json.dumps(data, indent=2), encoding="utf-8"
            )
        except Exception as e:
            self._log(f"Failed to persist usage stats: {e}", "warning")

    def _log(self, message: str, level: str = "info"):
        emit(self._logger, "ResourcePool", message, level)

    def _load_config(self):
        from app.config.config_loader import load_layered_json_config, MEMORY_CONFIG_DIR

        # Prefer resource_pool.json (flat format); fall back to llm_config.json (legacy format)
        primary_path = "config/resource_pool.json"
        fallback_path = "config/llm_config.json"
        use_flat = Path(primary_path).exists()
        resolved_path = primary_path if use_flat else fallback_path

        # Update the tracked config path so mtime checks use the correct file
        self._config_path = resolved_path

        codebase_path = Path(resolved_path)
        runtime_path = Path(MEMORY_CONFIG_DIR) / codebase_path.name

        data = load_layered_json_config(resolved_path)

        self._config_mtime_ns = codebase_path.stat().st_mtime_ns if codebase_path.exists() else None
        self._runtime_mtime_ns = runtime_path.stat().st_mtime_ns if runtime_path.exists() else None

        self._loaded_config = data  # keep reference for model_registry lookups
        ceiling = data.get("memory_ceiling_gb")
        self._memory_ceiling_gb = float(ceiling) if ceiling else None
        self._configure_shadow(bool(data.get("shadow_engine_selection")))
        if use_flat:
            self._parse_flat_resources(data)
            self._auto_sync_flat_servers(data)
        else:
            self._log("resource_pool.json not found, falling back to llm_config.json (legacy format)", "warning")
            self._parse_legacy_resources(data)
            self._auto_sync_local_servers(data)
        self.apply_registry_limits()

    def apply_registry_limits(self, refresh: bool = False) -> List[str]:
        """Replace the written context/output limits of API resources with the model's real ones.

        resource_pool.json numbers go stale (a 128k/8k entry for a 1M-context model made dreaming spend
        its whole output budget on reasoning). Hosted-API resources take the public registry's values
        unless `"limits_source": "config"` pins the written ones; local servers keep theirs (the loaded
        window, not the model's maximum). A model the registry does not know keeps the written numbers
        and is logged. Output is capped at top-level `registry_output_cap` (default 65536) because a
        registry maximum can be near the whole window. Returns the resource ids changed."""
        registry = get_registry()
        if refresh:
            registry.get_or_refresh()
        cap = int((self._loaded_config or {}).get("registry_output_cap", 65536))
        changed = []
        for r in self._resources.values():
            if r.type != "api" or r.limits_source == "config":
                continue
            spec = registry.lookup(r.model, r.provider)
            if not spec or not spec.context_limit:
                if registry.size():
                    self._log(f"model limits: no registry entry for {r.id} ({r.provider}/{r.model}); "
                              f"keeping written {r.context_limit}/{r.output_limit}", "warning")
                continue
            ctx = spec.context_limit
            out = min(spec.output_limit or r.output_limit, cap, ctx)
            if (ctx, out) != (r.context_limit, r.output_limit) or r.limits_source != "registry":
                if (ctx, out) != (r.context_limit, r.output_limit):
                    self._log(f"model limits: {r.id} context {r.context_limit}->{ctx}, output {r.output_limit}->{out} "
                              f"(registry {spec.source})")
                    changed.append(r.id)
                r.context_limit, r.output_limit = ctx, out
                r.input_limit = spec.input_limit if r.input_limit is None else r.input_limit
            r.limits_source = "registry"
        return changed

    NETWORK_SCOPES = ("local", "lan", "tailnet", "public")

    def _parse_network_preference(self, raw) -> tuple:
        """Top-level "network_preference": which route to use first for a resource that lists several
        "endpoints". An unreadable value is logged and the default order is used for the pool."""
        if raw is None:
            return self.NETWORK_SCOPES
        if (isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw)
                and set(raw) <= set(self.NETWORK_SCOPES)):
            return tuple(raw)
        self._log(f"network_preference {raw!r} must be a non-empty list drawn from {list(self.NETWORK_SCOPES)}; "
                  "using the default order", "error")
        return self.NETWORK_SCOPES

    def _parse_flat_resources(self, data: dict) -> None:
        """Parse flat `resources` dict format (resource_pool.json)."""
        from app.scheduler.account_expansion import expand_provider_accounts
        all_resources, all_pools, expansion_errors = expand_provider_accounts(data)
        for err in expansion_errors:
            self._log(err, "error")
        with self._lock:
            self._resources.clear()
            self._quota_pools, self._quota_pool_errors = {}, {}
            self._network_preference = self._parse_network_preference(data.get("network_preference"))
            for pname, praw in all_pools.items():
                try:
                    self._quota_pools[pname] = resource_quota.parse_windows(praw)
                except (ValueError, TypeError) as e:
                    self._quota_pool_errors[pname] = f"invalid quota_pools.{pname}: {e}"
                    self._log(self._quota_pool_errors[pname], "error")
            for rid, rconf in all_resources.items():
                if not isinstance(rconf, dict):
                    continue
                rconf = dict(rconf)
                rconf.setdefault(
                    "type",
                    "local" if rconf.get("base_url", "").startswith("http://localhost") else "api"
                )
                rconf.setdefault("provider", "openai")
                resource = self._parse_resource(rid, rconf)
                if (rconf.get("account_group") and rconf.get("enabled", True) and not resource.credential_engine
                        and not resource.api_key):
                    # an account whose key is missing must not be routed to: say so, do not guess
                    resource.enabled = False
                    resource.config_error = f"no API key found for {resource.api_key_env}"
                    self._log(f"Resource '{rid}' disabled: {resource.config_error}", "error")
                self._resources[rid] = resource
                if rid not in self._usage:
                    self._usage[rid] = UsageRecord()
            self._tier_policy = data.get("tier_policy", {})
            self._selection_strategy = data.get("selection_strategy", "priority_then_availability")
            self._log(f"Loaded {len(self._resources)} resources (flat format)")

    def _auto_sync_flat_servers(self, config_data: dict) -> None:
        """Auto-expand flat resources with dynamic_discovery=True or model=None."""
        for name, entry in config_data.get("resources", {}).items():
            if not isinstance(entry, dict):
                continue
            if entry.get("dynamic_discovery") or entry.get("model") is None:
                if entry.get("base_url", "").startswith("http://localhost"):
                    try:
                        self.sync_local_server_models(name)
                    except Exception as e:
                        self._log(f"Auto-sync failed for '{name}': {e}", "warning")

    def _parse_legacy_resources(self, data: dict) -> None:
        """Parse legacy llm_config.json format with local_models/api_models nesting."""
        with self._lock:
            self._resources.clear()

            # local_models → LLMResource with type="local"
            for rid, rconf in data.get("local_models", {}).items():
                if not isinstance(rconf, dict):
                    continue
                rconf = dict(rconf)
                rconf.setdefault("type", "local")
                rconf.setdefault("provider", "openai")
                # local_models use "server_url" or "path" — base_url defaults to empty
                rconf.setdefault("base_url", rconf.get("server_url") or "")
                resource = self._parse_resource(rid, rconf)
                self._resources[rid] = resource
                if rid not in self._usage:
                    self._usage[rid] = UsageRecord()

            # api_models → flat entries or nested sub-accounts
            for name, api_conf in data.get("api_models", {}).items():
                if not isinstance(api_conf, dict) or not api_conf:
                    continue
                if api_conf.get("provider"):
                    # Flat entry — register directly
                    rconf = dict(api_conf)
                    rconf.setdefault("type", "api")
                    resource = self._parse_resource(name, rconf)
                    self._resources[name] = resource
                    if name not in self._usage:
                        self._usage[name] = UsageRecord()
                else:
                    # Nested sub-accounts: register as "{parent}_{child}"
                    for sub_name, sub_conf in api_conf.items():
                        if not isinstance(sub_conf, dict) or not sub_conf.get("provider"):
                            continue
                        rid = f"{name}_{sub_name}"
                        rconf = dict(sub_conf)
                        rconf.setdefault("type", "api")
                        resource = self._parse_resource(rid, rconf)
                        self._resources[rid] = resource
                        if rid not in self._usage:
                            self._usage[rid] = UsageRecord()

            self._tier_policy = data.get("tier_policy", {})
            self._selection_strategy = data.get("selection_strategy", "priority_then_availability")
            self._log(f"Loaded {len(self._resources)} resources (legacy format)")

    def _auto_sync_local_servers(self, config_data: dict) -> None:
        """
        After loading config, auto-expand any local server entry that has
        ``dynamic_discovery: true`` OR has ``model: null`` into per-model entries.
        Runs outside the lock — calls sync_local_server_models() which re-acquires it.
        """
        for name, entry in config_data.get("api_models", {}).items():
            if not isinstance(entry, dict) or not entry.get("provider"):
                continue
            if entry.get("dynamic_discovery") or entry.get("model") is None:
                if entry.get("type") == "local" or entry.get("base_url", "").startswith("http://localhost"):
                    try:
                        self.sync_local_server_models(name)
                    except Exception as e:
                        self._log(f"Auto-sync failed for '{name}': {e}", "warning")

    def _maybe_reload_runtime_state(self):
        """Reload config/env when changed by another client/process (checks both config layers)."""
        from app.config.config_loader import MEMORY_CONFIG_DIR

        codebase_path = Path(self._config_path)
        runtime_path = Path(MEMORY_CONFIG_DIR) / codebase_path.name

        codebase_changed = codebase_path.exists() and (
            self._config_mtime_ns is None
            or codebase_path.stat().st_mtime_ns != self._config_mtime_ns
        )
        runtime_changed = runtime_path.exists() and (
            self._runtime_mtime_ns is None
            or runtime_path.stat().st_mtime_ns != self._runtime_mtime_ns
        )
        config_changed = codebase_changed or runtime_changed

        env_changed = self.SANDBOX_ENV_FILE.exists() and (
            self._env_mtime_ns is None
            or self.SANDBOX_ENV_FILE.stat().st_mtime_ns != self._env_mtime_ns
        )

        if not config_changed and not env_changed:
            return

        self._log(
            f"Detected external update (config_changed={config_changed}, env_changed={env_changed}); reloading",
            "info",
        )
        # Load env first so fresh keys are present when resources are parsed.
        self._load_sandbox_env()
        self._load_config()

    def _parse_tier(self, value: str) -> ResourceTier:
        """Parse a tier string, falling back to FREE for unrecognised values."""
        try:
            return ResourceTier(value)
        except ValueError:
            self._log(f"Unknown tier value '{value}', treating as 'free'", "warning")
            return ResourceTier.FREE

    def _parse_resource(self, rid: str, conf: Dict[str, Any]) -> LLMResource:
        # Resolve API key: inline api_key wins; otherwise resolve from key_var/api_key_env;
        # final fallback: resolve_llm_resource() reads layered llm_config.json directly.
        from app.llm.unified_client import UnifiedLLMClient
        credential_engine = bool(conf.get("credential_engine"))
        key_source = None
        if credential_engine:
            # The key comes from the engine, at the moment it is needed. Nothing from env is read, so a
            # migrated resource cannot quietly keep working off a leftover local key.
            from app.scheduler.credential_engine_client import get_credential_engine_client
            key_source = get_credential_engine_client().key_source(rid)
            api_key, api_key_env = None, None
        else:
            api_key = UnifiedLLMClient.resolve_key(rid, conf, env_override=self._sandbox_env)
            api_key_env = conf.get("key_var") or conf.get("api_key_env")

        rate_limit = None
        if "rate_limit" in conf:
            rl = conf["rate_limit"]
            rate_limit = RateLimit(
                max_calls_per_window=rl.get("max_calls_per_window", 0),
                window_seconds=rl.get("window_seconds", 3600),
                min_interval_seconds=rl.get("min_interval_seconds", 0.0),
            )

        budget = None
        if "budget" in conf:
            b = conf["budget"]
            budget = Budget(
                max_calls_per_window=b.get("max_calls_per_window", 0),
                window_seconds=b.get("window_seconds", 18000),
                reserved_for_user_pct=b.get("reserved_for_user_pct", 20.0),
            )

        quotas: List[resource_quota.QuotaWindow] = []
        pace: Optional[Dict[str, Any]] = None
        config_error: Optional[str] = None
        try:
            quotas = resource_quota.parse_windows(conf.get("quotas"))
            resource_quota.validate_source(conf.get("quota_source"))
            pace = resource_quota.parse_pace(conf.get("pace"))
            pool = conf.get("quota_pool")
            if pool and pool in self._quota_pool_errors:
                raise ValueError(self._quota_pool_errors[pool])
            if pool and pool not in self._quota_pools:
                raise ValueError(f"quota_pool {pool!r} is not defined in quota_pools")
        except (ValueError, TypeError) as e:
            # A quota that cannot be read must not be ignored (the resource
            # could overspend its plan), and must not take the whole pool down:
            # this one resource is disabled and the reason is surfaced.
            config_error = f"invalid quotas: {e}"
            self._log(f"Resource '{rid}' disabled: {config_error}", "error")

        # One resource, several routes: "endpoints" maps a network scope to a base_url; the pool's
        # network_preference picks the first scope the resource has. No match disables the resource
        # (no silent use of a route the owner did not list).
        base_url = conf.get("base_url", "")
        endpoints = conf.get("endpoints")
        if endpoints is not None:
            if (not isinstance(endpoints, dict) or not endpoints
                    or any(k not in self.NETWORK_SCOPES or not str(v).startswith(("http://", "https://"))
                           for k, v in endpoints.items())):
                config_error = f"endpoints {endpoints!r} must map {list(self.NETWORK_SCOPES)} scopes to http(s) urls"
                self._log(f"Resource '{rid}' disabled: {config_error}", "error")
            else:
                chosen = next((s for s in self._network_preference if s in endpoints), None)
                if chosen is None:
                    config_error = (f"no endpoint on {list(self._network_preference)} (has {sorted(endpoints)})")
                    self._log(f"Resource '{rid}' disabled: {config_error}", "error")
                else:
                    base_url = endpoints[chosen]

        data_scope = conf.get("data_scope") or derive_data_scope(base_url)
        if data_scope not in DATA_SCOPES:
            config_error = f"data_scope {data_scope!r} must be one of {list(DATA_SCOPES)}"
            self._log(f"Resource '{rid}' disabled: {config_error}", "error")

        # OpenRouter is free-only here: a paid model on a free_api resource would spend real credit. The refresh job
        # only ever adds ':free' models; this stops a hand edit or a resource_add from adding any other.
        if "openrouter.ai" in (base_url or "").lower():
            model_id = conf.get("model", "")
            if not (model_id.endswith(":free") or model_id == "openrouter/free"):
                config_error = f"OpenRouter model {model_id!r} is not a free model (':free' or 'openrouter/free' only)"
                self._log(f"Resource '{rid}' disabled: {config_error}", "error")

        timeout_seconds = conf.get("timeout_seconds")
        if timeout_seconds is not None and (isinstance(timeout_seconds, bool)
                                            or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0):
            config_error = f"timeout_seconds {timeout_seconds!r} must be a positive number"
            self._log(f"Resource '{rid}' disabled: {config_error}", "error")

        return LLMResource(
            id=rid,
            type=conf.get("type", "local"),
            provider=conf.get("provider", "openai"),
            base_url=base_url,
            model=conf.get("model", ""),
            tier=self._parse_tier(conf.get("tier", "free")),
            priority=conf.get("priority", 1),
            priority_pinned=bool(conf.get("priority_pinned", False)),
            size_gb=conf.get("size_gb"),
            vram_gb=conf.get("vram_gb"),
            task_types=conf.get("task_types", []),
            load_mode=conf.get("load_mode", "cloud"),
            approval=conf.get("approval", "none"),
            credential_route=conf.get("credential_route"),
            max_concurrent_requests=conf.get("max_concurrent_requests"),
            timeout_seconds=float(timeout_seconds) if timeout_seconds is not None and not config_error else None,
            health_check=conf.get("health_check", True),
            health_check_model=conf.get("health_check_model", True),
            health_path=conf.get("health_path", "/models"),
            health_probe=conf.get("health_probe"),
            data_scope=data_scope,
            health_group=conf.get("health_group"),
            health_probe_interval_s=float(conf.get("health_probe_interval_s", 21600.0)),
            enabled=conf.get("enabled", True) and config_error is None,
            quotas=quotas,
            pace=pace,
            quota_source=conf.get("quota_source"),
            quota_pool=conf.get("quota_pool"),
            priority_while_quota=conf.get("priority_while_quota"),
            harvest=conf.get("harvest"),
            config_error=config_error,
            api_key=api_key,
            api_key_env=api_key_env,
            credential_engine=credential_engine,
            key_source=key_source,
            context_limit=conf.get("context_limit", 32768),
            output_limit=conf.get("output_limit", 8192),
            input_limit=conf.get("input_limit"),
            limits_source=("config" if conf.get("limits_source") == "config" else "auto"),
            traits=dict(conf.get("traits") or {}),
            description=conf.get("description", ""),
            account_group=conf.get("account_group"),
            capabilities=conf.get("capabilities", []),
            rate_limit=rate_limit,
            budget=budget,
        )

    def acquire(
        self,
        tier_preference: Optional[List[ResourceTier]] = None,
        min_context: int = 0,
        min_output: int = 0,
        exclude_ids: Optional[set] = None,
        max_data_scope: Optional[str] = None,
    ) -> Optional[LLMResource]:
        """
        Acquire the best available resource matching constraints.

        max_data_scope: widest place the request's data may go (see DATA_SCOPES). A busy resource
        inside the scope is only penalised, so the request queues there instead of leaving the scope.

        exclude_ids: skip these resource IDs (used to avoid re-selecting a
        resource that just failed within the current task run).

        Returns None if no resource is available.
        """
        if tier_preference is None:
            tier_preference = [ResourceTier.FREE, ResourceTier.FREE_API]
        if max_data_scope is not None and max_data_scope not in DATA_SCOPES:
            raise ValueError(f"max_data_scope {max_data_scope!r} must be one of {list(DATA_SCOPES)}")

        with self._lock:
            self._maybe_reload_runtime_state()
            candidates = [
                r for r in self._resources.values()
                if self._exclusion_reason(r, tier_preference, min_context, min_output, exclude_ids,
                                          max_data_scope=max_data_scope) is None
            ]

            if not candidates:
                return None

            # Sort by effective priority: a resource's configured `priority`,
            # plus LOAD_PENALTY if it's a local model NOT currently resident
            # in VRAM. This is a penalty, not an absolute filter — a resource
            # far enough ahead on raw priority can still win over a loaded
            # one, since cold-loading (or LMStudio evicting something to make
            # room) is a legitimate outcome the system should still be able
            # to choose, not something to prevent outright. Non-local
            # (API/paid) resources are never penalized — "loaded" only means
            # something for local backends.
            loaded_ids = self.get_loaded_resource_ids()

            busy_ids = self.get_busy_resource_ids()
            candidates.sort(key=lambda r: self._effective_priority(r, loaded_ids, busy_ids))

            # For resources in the same account_group, apply round-robin
            best = candidates[0]
            group = best.account_group
            if group:
                group_candidates = [c for c in candidates if c.account_group == group]
                if len(group_candidates) > 1:
                    idx = self._group_counters.get(group, 0) % len(group_candidates)
                    best = group_candidates[idx]
                    self._group_counters[group] = idx + 1

            self._note_overflow(best, lambda r: self._exclusion_reason(
                r, tier_preference, min_context, min_output, exclude_ids, max_data_scope=max_data_scope))
            self._shadow_compare("acquire", best, tier_preference, min_context, min_output, exclude_ids, max_data_scope)
            return best

    def _configure_shadow(self, on: bool) -> None:
        if not on:
            self._shadow = None
            return
        if self._shadow is None:
            from app.scheduler.credential_engine_client import get_credential_engine_client
            from app.scheduler.engine_shadow import ShadowSelector
            self._shadow = ShadowSelector(get_credential_engine_client, self.SHADOW_LOG_FILE)

    def _shadow_compare(self, kind: str, best: LLMResource, tier_preference, min_context, min_output, exclude_ids,
                        max_data_scope=None, required_caps=None) -> None:
        """Ask the engine the same question on the side and log whether it agrees (see engine_shadow). Never affects the pick."""
        if self._shadow is None:
            return
        req: Dict[str, Any] = {"tiers": [t.value for t in tier_preference], "min_context": min_context,
                               "min_output": min_output, "exclude_ids": sorted(exclude_ids or [])}
        if max_data_scope:
            req["max_data_scope"] = max_data_scope
        if required_caps:
            req["capabilities"] = sorted(required_caps)
        if best.tier == ResourceTier.PAID:
            req["paid_approved"] = [best.id]
        from app.scheduler import profile_demand
        self._shadow.compare(kind, {"id": best.id, "group": best.account_group, "tier": best.tier.value}, req,
                             profile_demand=profile_demand.current())

    def _note_overflow(self, chosen: LLMResource, excluded_reason) -> None:
        """Caller holds the lock. If a resource that would have outranked `chosen` was skipped because its quota
        or budget is used up, append who was displaced and who served instead (and at which tier)."""
        try:
            chosen_rank = self._rank_priority(chosen)
            displaced = []
            for r in self._resources.values():
                if r.id == chosen.id or not (r.quotas or r.quota_source or r.quota_pool or r.budget):
                    continue
                would = r.priority_while_quota if r.priority_while_quota is not None else r.priority
                if would >= chosen_rank:
                    continue
                why = excluded_reason(r)
                if why and (why.startswith("quota exhausted") or why == "budget exhausted"):
                    displaced.append([r.id, why, would])
            if not displaced:
                return
            self.OVERFLOW_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self.OVERFLOW_LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.time(), "chosen": chosen.id, "chosen_tier": chosen.tier.value,
                                    "chosen_rank": chosen_rank, "displaced": displaced}) + "\n")
        except Exception as e:  # recording must never break routing, but a lost record is surfaced, not hidden
            self._log(f"Could not record overflow for '{chosen.id}': {e}", "error")

    def detect_new_resources(self) -> List[str]:
        """Return enabled resource ids not seen before, then remember them.

        With no remembered set yet, the current resources are recorded silently:
        telling the user about every pre-existing resource is noise, not news.
        """
        with self._lock:
            current = sorted(r.id for r in self._resources.values() if r.enabled)
        try:
            known = set(json.loads(self.KNOWN_IDS_FILE.read_text(encoding="utf-8")))
            first_run = False
        except FileNotFoundError:
            known, first_run = set(), True
        new = [] if first_run else [rid for rid in current if rid not in known]
        self.KNOWN_IDS_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.KNOWN_IDS_FILE.write_text(json.dumps(sorted(known | set(current))), encoding="utf-8")
        return new

    # Probes in a row that must agree before a failure is worth telling the user
    # about. Routing reacts to the first failed probe; notification does not -- a
    # single provider 500 (seen 2026-10-08, Google /models) is not an outage.
    FAILURE_CONFIRM_PROBES = 2

    # How soon an account whose last completion probe was not LIVE is probed again (costs one call of its quota).
    ACCOUNT_PROBE_RETRY_S = 900.0

    def probe_resource(self, resource_id: str) -> Optional[Dict[str, Any]]:
        """Probe one resource's endpoint; return a transition when the user should hear of one.

        Network I/O happens outside the lock. The health state used for routing
        updates on every probe. A transition is returned only once the state has
        been confirmed (failures need FAILURE_CONFIRM_PROBES agreeing probes) and
        differs from what the user was last told, so a blip that recovers on its
        own is never reported, and a recovery is only reported after a failure was.
        """
        with self._lock:
            resource = self._resources.get(resource_id)
            if resource is None or not resource.enabled or not resource.health_check:
                self._health.pop(resource_id, None)
                self._probe_streak.pop(resource_id, None)
                self._notified_state.pop(resource_id, None)
                return None
            base_url, api_key, path = resource.base_url, resource.api_key or "", resource.health_path
            expect = resource.model if resource.health_check_model and resource.model else None
        result = resource_health.probe_endpoint(base_url, api_key, path=path, expect_model=expect)
        account = self._account_probe(resource)
        if account is not None and account.state in (resource_health.AUTH_FAILED, resource_health.UNREACHABLE):
            result = account  # the account itself is unusable: gate every model on it
        with self._lock:
            previous = self._health.get(resource_id)
            result.since = previous.since if previous and previous.state == result.state else result.checked_at
            self._health[resource_id] = result

            # A live endpoint outranks the call-error breaker: errors counted
            # while the endpoint was down (or before we had ever probed it) say
            # nothing about its health now, and would otherwise keep a recovered
            # resource out of rotation until the idle timeout expires.
            usage = self._usage.get(resource_id)
            if (
                result.state == resource_health.LIVE
                and usage and usage.consecutive_errors > 0
                and (previous is None or previous.state != resource_health.LIVE)
            ):
                usage.consecutive_errors = 0
                self._persist_usage()

            last_state, count = self._probe_streak.get(resource_id, (None, 0))
            count = count + 1 if last_state == result.state else 1
            self._probe_streak[resource_id] = (result.state, count)

            needed = 1 if result.state == resource_health.LIVE else self.FAILURE_CONFIRM_PROBES
            if count < needed:
                return None
            told = self._notified_state.get(resource_id)
            if told == result.state:
                return None
            self._notified_state[resource_id] = result.state
            return {
                "resource_id": resource_id,
                "from": told,
                "to": result.state,
                "detail": result.detail,
                "since": result.since,
            }

    def _account_probe(self, resource: "LLMResource") -> Optional["resource_health.ProbeResult"]:
        """Result of the account-level completion probe for this resource's health_group, or None.

        Only the first enabled resource of the group sends the completion (a probe costs one
        call of the account's quota); the others reuse its latest result. A fresh result is
        reused until health_probe_interval_s has passed.
        """
        if resource.health_probe != "completion" or not resource.health_group:
            return None
        group = resource.health_group
        with self._lock:
            lead = next((r for r in self._resources.values() if r.enabled and r.health_group == group), None)
            cached = self._group_probe.get(group)
            # A good answer is trusted for the whole interval; anything else is asked again soon, so one bad
            # probe cannot keep an account out of the pool for hours.
            ttl = resource.health_probe_interval_s if cached and cached[1].state == resource_health.LIVE \
                else min(resource.health_probe_interval_s, self.ACCOUNT_PROBE_RETRY_S)
            fresh = cached is not None and time.time() - cached[0] < ttl
            if fresh or lead is None or lead.id != resource.id:
                return cached[1] if cached else None
            base_url, key, model = resource.base_url, resource.api_key or "", resource.model
        result = resource_health.probe_completion(base_url, key, model)
        with self._lock:
            self._group_probe[group] = (time.time(), result)
        return result

    def probe_all(self) -> List[Dict[str, Any]]:
        """Probe every enabled resource; return the state transitions observed."""
        with self._lock:
            ids = [r.id for r in self._resources.values() if r.enabled]
        transitions = []
        for rid in ids:
            t = self.probe_resource(rid)
            if t:
                transitions.append(t)
            self.refresh_provider_quota(rid)
        return transitions

    def get_health(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {rid: h.to_dict() for rid, h in self._health.items()}

    def _exclusion_reason(
        self,
        resource: LLMResource,
        tier_preference: List[ResourceTier],
        min_context: int = 0,
        min_output: int = 0,
        exclude_ids: Optional[set] = None,
        required_caps: Optional[set] = None,
        max_data_scope: Optional[str] = None,
    ) -> Optional[str]:
        """Why acquire() would skip this resource, or None if it is a candidate.

        The single source of truth for eligibility: acquire(), selection_order()
        and the 'no resource available' error all use it, so what is displayed
        cannot drift from what is selected. Caller holds the lock.
        """
        if not resource.enabled:
            return f"disabled ({resource.config_error})" if resource.config_error else "disabled"
        if exclude_ids and resource.id in exclude_ids:
            return "excluded for this task (failed earlier in the run)"
        if resource.tier not in tier_preference:
            return f"tier {resource.tier.value} not in {[t.value for t in tier_preference]}"
        if max_data_scope is not None and (
            resource.data_scope not in DATA_SCOPES
            or DATA_SCOPES.index(resource.data_scope) > DATA_SCOPES.index(max_data_scope)
        ):
            return f"data scope {resource.data_scope} is wider than the allowed {max_data_scope}"
        if resource.tier == ResourceTier.PAID and resource.id not in self._approved_paid:
            return "paid tier, not approved"
        if resource.context_limit < min_context:
            return f"context {resource.context_limit} < required {min_context}"
        if resource.output_limit < min_output:
            return f"output limit {resource.output_limit} < required {min_output}"
        if required_caps and not required_caps.issubset(set(resource.capabilities)):
            return f"missing capabilities {sorted(required_caps - set(resource.capabilities))}"
        if self._is_rate_limited(resource):
            return "rate limited"
        if not self._is_budget_available(resource):
            exhausted = [w.name for w in self.quota_status(resource.id) if w.exhausted]
            return f"quota exhausted ({', '.join(exhausted)})" if exhausted else "budget exhausted"
        status = self._compute_status(resource)
        if status in (ResourceStatus.UNREACHABLE, ResourceStatus.AUTH_FAILED, ResourceStatus.MODEL_MISSING):
            health = self._health.get(resource.id)
            return f"{status.value}" + (f": {health.detail}" if health else "")
        return self._memory_fit_reason(resource)

    def _memory_fit_reason(self, resource: LLMResource) -> Optional[str]:
        """Why loading this local model would be unsafe, or None.

        Cumulative memory of loaded local models caused a whole-machine crash
        (2026-10-03). A local model that is not resident may be routed to only if
        its estimated VRAM fits under memory_ceiling_gb together with what is already
        loaded. An unknown size fails closed: we cannot verify the fit. Resident
        models are never gated, and no ceiling configured means no gate.
        """
        ceiling = self._memory_ceiling_gb
        if ceiling is None or resource.type != "local":
            return None
        loaded_ids = self.get_loaded_resource_ids()
        if resource.id in loaded_ids:
            return None
        if resource.vram_gb is None:
            return f"memory fit unknown: vram_gb not set for a cold local model (ceiling {ceiling:g} GB)"
        resident = sum((self._resources[i].vram_gb or self._resources[i].size_gb or 0.0)
                       for i in loaded_ids if i in self._resources)
        if resident + resource.vram_gb > ceiling:
            return (f"loading would exceed the memory ceiling "
                    f"({resident:.1f} GB resident + {resource.vram_gb:.1f} GB > {ceiling:g} GB)")
        return None

    def _effective_priority(self, r: LLMResource, loaded_ids: set, busy_ids: Optional[set] = None) -> tuple:
        """Selection rank: configured/quota-aware priority, plus LOAD_PENALTY for a
        local model that is not resident in VRAM and BUSY_PENALTY for one that is
        generating or queued (penalties, not filters: a busy local can still win
        when nothing else is eligible)."""
        is_cold_local = r.type == "local" and r.id not in loaded_ids
        penalty = self.LOAD_PENALTY if is_cold_local else 0
        if busy_ids and r.id in busy_ids:
            penalty += self.BUSY_PENALTY
        # Equal rank: the paced resource whose allowance is closest to expiring unused goes first
        # (resource_quota.urgency); otherwise config order would decide between two subscriptions.
        urgent = resource_quota.urgency(self.quota_status(r.id), time.time()) if r.pace is not None else 0.0
        return (self._rank_priority(r) + penalty, 1 if is_cold_local else 0, -urgent)

    def selection_order(
        self,
        tier_preference: Optional[List[ResourceTier]] = None,
        min_context: int = 0,
        min_output: int = 0,
        exclude_ids: Optional[set] = None,
        max_data_scope: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Every resource in the order acquire() would pick them, then the ones it would not, with reasons."""
        tiers = tier_preference or [ResourceTier.FREE, ResourceTier.FREE_API]
        loaded_ids = self.get_loaded_resource_ids()
        busy_ids = self.get_busy_resource_ids()
        with self._lock:
            rows = []
            for r in self._resources.values():
                reason = self._exclusion_reason(r, tiers, min_context, min_output, exclude_ids,
                                                max_data_scope=max_data_scope)
                key = self._effective_priority(r, loaded_ids, busy_ids)
                rows.append({
                    "id": r.id, "tier": r.tier.value, "model": r.model, "data_scope": r.data_scope,
                    "configured_priority": r.priority,
                    "rank_priority": self._rank_priority(r),
                    "cold_load_penalty": key[1] == 1,
                    "busy": r.id in busy_ids,
                    "effective_priority": key[0],
                    "_tie": key[1:],
                    "eligible": reason is None,
                    "excluded_because": reason,
                })
        rows.sort(key=lambda x: (not x["eligible"], x["effective_priority"], x["_tie"], x["id"]))
        for x in rows:
            x.pop("_tie")
        for i, row in enumerate(r for r in rows if r["eligible"]):
            row["position"] = i + 1
        return rows

    def rejection_summary(self, tier_preference=None, min_context=0, min_output=0, exclude_ids=None,
                          max_data_scope=None) -> str:
        """One line per resource explaining why nothing could be acquired."""
        rows = self.selection_order(tier_preference, min_context, min_output, exclude_ids, max_data_scope)
        return "; ".join(f"{r['id']}: {r['excluded_because']}" for r in rows if not r["eligible"]) or "no resources configured"

    def _rank_priority(self, r: LLMResource) -> int:
        """Selection rank (lower wins). Callers only rank resources that already
        passed the availability filters, so a quota-bearing resource that reaches
        this point has headroom in every window. With `pace` it also has to be at
        or behind its pace line (resource_quota.on_pace), so a subscription is
        spent evenly -- and freely once the allowance is about to expire. A paced
        resource with no priority_while_quota ranks priority + pace.ahead_penalty
        while ahead of its line (a free daily pool, demoted behind the subscriptions)."""
        if r.pace is None:
            if r.priority_while_quota is not None and (r.quotas or r.quota_source):
                return r.priority_while_quota
            return r.priority
        if not (r.quotas or r.quota_source or r.quota_pool):
            return r.priority
        on = resource_quota.on_pace(self.quota_status(r.id), time.time(), r.pace)
        if r.priority_while_quota is not None:
            return r.priority_while_quota if on else r.priority
        return r.priority if on else r.priority + r.pace["ahead_penalty"]

    def budget_report(self, resource_id: str) -> List[Dict[str, Any]]:
        """Per quota window: the agent's share, what is spent, what the pace line allows now, what is left per day."""
        with self._lock:
            r = self._resources.get(resource_id)
        if r is None:
            raise ValueError(f"unknown resource_id: {resource_id}")
        return resource_quota.budget_report(self.quota_status(resource_id), time.time(), r.pace)

    def find_tier_restriction_conflict(self, tiers: List[ResourceTier]) -> Optional[str]:
        """
        Describe how an explicit tier restriction hides better-priority resources.

        acquire() filters strictly on tier, so a task pinned to ['free_api']
        never sees a higher-priority local model (found 2026-10-07: the
        sentinel burned through every cloud account and died while the two
        resident local models sat idle). Returns None when the restriction
        costs nothing; otherwise a message naming the hidden resources.
        Paid resources are ignored: they are gated by approval, not priority.
        """
        with self._lock:
            enabled = [
                r for r in self._resources.values()
                if r.enabled and r.tier != ResourceTier.PAID
            ]
            allowed = [r for r in enabled if r.tier in tiers]
            best_allowed = min((r.priority for r in allowed), default=None)
            hidden = [
                r for r in enabled
                if r.tier not in tiers and (best_allowed is None or r.priority < best_allowed)
            ]
            if not hidden:
                return None
            hidden.sort(key=lambda r: r.priority)
            hidden_desc = ", ".join(f"{r.id} (priority {r.priority}, tier {r.tier.value})" for r in hidden)
            best_desc = f"priority {best_allowed}" if best_allowed is not None else "no enabled resource"
            return (
                f"tier_preference {[t.value for t in tiers]} hides higher-priority resources: "
                f"{hidden_desc}; best allowed has {best_desc}"
            )

    def acquire_by_id(self, resource_id: str) -> Optional[LLMResource]:
        """
        Acquire a specific resource by ID, applying the same availability checks as acquire().

        Returns None if the resource doesn't exist, is disabled, rate-limited, or unreachable.
        """
        with self._lock:
            self._maybe_reload_runtime_state()
            resource = self._resources.get(resource_id)
            if resource is None or not resource.enabled:
                return None
            if self._is_rate_limited(resource):
                return None
            if not self._is_budget_available(resource):
                return None
            if self._compute_status(resource) in (ResourceStatus.UNREACHABLE, ResourceStatus.AUTH_FAILED, ResourceStatus.MODEL_MISSING):
                return None
            fit = self._memory_fit_reason(resource)
            if fit:
                self._log(f"acquire_by_id('{resource_id}') refused: {fit}", "error")
                return None
            return resource

    def _parse_requirements(self, requirements: Dict[str, Any]):
        tier_strs = requirements.get("tier", DEFAULT_TIER_PREFERENCE)
        if isinstance(tier_strs, str):
            tier_strs = [tier_strs]
        tier_preference = []
        for t in tier_strs:
            try:
                tier_preference.append(ResourceTier(t))
            except ValueError:
                self._log(f"acquire_by_requirements: unknown tier '{t}', skipping", "warning")
        if not tier_preference:
            tier_preference = [ResourceTier.FREE, ResourceTier.FREE_API]
        return (tier_preference, requirements.get("min_context", 0), requirements.get("min_output", 0),
                set(requirements.get("capabilities", [])))

    def requirements_rejection_summary(self, requirements: Dict[str, Any], exclude_ids: Optional[set] = None) -> str:
        """Per-resource reasons nothing satisfied these requirements (same checks as acquire_by_requirements)."""
        tiers, min_ctx, min_out, caps = self._parse_requirements(requirements)
        with self._lock:
            parts = []
            for r in self._resources.values():
                reason = self._exclusion_reason(r, tiers, min_ctx, min_out, exclude_ids, caps)
                if reason:
                    parts.append(f"{r.id}: {reason}")
        return "; ".join(parts) or "no resources configured"

    def acquire_by_requirements(
        self,
        requirements: Dict[str, Any],
        exclude_ids: Optional[set] = None,
    ) -> Optional[LLMResource]:
        """
        Acquire the best available resource matching structured requirements.

        requirements keys (all optional):
            tier (str | list[str]):    e.g. "free" or ["free", "free_api"]
            min_context (int):         minimum context_limit required
            min_output (int):          minimum output_limit required
            capabilities (list[str]): resource must declare all listed capabilities

        exclude_ids: skip these resource IDs (used to avoid re-selecting a
        resource that just failed within the current task run).

        Returns None if nothing satisfies the requirements.
        """
        tier_preference, min_context, min_output, required_caps = self._parse_requirements(requirements)

        with self._lock:
            self._maybe_reload_runtime_state()
            candidates = [
                r for r in self._resources.values()
                if self._exclusion_reason(r, tier_preference, min_context, min_output, exclude_ids, required_caps) is None
            ]

            if not candidates:
                return None

            # Same ranking as acquire(): this path used to sort on raw priority and
            # so ignored cold-load and busy state for every role with resource_requirements.
            loaded_ids = self.get_loaded_resource_ids()
            busy_ids = self.get_busy_resource_ids()
            candidates.sort(key=lambda r: self._effective_priority(r, loaded_ids, busy_ids))
            best = candidates[0]
            group = best.account_group
            if group:
                group_candidates = [c for c in candidates if c.account_group == group]
                if len(group_candidates) > 1:
                    idx = self._group_counters.get(group, 0) % len(group_candidates)
                    best = group_candidates[idx]
                    self._group_counters[group] = idx + 1
            self._note_overflow(best, lambda r: self._exclusion_reason(
                r, tier_preference, min_context, min_output, exclude_ids, required_caps))
            self._shadow_compare("requirements", best, tier_preference, min_context, min_output, exclude_ids,
                                 required_caps=required_caps)
            return best

    _PROVIDER_WIDE_MARKERS = ("temporarily overloaded", "provider_overloaded", "(code 503)", "bad gateway", "(code 502)")

    def _count_provider_wide_failure(self, resource_id: str, error_message: Optional[str]) -> None:
        """An overloaded/down provider fails every account of the same model alike: count it against all of
        them, so the breaker trips once instead of once per account (8 free Nemotron entries = 40 wasted calls)."""
        text = (error_message or "").lower()
        if not any(m in text for m in self._PROVIDER_WIDE_MARKERS):
            return
        origin = self._resources.get(resource_id)
        if origin is None:
            return
        for rid, other in self._resources.items():
            if rid == resource_id or other.model != origin.model or other.base_url != origin.base_url:
                continue
            sibling = self._usage.setdefault(rid, UsageRecord())
            sibling.consecutive_errors += 1
            sibling.last_call_at = time.time()

    def record_usage(
        self,
        resource_id: str,
        tokens_used: int = 0,
        success: bool = True,
        error_message: Optional[str] = None,
        *,
        token_usage: Optional[Dict[str, Any]] = None,
        model_served: Optional[str] = None,
        duration_ms: Optional[float] = None,
        task_class: Optional[str] = None,
    ):
        """Record a completed LLM call.

        token_usage / model_served / duration_ms / task_class (optional, keyword-only) describe the call for the
        credential engine's usage ledger: token_usage is the provider response's own `usage` dict. A figure the
        provider did not return is stored as unknown, never as zero. Counts and labels only, never content.

        error_message (optional): the raw exception/response text on failure.
        When it classifies as quota_exhausted with a parseable reset time
        (see provider_errors.classify_provider_error), rate_limited_until is
        set instead of relying purely on the blind consecutive_errors
        counter — see UsageRecord.rate_limited_until docstring.
        """
        with self._lock:
            usage = self._usage.get(resource_id)
            if usage is None:
                usage = UsageRecord()
                self._usage[resource_id] = usage

            now = time.time()
            usage.call_timestamps.append(now)
            usage.total_calls += 1
            usage.last_call_at = now

            if success:
                usage.consecutive_errors = 0
                usage.failed_recoveries = 0
                usage.rate_limited_until = None
                resource = self._resources.get(resource_id)
                if resource is not None and resource.quota_pool in self._quota_pools:
                    calls = self._pool_calls.setdefault(resource.quota_pool, deque())
                    calls.append(now)
                    horizon = now - resource_quota.lookback_seconds(self._quota_pools[resource.quota_pool])
                    while calls and calls[0] < horizon:
                        calls.popleft()
                if resource is not None and resource.quotas:
                    usage.quota_calls.append(now)
                    horizon = now - resource_quota.lookback_seconds(resource.quotas)
                    while usage.quota_calls and usage.quota_calls[0] < horizon:
                        usage.quota_calls.popleft()
            else:
                usage.consecutive_errors += 1
                self._count_provider_wide_failure(resource_id, error_message)
                if error_message:
                    from app.scheduler.provider_errors import classify_provider_error
                    _category, rate_limited_until = classify_provider_error(error_message)
                    if rate_limited_until is not None:
                        usage.rate_limited_until = rate_limited_until

            self._persist_usage()
            engine_managed = resource_id in self._resources and self._resources[resource_id].credential_engine
        if engine_managed:
            from app.scheduler.credential_engine_client import call_ledger_fields, get_credential_engine_client
            get_credential_engine_client().report(
                resource_id, success, error_message,
                ledger=call_ledger_fields(token_usage, model_served, duration_ms, task_class, resource_id))

    def resolve_via_service(self, route_id: str) -> Dict[str, Any]:
        """Resolve a credential through the standalone ai-credential-manager
        service instead of local config -- Phase 2 additive first step, see
        credential_manager_client.py's module docstring.

        NOT called from acquire()/record_usage() or any other existing code
        path -- this is an isolated, opt-in method so the service-backed
        path can be proven correct against a real deployed route without
        touching how any currently-running task resolves its LLM resource.
        Raises CredentialManagerError on any failure (unreachable service,
        no grant for this route, etc.) -- no fallback to local config.
        """
        from app.scheduler.credential_manager_client import get_credential_manager_client
        return get_credential_manager_client().resolve_credential(route_id)

    def report_usage_to_service(self, route_id: str, success: bool, error_message: Optional[str] = None) -> Dict[str, Any]:
        """Companion to resolve_via_service() -- reports outcome to the
        service's shared usage ledger. Also not wired into record_usage()."""
        from app.scheduler.credential_manager_client import get_credential_manager_client
        return get_credential_manager_client().report_usage(route_id, success, error_message)

    def get_status(self) -> Dict[str, Any]:
        """Return status of all resources with usage stats."""
        with self._lock:
            self._maybe_reload_runtime_state()
            resources_snapshot = list(self._resources.items())
            usage_snapshot = dict(self._usage)

        # Loaded-state was computed for selection (acquire()'s LOAD_PENALTY)
        # but never surfaced here -- found live 2026-10-03 when a role pinned
        # to a cold model (model_preference bypasses LOAD_PENALTY entirely,
        # see acquire_by_id) thrashed against 56GB of other already-loaded
        # models with no way to see that from status until after the fact.
        loaded_ids = self.get_loaded_resource_ids()

        # Probe local servers outside the lock to avoid blocking
        result = {}
        for rid, resource in resources_snapshot:
            usage = usage_snapshot.get(rid, UsageRecord())
            with self._lock:
                status = self._compute_status(resource)
            model = resource.model or self._probe_live_model(resource)
            result[rid] = {
                "model": model,
                "tier": resource.tier.value,
                "priority": resource.priority,
                "enabled": resource.enabled,
                "status": status.value,
                "health": self._health[rid].to_dict() if rid in self._health else None,
                "quota": [w.to_dict() for w in self.quota_status(rid)],
                "rank_priority": self._rank_priority(resource),
                "budget": resource_quota.budget_report(self.quota_status(rid), time.time(), resource.pace)
                          if (resource.quotas or resource.quota_source) else [],
                "config_error": resource.config_error,
                "quota_source_error": (self._provider_quota.get(rid) or {}).get("error"),
                # Only meaningful for local backends -- API/paid resources
                # have no VRAM-residency concept, so this is omitted for them
                # rather than reported as a misleading False.
                "loaded": (rid in loaded_ids) if resource.type == "local" else None,
                "total_calls": usage.total_calls,
                "consecutive_errors": usage.consecutive_errors,
                "description": resource.description,
                "context_limit": resource.context_limit,
                "output_limit": resource.output_limit,
                "input_limit": resource.input_limit,
            }
        return result

    def _probe_live_model(self, resource: "LLMResource") -> str:
        """For local resources without a configured model, query the server for the active model."""
        models = self._probe_all_models(resource)
        return models[0] if models else ""

    def _probe_all_models(self, resource: "LLMResource") -> list:
        """Query a local server's /v1/models and return all model IDs."""
        import requests as req
        if not resource.base_url:
            return []
        base = resource.base_url.rstrip("/").rstrip("/v1")
        auth = f"Bearer {resource.api_key}" if resource.api_key else ""
        headers = {"Authorization": auth} if auth else {}
        for path in ("/v1/models", "/models"):
            try:
                resp = req.get(f"{base}{path}", headers=headers, timeout=2)
                if resp.status_code == 200:
                    return [m.get("id", "") for m in resp.json().get("data", []) if m.get("id")]
            except Exception:
                pass
        return []

    def sync_local_server_models(self, template_resource_id: str = "lmstudio") -> list:
        """
        Query a local server and expand it into one resource entry per loaded model.

        For each model discovered at {template_resource_id}'s base_url:
          - Creates/updates a resource entry "{template_resource_id}__{slug}" where
            slug is the model id with non-alphanumeric chars replaced by '_'
          - Inherits all settings from the template (api_key, tier, base_url, etc.)
          - Sets the model field explicitly
          - Removes stale entries from a previous sync that are no longer loaded

        Returns list of resource IDs that are now registered.
        """
        with self._lock:
            self._maybe_reload_runtime_state()
            template = self._resources.get(template_resource_id)
            if not template:
                self._log(f"sync_local_server_models: template '{template_resource_id}' not found")
                return []

        model_ids = self._probe_all_models(template)
        if not model_ids:
            self._log(f"sync_local_server_models: no models found at {template.base_url}")
            return []

        prefix = f"{template_resource_id}__"
        active_ids = set()

        with self._lock:
            # Remove stale entries from previous sync
            stale = [rid for rid in list(self._resources) if rid.startswith(prefix)]
            for rid in stale:
                del self._resources[rid]

            # Create one entry per model
            base_priority = template.priority + 1  # slightly lower priority than template
            # User-supplied per-model overrides (explicit wins over registry)
            user_registry = self._loaded_config.get("model_registry", {})
            # Ensure public registry is loaded (no network call if cache is fresh)
            pub_registry = get_registry()
            for i, model_id in enumerate(model_ids):
                slug = "".join(c if c.isalnum() else "_" for c in model_id).strip("_")
                rid = f"{prefix}{slug}"

                # Precedence: user config → public registry cache → template default
                user_spec = user_registry.get(model_id, {})
                pub_spec  = pub_registry.lookup(model_id)

                def _resolve(field, user_val, pub_val, template_val):
                    if user_val is not None:
                        return user_val
                    if pub_val is not None:
                        return pub_val
                    return template_val

                ctx_limit = _resolve(
                    "context_limit",
                    user_spec.get("context_limit"),
                    pub_spec.context_limit if pub_spec else None,
                    template.context_limit,
                )
                out_limit = _resolve(
                    "output_limit",
                    user_spec.get("output_limit"),
                    pub_spec.output_limit if pub_spec else None,
                    template.output_limit,
                )
                inp_limit = _resolve(
                    "input_limit",
                    user_spec.get("input_limit"),
                    pub_spec.input_limit if pub_spec else None,
                    template.input_limit,
                )

                # Personal config overrides win over auto-sync defaults
                per_resource_override = self._loaded_config.get("resources", {}).get(rid, {})
                resource = LLMResource(
                    id=rid,
                    provider=template.provider,
                    base_url=template.base_url,
                    api_key=None if template.key_source else template.api_key,
                    api_key_env=template.api_key_env,
                    credential_engine=template.credential_engine,
                    key_source=template.key_source,
                    model=model_id,
                    context_limit=ctx_limit,
                    output_limit=out_limit,
                    input_limit=inp_limit,
                    type=template.type,
                    tier=template.tier,
                    priority=per_resource_override.get("priority", base_priority + i),
                    enabled=per_resource_override.get("enabled", template.enabled),
                    description=per_resource_override.get("description", f"{model_id} (via {template_resource_id})"),
                    account_group=template.account_group,
                    rate_limit=template.rate_limit,
                    budget=template.budget,
                )
                self._resources[rid] = resource
                if rid not in self._usage:
                    self._usage[rid] = UsageRecord()
                active_ids.add(rid)

        self._log(f"sync_local_server_models: registered {len(active_ids)} models from {template_resource_id}")
        return sorted(active_ids)

    # Smoke test results expire after this many days.  A stale false no longer
    # permanently blocks a resource — it is re-tested on next smoke test run.
    AGENTIC_CAPABLE_TTL_DAYS = 7

    def _load_meta(self) -> None:
        """Load persistent resource metadata (e.g. smoke test results) from disk."""
        if not self.META_FILE.exists():
            return
        try:
            data = json.loads(self.META_FILE.read_text(encoding="utf-8"))
            raw = data.get("agentic_capable", {})
            # Migrate legacy format {resource_id: bool} → {resource_id: {"value": bool, "tested_at": None}}
            migrated: Dict[str, Any] = {}
            for rid, v in raw.items():
                if isinstance(v, bool):
                    migrated[rid] = {"value": v, "tested_at": None}
                elif isinstance(v, dict):
                    migrated[rid] = v
            self._agentic_capable = migrated
            # Restore the loaded-model cache so a process restart doesn't
            # force an immediate `lms ps` shell-out — it's still valid until
            # LOADED_MODEL_CACHE_TTL_SECONDS has elapsed since it was checked.
            loaded_meta = data.get("loaded_models", {})
            if isinstance(loaded_meta, dict):
                self._loaded_resource_ids = set(loaded_meta.get("resource_ids", []))
                self._loaded_models_checked_at = loaded_meta.get("checked_at")
        except Exception:
            pass

    def _save_meta(self) -> None:
        """Persist resource metadata to disk."""
        try:
            data = {
                "agentic_capable": self._agentic_capable,
                "loaded_models": {
                    "resource_ids": sorted(self._loaded_resource_ids),
                    "checked_at": self._loaded_models_checked_at,
                },
            }
            self.META_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _lms_command(self) -> str:
        """Path of the LM Studio CLI. Config key `lms_command` (resource_pool.json), else `lms`
        from PATH. The systemd service does not have ~/.lmstudio/bin on PATH, so without the
        key the residency and busy checks failed on every call (found 2026-10-08)."""
        configured = (getattr(self, "_loaded_config", None) or {}).get("lms_command")
        return str(Path(configured).expanduser()) if configured else "lms"

    def _lms_ps_entries(self, max_age: float) -> list:
        """`lms ps --json` entries, reused if read less than max_age seconds ago.

        One shell-out feeds both the residency check (slow-changing) and the busy
        check (fast-changing). Raises on failure; callers decide how to report it.
        """
        import subprocess

        now = time.time()
        cached = getattr(self, "_lms_ps_cache", None)
        if cached is not None and max_age > 0 and now - cached[1] < max_age:
            return cached[0]
        proc = subprocess.run(
            [self._lms_command(), "ps", "--json"],
            capture_output=True, text=True, timeout=self.LMS_PS_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"`lms ps` exited {proc.returncode}: {proc.stderr[:200]}")
        entries = json.loads(proc.stdout)
        entries = entries if isinstance(entries, list) else []
        self._lms_ps_cache = (entries, now)
        return entries

    def _refresh_loaded_models(self, force: bool = False) -> None:
        """Refresh which LOCAL resources are currently loaded in LMStudio.

        Uses `lms ps --json` (LMStudio's own CLI) rather than hitting the
        HTTP API directly — ad-hoc HTTP probing of LMStudio's endpoints was
        found live to return inconsistent schema-stub responses depending on
        headers; `lms ps` is the stable, documented source of truth for
        "what's actually resident in VRAM right now."

        Cheap but not free, so this only actually shells out if the cache is
        older than LOADED_MODEL_CACHE_TTL_SECONDS or `force=True`. Fails
        open on any error (missing `lms` binary, timeout, bad JSON) — a
        broken loaded-state check must never break resource selection, it
        just means the load-penalty in acquire() won't apply this round.
        """
        now = time.time()
        if not force and self._loaded_models_checked_at is not None:
            if now - self._loaded_models_checked_at < self.LOADED_MODEL_CACHE_TTL_SECONDS:
                return

        try:
            loaded = self._lms_ps_entries(max_age=self.BUSY_CACHE_TTL_SECONDS if not force else 0)
        except Exception as e:
            self._log(f"_refresh_loaded_models: failed to query loaded models: {e}", "warning")
            return

        # Cross-reference LMStudio's loaded identifiers against each local
        # resource's configured `model` field (identifier/modelKey are the
        # same string LMStudio uses for both `lms ps` and the chat-completions
        # `model` parameter our resources reference).
        loaded_model_keys = set()
        for entry in loaded if isinstance(loaded, list) else []:
            if isinstance(entry, dict):
                for field_name in ("identifier", "modelKey", "path"):
                    v = entry.get(field_name)
                    if v:
                        loaded_model_keys.add(v)

        loaded_resource_ids = {
            r.id for r in self._resources.values()
            if r.type == "local" and r.model in loaded_model_keys
        }

        self._loaded_resource_ids = loaded_resource_ids
        self._loaded_models_checked_at = now
        self._save_meta()
        self._log(f"_refresh_loaded_models: {len(loaded_resource_ids)} local resource(s) currently loaded: {sorted(loaded_resource_ids)}")

    # -- request slots -------------------------------------------------------
    @staticmethod
    def _slot_key(r: LLMResource) -> str:
        return f"{r.base_url}|{r.model}"

    @staticmethod
    def _slot_capacity(r: Optional[LLMResource]) -> Optional[int]:
        if r is None:
            return None
        if r.max_concurrent_requests:
            return int(r.max_concurrent_requests)
        return 1 if r.type == "local" else None

    def _slot_saturated_ids(self) -> set:
        """Resources whose model has every slot taken or callers in line: busy NOW, from our own count
        (the cached `lms ps` read can be seconds old, and two tasks start in the same second)."""
        with self._lock:
            out = set()
            for r in self._resources.values():
                cap = self._slot_capacity(r)
                key = self._slot_key(r)
                if cap is not None and (self._slot_active.get(key, 0) >= cap or self._slot_waiters.get(key)):
                    out.add(r.id)
            return out

    @contextlib.asynccontextmanager
    async def slot(self, resource_id: str, owner: Optional[str] = None, max_wait_s: Optional[float] = None):
        """Hold one request slot of the model behind resource_id while a call is in flight.

        Callers wait in arrival order and the wait is visible: it is logged, and added to
        queue_wait_s(owner) so the owner's time budget can leave it out. Waiting longer than max_wait_s
        raises ResourceBusyError. API resources without max_concurrent_requests are not limited."""
        with self._lock:
            r = self._resources.get(resource_id)
        cap = self._slot_capacity(r)
        if cap is None:
            yield 0.0
            return
        key = self._slot_key(r)
        ticket, started, took = object(), time.monotonic(), False
        with self._lock:
            self._slot_waiters.setdefault(key, deque()).append(ticket)
            if owner:
                self._waiting_since[id(ticket)] = (owner, started)
        try:
            while not took:
                with self._lock:
                    q = self._slot_waiters[key]
                    if q[0] is ticket and self._slot_active.get(key, 0) < cap:
                        q.popleft()
                        self._slot_active[key] = self._slot_active.get(key, 0) + 1
                        took = True
                if took:
                    break
                if max_wait_s is not None and time.monotonic() - started > max_wait_s:
                    raise ResourceBusyError(
                        f"{resource_id}: all {cap} request slot(s) stayed taken for {max_wait_s:.0f}s")
                await asyncio.sleep(0.2)
        finally:
            with self._lock:
                self._waiting_since.pop(id(ticket), None)
                if not took:
                    with contextlib.suppress(ValueError):
                        self._slot_waiters[key].remove(ticket)
        waited = time.monotonic() - started
        if owner:
            with self._lock:
                self._queue_wait[owner] = self._queue_wait.get(owner, 0.0) + waited
        if waited >= 1.0:
            self._log(f"{owner or 'a caller'} waited {waited:.0f}s for a free slot on {resource_id}", "info")
        try:
            yield waited
        finally:
            with self._lock:
                self._slot_active[key] = max(0, self._slot_active.get(key, 0) - 1)

    def queue_wait_s(self, owner: str) -> float:
        """Seconds this owner has spent in line for a slot, including a wait still going on."""
        now = time.monotonic()
        with self._lock:
            ongoing = sum(now - t0 for o, t0 in self._waiting_since.values() if o == owner)
            return self._queue_wait.get(owner, 0.0) + ongoing

    def clear_queue_wait(self, owner: str) -> None:
        with self._lock:
            self._queue_wait.pop(owner, None)

    def get_busy_resource_ids(self) -> set:
        """Local resources whose model is generating or has queued requests right now.

        Reads `lms ps --json` (status / queued), so load from any client of the
        server counts. Cached for BUSY_CACHE_TTL_SECONDS. On a failed query the
        busy set is empty (selection proceeds on priority) and the failure is logged.
        """
        return self._lms_busy_ids() | self._slot_saturated_ids()

    def _lms_busy_ids(self) -> set:
        now = time.time()
        with self._lock:
            if self._busy_checked_at is not None and now - self._busy_checked_at < self.BUSY_CACHE_TTL_SECONDS:
                return set(self._busy_resource_ids)
            local = {r.id: r.model for r in self._resources.values() if r.type == "local"}
        if not local:
            return set()
        try:
            entries = self._lms_ps_entries(max_age=self.BUSY_CACHE_TTL_SECONDS)
        except Exception as e:
            self._log(f"get_busy_resource_ids: cannot read local load ({type(e).__name__}: {e}); busy state unknown", "warning")
            entries = None
        busy_keys = set()
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and (entry.get("status", "idle") != "idle" or (entry.get("queued") or 0) > 0):
                busy_keys.update(v for v in (entry.get("identifier"), entry.get("modelKey"), entry.get("path")) if v)
        busy = {rid for rid, model in local.items() if model in busy_keys}
        with self._lock:
            self._busy_resource_ids, self._busy_checked_at = busy, now
        return set(busy)

    def get_loaded_resource_ids(self) -> set:
        """Return the set of resource IDs currently loaded in VRAM (lazy-refreshed)."""
        with self._lock:
            self._refresh_loaded_models(force=False)
            return set(self._loaded_resource_ids)

    def refresh_loaded_models_now(self) -> Dict[str, Any]:
        """Force an immediate loaded-model refresh. For manual/doctor use —
        NOT called from the acquire() hot path, which only ever lazy-refreshes
        on TTL expiry.
        """
        with self._lock:
            self._refresh_loaded_models(force=True)
            return {
                "loaded_resource_ids": sorted(self._loaded_resource_ids),
                "checked_at": self._loaded_models_checked_at,
            }

    def _is_agentic_entry_stale(self, entry: Any) -> bool:
        from datetime import datetime as _dt, timedelta as _td

        if not isinstance(entry, dict):
            return False
        tested_at_str = entry.get("tested_at")
        if not tested_at_str:
            return False
        try:
            age = _dt.now() - _dt.fromisoformat(tested_at_str)
            return age > _td(days=self.AGENTIC_CAPABLE_TTL_DAYS)
        except Exception:
            return False

    def _append_smoke_log(self, payload: Dict[str, Any]) -> None:
        try:
            self.SMOKE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            with self.SMOKE_LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as e:
            self._log(f"Failed to append smoke log: {e}", "warning")

    def record_agentic_smoke_result(self, resource_id: str, result: Dict[str, Any]) -> None:
        """Persist the latest structured smoke result and append a compact history record."""
        from datetime import datetime as _dt

        checks = result.get("checks") or {}
        debug_bundle = result.get("debug_bundle") or {}
        latest = {
            "value": bool(result.get("agentic_capable", False)),
            "tested_at": _dt.now().isoformat(),
            "resource_id": resource_id,
            "model": result.get("model") or "",
            "smoke_profile": result.get("smoke_profile") or "fast_gate",
            "checks": checks,
            "iterations_used": result.get("iterations_used", 0),
            "duration_seconds": result.get("duration_seconds", 0.0),
            "error": result.get("error"),
            "integration_checks": list(debug_bundle.get("integration_checks") or []),
            "debug_artifact_path": debug_bundle.get("artifact_path"),
        }
        log_record = dict(latest)
        log_record["logged_at"] = latest["tested_at"]

        with self._lock:
            self._agentic_capable[resource_id] = latest
            self._save_meta()
            self._append_smoke_log(log_record)
            self._log(
                f"Resource '{resource_id}' smoke profile={latest['smoke_profile']} agentic_capable={latest['value']}"
            )

    def set_agentic_capable(self, resource_id: str, capable: bool) -> None:
        """Backward-compatible helper for simple smoke result recording."""
        self.record_agentic_smoke_result(
            resource_id,
            {
                "resource_id": resource_id,
                "agentic_capable": capable,
                "smoke_profile": "legacy",
                "checks": {},
                "iterations_used": 0,
                "duration_seconds": 0.0,
                "error": None,
            },
        )

    def get_agentic_capable(self, resource_id: str) -> Optional[bool]:
        """
        Return the smoke test result, or None if never tested or result expired.

        Results older than AGENTIC_CAPABLE_TTL_DAYS are treated as None so a
        model that previously failed is re-tested rather than blocked forever.
        """
        entry = self._agentic_capable.get(resource_id)
        if entry is None:
            return None
        # Guard against legacy scalar values surviving migration
        if isinstance(entry, bool):
            return entry
        if self._is_agentic_entry_stale(entry):
            self._log(
                f"Resource '{resource_id}' agentic_capable expired "
                f"(TTL={self.AGENTIC_CAPABLE_TTL_DAYS}d) — treating as untested",
                "debug",
            )
            return None
        return entry.get("value")


    def get_agentic_smoke_metadata(self, resource_id: str) -> Optional[Dict[str, Any]]:
        """Return the latest structured smoke metadata for a resource."""
        entry = self._agentic_capable.get(resource_id)
        if entry is None:
            return None
        if isinstance(entry, bool):
            return {"value": entry, "is_stale": False}
        meta = dict(entry)
        meta["is_stale"] = self._is_agentic_entry_stale(entry)
        return meta


    def get_agentic_smoke_history(
        self,
        resource_id: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Read recent smoke-history entries from the append-only JSONL log."""
        try:
            if limit <= 0:
                return []
            if not self.SMOKE_LOG_FILE.exists():
                return []
            lines = self.SMOKE_LOG_FILE.read_text(encoding="utf-8").splitlines()
            rows: List[Dict[str, Any]] = []
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if resource_id and row.get("resource_id") != resource_id:
                    continue
                rows.append(row)
                if len(rows) >= limit:
                    break
            return rows
        except Exception as e:
            self._log(f"Failed to read smoke history: {e}", "warning")
            return []

    def approve_paid_resource(self, resource_id: str):
        with self._lock:
            self._maybe_reload_runtime_state()
            self._approved_paid.add(resource_id)
            self._log(f"Approved paid resource: {resource_id}")

    def revoke_paid_resource(self, resource_id: str):
        with self._lock:
            self._maybe_reload_runtime_state()
            self._approved_paid.discard(resource_id)
            self._log(f"Revoked paid resource: {resource_id}")

    def reload_config(self):
        """Re-read config from disk."""
        self._log("Reloading resource pool config")
        self._load_sandbox_env()
        self._load_config()

    def _is_rate_limited(self, resource: LLMResource) -> bool:
        rl = resource.rate_limit
        if rl is None:
            return False

        usage = self._usage.get(resource.id)
        if usage is None:
            return False

        now = time.time()

        # Check min interval
        if rl.min_interval_seconds > 0 and usage.last_call_at:
            if now - usage.last_call_at < rl.min_interval_seconds:
                return True

        # Check calls per window
        if rl.max_calls_per_window > 0:
            window_start = now - rl.window_seconds
            calls_in_window = sum(1 for ts in usage.call_timestamps if ts >= window_start)
            if calls_in_window >= rl.max_calls_per_window:
                return True

        return False

    def _is_budget_available(self, resource: LLMResource) -> bool:
        """Usable only while the legacy single-window budget AND every renewing
        quota window still have room."""
        if not self._legacy_budget_available(resource):
            return False
        return not any(w.exhausted for w in self.quota_status(resource.id))

    def quota_status(self, resource_id: str) -> List["resource_quota.WindowStatus"]:
        """Per-window usage for a resource's renewing quotas (empty when none are configured)."""
        with self._lock:
            resource = self._resources.get(resource_id)
            if resource is None:
                return []
            usage = self._usage.get(resource_id)
            stamps = list(usage.quota_calls) if usage else []
            reported = self._provider_quota.get(resource_id)
            provider_windows = list(reported["windows"]) if reported and reported.get("windows") else []
        now = time.time()
        out = resource_quota.evaluate(resource.quotas, stamps, now) if resource.quotas else []
        if resource.quota_pool in self._quota_pools:
            with self._lock:
                pool_stamps = list(self._pool_calls.get(resource.quota_pool, ()))
            for w in resource_quota.evaluate(self._quota_pools[resource.quota_pool], pool_stamps, now):
                w.name = f"{resource.quota_pool}/{w.name}"
                out.append(w)
        for w in provider_windows:
            if w.resets_at is not None and now >= w.resets_at:
                # The reported window has ended; its percentage describes a
                # period that is over. Not exhausted until the next refresh says so.
                w = resource_quota.WindowStatus(**{**w.to_dict(), "used": 0, "exhausted": False})
            out.append(w)
        return out

    def harvest_candidates(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Resources whose renewing quota is about to expire largely unspent.

        A resource qualifies when it opts in (`harvest`), every quota window has
        room, and its soonest-renewing window still has at least min_headroom_pct
        of its usable allowance left with the renewal within horizon_seconds.
        The caller decides what deferred work to run with it.
        """
        now = time.time() if now is None else now
        with self._lock:
            opted = [r for r in self._resources.values() if r.enabled and r.harvest]
        out = []
        for r in opted:
            windows = self.quota_status(r.id)
            if not windows or any(w.exhausted for w in windows):
                continue
            soonest = min((w for w in windows if w.resets_at is not None), key=lambda w: w.resets_at, default=None)
            if soonest is None or soonest.agent_limit <= 0:
                continue
            headroom = (soonest.agent_limit - soonest.used) / soonest.agent_limit * 100
            resets_in = soonest.resets_at - now
            if headroom >= r.harvest.get("min_headroom_pct", 50) and 0 < resets_in <= r.harvest.get("horizon_seconds", 3600):
                out.append({"resource_id": r.id, "window": soonest.name,
                            "headroom_pct": round(headroom, 1), "resets_in_s": int(resets_in)})
        return out

    def refresh_provider_quota(self, resource_id: str) -> Optional[str]:
        """Re-read a resource's provider-reported quota. Returns an error string on failure.

        Failure is recorded and surfaced (get_status), and the previous reading is
        kept -- nothing is invented. Network I/O happens outside the lock.
        """
        with self._lock:
            resource = self._resources.get(resource_id)
            if resource is None or not resource.enabled or not resource.quota_source:
                self._provider_quota.pop(resource_id, None)
                return None
            conf, api_key = dict(resource.quota_source), resource.api_key or ""
        try:
            windows = resource_quota.fetch_provider_quota(conf, api_key)
            error = None
        except resource_quota.QuotaSourceError as e:
            windows, error = None, str(e)
        with self._lock:
            prev = self._provider_quota.get(resource_id) or {}
            self._provider_quota[resource_id] = {
                "windows": windows if windows is not None else prev.get("windows"),
                "fetched_at": time.time() if windows is not None else prev.get("fetched_at"),
                "error": error,
            }
        if error:
            self._log(f"Provider quota for '{resource_id}' unreadable: {error}", "warning")
        return error

    def _legacy_budget_available(self, resource: LLMResource) -> bool:
        budget = resource.budget
        if budget is None:
            return True  # No budget constraint

        usage = self._usage.get(resource.id)
        if usage is None:
            return True

        now = time.time()
        window_start = now - budget.window_seconds

        calls_in_window = sum(1 for ts in usage.call_timestamps if ts >= window_start)

        # Agent gets (100 - reserved_for_user_pct)% of the budget
        agent_limit = int(
            budget.max_calls_per_window * (100 - budget.reserved_for_user_pct) / 100
        )

        return calls_in_window < agent_limit

    # Auto-recovery: reset consecutive_errors after this many seconds
    _ERROR_RECOVERY_SECONDS = 300  # 5 minutes
    _ERROR_RECOVERY_MAX_SECONDS = 6 * 3600

    def _recovery_wait_s(self, usage: "UsageRecord") -> float:
        return min(self._ERROR_RECOVERY_SECONDS * (2 ** usage.failed_recoveries),
                   self._ERROR_RECOVERY_MAX_SECONDS)

    def _compute_status(self, resource: LLMResource) -> ResourceStatus:
        if not resource.enabled:
            return ResourceStatus.DISABLED

        # A failed liveness probe is a fact about the endpoint, not a guess from
        # recent call outcomes: it gates the resource until a later probe passes.
        health = self._health.get(resource.id)
        if health:
            if health.state == resource_health.UNREACHABLE:
                return ResourceStatus.UNREACHABLE
            if health.state == resource_health.AUTH_FAILED:
                return ResourceStatus.AUTH_FAILED
            if health.state == resource_health.MODEL_MISSING:
                return ResourceStatus.MODEL_MISSING

        usage = self._usage.get(resource.id)

        # A provider-stated reset time takes precedence over the blind
        # consecutive_errors/300s breaker below — trust "resets at 15:04:03"
        # over a flat 5-minute guess. Cleared automatically once elapsed.
        if usage and usage.rate_limited_until:
            if time.time() < usage.rate_limited_until:
                return ResourceStatus.RATE_LIMITED
            usage.rate_limited_until = None
            self._persist_usage()

        if usage and usage.consecutive_errors >= 5:
            # Auto-recovery: if last call was long ago, reset error counter
            if usage.last_call_at and (time.time() - usage.last_call_at) > self._recovery_wait_s(usage):
                # Half-open: one trial call. A single failure trips the breaker
                # again, for twice as long; a success clears both counters.
                usage.failed_recoveries += 1
                usage.consecutive_errors = 4
                self._persist_usage()
            else:
                return ResourceStatus.UNREACHABLE

        if self._is_rate_limited(resource):
            return ResourceStatus.RATE_LIMITED

        if not self._is_budget_available(resource):
            return ResourceStatus.BUDGET_EXHAUSTED

        return ResourceStatus.AVAILABLE


# ── One pool per process ─────────────────────────────────────────────────────────────────
# Request slots, queue waits and the loaded/busy cache live in the ResourceManager object, and the
# scheduler, the owner chats (Telegram, dashboard, Discord), dreaming and the MCP tools each built their
# own, so a task and a chat never saw each other's queue and a model one of them found broken stayed
# "available" to the others until the usage file was re-read. Everything that runs inside the service
# uses this one. Config changes are picked up by the manager itself (mtime check) or reload_config().
_shared_rm: Optional["ResourceManager"] = None
_shared_rm_lock = threading.Lock()


def get_shared_resource_manager(logger=None) -> "ResourceManager":
    """The process-wide ResourceManager, created on first use (the first caller's logger is kept)."""
    global _shared_rm
    with _shared_rm_lock:
        if _shared_rm is None:
            _shared_rm = ResourceManager(logger=logger)
        return _shared_rm


def reset_shared_resource_manager() -> None:
    """Forget the shared manager (tests; a restart does this anyway)."""
    global _shared_rm
    with _shared_rm_lock:
        _shared_rm = None
