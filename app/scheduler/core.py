"""
Scheduler Core - The "Game Loop"

Persistent ticker that continuously checks for work and executes tasks.
"""
# [mojo-integration]

import asyncio
import contextlib
import time
import json
import signal
import sys
import threading
import traceback
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List
from pathlib import Path

from app.scheduler.queue import TaskQueue
from app.scheduler.run_ledger import RunLedger, classify_error
from app.scheduler.models import (
    Task, TaskStatus, TaskType, Schedule, TaskPriority, TaskResources, clear_run_state,
    is_infra_failure_question,
)
from app.scheduler.executor import TaskExecutor


from . import __version__

class Scheduler:
    """
    Core scheduler with persistent ticker loop

    Features:
    - Continuous background processing
    - Graceful shutdown
    - Error recovery
    - Performance monitoring
    """

    def __init__(self, storage_path: str = None, tick_interval: int = 60,
                 max_concurrent: int = 3, logger=None, memory_service=None,
                 sse_notifier=None, mcp_client_manager=None, push_manager=None,
                 event_log=None, messenger_manager=None):
        """
        Initialize scheduler

        Args:
            storage_path: Path to task queue JSON file
            tick_interval: Seconds between each tick (default: 60)
            max_concurrent: Maximum number of tasks running concurrently (default: 3)
            logger: Optional logger instance
            memory_service: Optional memory service for agentic tool use
            sse_notifier: Optional SSENotifier for real-time task events
            mcp_client_manager: Shared MCPClientManager for tool dispatch + lifecycle mgmt
            push_manager: Optional PushAdapterManager for ntfy/push notifications
            event_log: Optional EventLog — written by _broadcast so push adapters receive events
        """
        self.queue = TaskQueue(storage_path)
        self.memory_service = memory_service
        self.executor = TaskExecutor(logger=logger, memory_service=memory_service,
                                     mcp_client_manager=mcp_client_manager, scheduler=self)
        self.tick_interval = tick_interval
        self.max_concurrent = max_concurrent
        self.logger = logger
        self._sse_notifier = sse_notifier
        self._push_manager = push_manager
        self._event_log = event_log
        self._messenger_manager = messenger_manager
        self._event_listeners: List[Any] = []  # async callables(event) added with add_event_listener

        # State
        self.running = False
        self.current_task: Optional[Task] = None
        self._state_lock: Optional[asyncio.Lock] = None  # Created in start() — must be loop-bound
        self.tick_count = 0

        # Concurrent execution
        self._semaphore: Optional[asyncio.Semaphore] = None  # Created in start()
        self._running_tasks: set = set()

        # Wake signal — set by wake() to interrupt the inter-tick sleep early
        self._wake_event: Optional[asyncio.Event] = None  # Created in start()
        self._scheduler_loop: Optional[asyncio.AbstractEventLoop] = None  # loop wake() uses

        # Statistics
        self.stats = {
            "started_at": None,
            "tasks_executed": 0,
            "tasks_succeeded": 0,
            "tasks_failed": 0,
            "last_tick": None,
        }

        # Benchmark store — passive metrics recorder + idle rerun trigger
        from app.scheduler.benchmark_store import BenchmarkStore
        self._benchmark_store = BenchmarkStore()
        self._idle_since: Optional[datetime] = None
        self._probing_resources = False
        self._run_ledger = RunLedger()
        self._run_notes: Dict[str, Dict[str, Any]] = {}
        self._harvested_task_ids: set = set()
        # How long the queue must be empty before triggering a benchmark rerun (seconds)
        self._benchmark_idle_threshold: int = 600  # 10 minutes

        self._log("Scheduler initialized")

    def reseed_default_tasks(self) -> None:
        """Re-read scheduler_config.json and seed any new/enabled default tasks."""
        self._seed_tasks_from_config()

    def resume_task_with_reply(self, task_id: str, reply: str) -> Dict[str, Any]:
        """
        Resume a task that is in WAITING_FOR_INPUT state by injecting the user's reply.

        The executor will pick up reply_to_question from task.config on the next run,
        inject it into the message history, and continue the agentic loop.
        """
        task = self.queue.get(task_id)
        if task is None:
            return {"success": False, "error": f"Task '{task_id}' not found"}
        if task.status != TaskStatus.WAITING_FOR_INPUT:
            return {
                "success": False,
                "error": f"Task '{task_id}' is not waiting for input (status: {task.status.value})",
            }

        # External agent HITL stubs must NOT re-enter the scheduler execution loop.
        # Route their reply via ext_agent_reply so check_reply() can consume it,
        # and keep the task in RUNNING state (never PENDING).
        if task.config.get("ext_agent_hitl"):
            task.config["ext_agent_reply"] = reply
            task.pending_question = None
            task.status = TaskStatus.RUNNING
            self.queue.update(task)
            self._log(f"Task {task_id} (ext-agent HITL) received reply")
            return {"success": True, "task_id": task_id, "status": "running"}

        task.config["reply_to_question"] = reply
        task.pending_question = None
        task.status = TaskStatus.PENDING
        self.queue.update(task)
        self._log(f"Task {task_id} resumed with user reply")
        self.wake()  # Don't wait for the next tick — run now
        return {"success": True, "task_id": task_id, "status": "pending"}

    def wake(self) -> None:
        """
        Wake the scheduler immediately to process pending work.

        Safe to call from any context — sync or async, same thread or different.
        Uses call_soon_threadsafe when called from outside the scheduler's loop
        so the asyncio.Event.set() is dispatched on the correct loop.
        No-op if the scheduler has not started yet.
        """
        if self._wake_event is None or self._scheduler_loop is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self._scheduler_loop:
            # Already on the scheduler's loop — set directly
            self._wake_event.set()
        else:
            # Called from a different thread/loop — must use threadsafe dispatch
            self._scheduler_loop.call_soon_threadsafe(self._wake_event.set)

    def _log(self, message: str, level: str = "info"):
        """Log message if logger available"""
        if self.logger:
            getattr(self.logger, level)(f"[Scheduler] {message}")
        else:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{timestamp}] [Scheduler] {message}")

    async def start(self):
        """
        Start the scheduler ticker loop

        Runs continuously until stopped via stop() or signal
        """
        if self.running:
            self._log("Scheduler already running", "warning")
            return

        self.running = True
        self._state_lock = asyncio.Lock()  # Recreate in this loop — survives daemon_restart
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._wake_event = asyncio.Event()
        self._scheduler_loop = asyncio.get_event_loop()
        self.stats["started_at"] = datetime.now()
        self._log(f"Scheduler started (max_concurrent={self.max_concurrent})")
        self._recover_stuck_running_tasks()
        self._sanitize_recurring_run_state()
        self._seed_tasks_from_config()

        # Eagerly connect external MCP servers so agent(action="list/status")
        # shows live state immediately and tool discovery is ready for first task.
        asyncio.create_task(self._connect_mcp_servers())

        await self._broadcast({
            "event_type": "system_notification",
            "severity": "info",
            "title": "Scheduler started",
            "data": {"max_concurrent": self.max_concurrent, "version": f"v{__version__}"},
        })

        # Set up signal handlers for graceful shutdown (only in main thread)
        try:
            import threading

            if threading.current_thread() is threading.main_thread():
                signal.signal(signal.SIGINT, self._signal_handler)
                signal.signal(signal.SIGTERM, self._signal_handler)
                self._log("Signal handlers registered (main thread)")
            else:
                self._log(
                    "Running in background thread, signal handlers skipped", "debug"
                )
        except ValueError:
            # Signal registration failed, continue without it
            self._log("Signal handlers not available in this context", "debug")

        try:
            await self._ticker_loop()
        except Exception as e:
            self._log(f"Fatal error in scheduler: {e}", "error")
            raise
        finally:
            await self._drain_running_tasks()
            self._log("Scheduler stopped")

    def _signal_handler(self, signum, frame):
        """Handle shutdown signals"""
        self._log(f"Received signal {signum}, shutting down gracefully...")
        self.running = False

    async def _ticker_loop(self):
        """
        Main ticker loop - "game loop" for scheduler

        Each tick:
        1. Check for ready tasks (up to concurrency limit)
        2. Launch each as a concurrent asyncio.Task
        3. Update statistics
        4. Sleep until next tick
        """
        lag_monitor = asyncio.create_task(self._loop_lag_monitor(), name="loop-lag-monitor")
        try:
            await self._ticker_loop_body()
        finally:
            lag_monitor.cancel()

    async def _loop_lag_monitor(self, interval: float = 1.0, warn_after: float = 5.0) -> None:
        """Name any stall of the scheduler's event loop and what was running during it.

        A blocking call on this loop silently freezes ticks, wall-clock timeouts,
        probes and notifications (bash_exec did, 2026-10-08; a dreaming run did for
        2m38s). The loop cannot report a stall while it is stalled, so this reports
        it the moment it recovers.
        """
        last = time.monotonic()
        beat = {"at": last, "stack": None}
        stop = threading.Event()
        loop_thread = threading.get_ident()

        def watch() -> None:
            # Runs off the loop: samples where the loop thread is stuck while it is stuck.
            while not stop.wait(min(1.0, warn_after / 3)):
                if time.monotonic() - beat["at"] > warn_after and beat["stack"] is None:
                    frame = sys._current_frames().get(loop_thread)
                    if frame is not None:
                        beat["stack"] = traceback.format_stack(frame)[-12:]

        watcher = threading.Thread(target=watch, name="loop-stall-watcher", daemon=True)
        watcher.start()
        try:
            while True:
                await asyncio.sleep(interval)
                now = time.monotonic()
                lag = now - last - interval
                last = now
                stack, beat["at"], beat["stack"] = beat["stack"], now, None
                if lag > warn_after:
                    running = sorted(t.get_name() for t in self._running_tasks)
                    self._log(
                        f"Event loop stalled for {lag:.1f}s while running {running or 'nothing'} -- "
                        "a blocking call on the scheduler loop; details in state/loop_stalls.jsonl",
                        "warning",
                    )
                    self._record_stall(lag, running, stack)
        finally:
            stop.set()

    def _record_stall(self, lag: float, running: list, stack: Optional[list]) -> None:
        """Keep each stall (duration, running tasks, where the loop thread was stuck) for later study."""
        from app.config.paths import get_memory_subpath
        entry = {"at": datetime.now().isoformat(timespec="seconds"), "lag_s": round(lag, 1),
                 "running": running, "stack": [ln.rstrip() for ln in (stack or [])]}
        path = Path(get_memory_subpath("state", "loop_stalls.jsonl"))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as e:
            self._log(f"Could not record the loop stall in {path}: {e}", "error")

    async def _ticker_loop_body(self):
        while self.running:
            try:
                self.tick_count += 1
                self.stats["last_tick"] = datetime.now()

                self._log(f"Tick #{self.tick_count} (running: {len(self._running_tasks)})", "debug")

                # Dispatch as many ready tasks as concurrency allows
                dispatched = 0
                while len(self._running_tasks) < self.max_concurrent:
                    task = self.queue.get_next()
                    if task is None:
                        break
                    # Mark as running immediately to prevent re-dispatch
                    task.mark_started()
                    self.queue.update(task)
                    self._log(f"Dispatching task: {task.id} ({task.type.value})")
                    t = asyncio.create_task(
                        self._execute_task_concurrent(task),
                        name=f"task-{task.id}",
                    )
                    self._running_tasks.add(t)
                    t.add_done_callback(self._running_tasks.discard)
                    dispatched += 1

                if dispatched == 0 and not self._running_tasks:
                    self._log("No tasks ready", "debug")
                    # Track idle time — trigger benchmark reruns when system is quiet
                    if self._idle_since is None:
                        self._idle_since = datetime.now()
                    elif (datetime.now() - self._idle_since).total_seconds() >= self._benchmark_idle_threshold:
                        await self._maybe_run_benchmark_rerun()
                        self._idle_since = datetime.now()  # reset after each trigger
                else:
                    self._idle_since = None  # work is running — not idle

                # Deterministic watchdogs (no LLM): every 30 ticks, offset so it doesn't coincide with probes
                if self.tick_count % 30 == 7:
                    asyncio.create_task(self._run_watchdogs(), name="watchdogs")

                # Quota harvesting: spend renewing quota that is about to expire unspent
                if dispatched == 0 and not self._running_tasks:
                    await self._maybe_harvest_quota()

                # Resource liveness: probe every 5th tick (and the first), off the event loop
                if (self.tick_count == 1 or self.tick_count % 5 == 0) and not self._probing_resources:
                    asyncio.create_task(self._probe_resources_and_notify(), name="resource-probe")

                # Daily: refresh public model metadata and re-apply real context/output limits
                if self.tick_count == 2 or (self.tick_count % 1440 == 0 and self.tick_count > 0):
                    asyncio.create_task(asyncio.to_thread(self._refresh_model_limits), name="model-limits")

                # Daily AutoTuner: analyze benchmark log and update resource priorities
                # 1440 ticks × 60s = 24 hours. Only runs when enough data has accumulated.
                if self.tick_count % 1440 == 0 and self.tick_count > 0:
                    try:
                        suggestions = self._benchmark_store.suggest_priority_updates()
                        if suggestions:
                            self._benchmark_store.apply_priority_updates(suggestions)
                            self._log(f"AutoTuner applied {len(suggestions)} priority update(s): {suggestions}")
                        self._benchmark_store.save_tuning_report()
                    except Exception as _ate:
                        self._log(f"AutoTuner failed (non-fatal): {_ate}", "warning")

                # Periodic cleanup: remove completed tasks older than 7 days
                if self.tick_count % 100 == 0:
                    removed = self.queue.clear_completed(older_than_days=7)
                    if removed:
                        self._log(f"Cleaned up {removed} completed task(s) older than 7 days")

                # Fast cleanup: agentic-dreaming tasks are transient — remove after 1 day
                if self.tick_count % 10 == 0:
                    removed = self.queue.clear_completed(
                        older_than_days=1, task_types=[TaskType.DREAMING]
                    )
                    if removed:
                        self._log(f"Cleaned up {removed} completed dreaming task(s)")

                # Quality Monitor: deterministic task-health watchdog (see
                # docs/specs/quality_monitor_spec.md). Every 5 ticks — with
                # the default 60s tick_interval that's ~5 minutes, matching
                # the confirmed cadence. Deliberately not its own scheduled
                # task: a watchdog run through the same agentic loop it
                # watches could get stuck the same way its subjects do.
                if self.tick_count % 5 == 0:
                    try:
                        from app.scheduler.quality_monitor import run_quality_check
                        findings = run_quality_check(self.queue, event_sink=self._broadcast)
                        if findings:
                            self._log(
                                f"Quality Monitor: {len(findings)} finding(s) — "
                                + "; ".join(f"{f.task_id}={f.classification}->{f.action}" for f in findings)
                            )
                        else:
                            self._log("Quality Monitor: all tasks healthy", "debug")
                    except Exception as _qme:
                        self._log(f"Quality Monitor check failed (non-fatal): {_qme}", "warning")

                # Heartbeat every 10th tick
                if self.tick_count % 10 == 0:
                    from app.scheduler.models import TaskStatus as _TS
                    pending_count = sum(
                        1 for t in self.queue.list_tasks()
                        if t.status == _TS.PENDING
                    )
                    await self._broadcast({
                        "event_type": "scheduler_tick",
                        "tick": self.tick_count,
                        "running_count": len(self._running_tasks),
                        "pending_count": pending_count,
                        "severity": "info",
                        "title": f"Scheduler heartbeat (tick #{self.tick_count})",
                    })

                # Sleep until next tick — or wake early if new work arrives.
                # asyncio.wait_for returns immediately when _wake_event is set;
                # TimeoutError means the full tick_interval passed normally.
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(), timeout=self.tick_interval
                    )
                    self._wake_event.clear()
                    self._log("Woken early — processing pending work", "debug")
                except asyncio.TimeoutError:
                    pass  # Normal tick interval elapsed

            except Exception as e:
                self._log(f"Error in ticker loop: {e}", "error")
                # Continue running despite errors
                await asyncio.sleep(self.tick_interval)

    async def _execute_task_concurrent(self, task: Task):
        """Wrapper that acquires the semaphore before executing a task."""
        try:
            async with self._semaphore:
                await self._execute_task(task)
        except BaseException as e:
            # CancelledError inherits from BaseException (not Exception) in Python 3.8+.
            # If it escapes _execute_task's own try/except, the task is left in RUNNING
            # forever (zombie). Catch here and force it to FAILED so the queue is clean.
            if task.status.value == "running":
                self._log(
                    f"Task {task.id} died unexpectedly ({type(e).__name__}): {e}", "error"
                )
                task.mark_failed(f"{type(e).__name__}: {e}")
                self.stats["tasks_failed"] += 1
                self.queue.update(task)
                try:
                    await self._broadcast({
                        "event_type": "task_failed",
                        "task_id": task.id,
                        "task_type": task.type.value,
                        "error": f"{type(e).__name__}: {e}",
                        "severity": "error",
                        "title": f"Task {task.id} died unexpectedly",
                        "notify_user": True,
                    })
                except Exception:
                    pass
            raise  # re-raise so asyncio marks the Task as cancelled/failed

    def _task_routing_fields(self, task: "Task") -> Dict[str, int]:
        """Return urgency/importance fields for broadcast events (omit when None)."""
        out = {}
        if task.urgency is not None:
            out["urgency"] = task.urgency
        if task.importance is not None:
            out["importance"] = task.importance
        return out

    def add_event_listener(self, listener) -> None:
        """Register an async callable that receives every broadcast event (e.g. the Telegram hub)."""
        self._event_listeners.append(listener)

    async def _broadcast(self, event: dict):
        """Broadcast an event to SSE clients, the persistent event log, and messenger adapters.

        SSENotifier.broadcast() already writes to the EventLog when one is wired.
        The fallback path (no SSE notifier) writes directly so events are never lost.
        MessengerManager delivers user-facing events (notify_user=True) to all
        configured adapters (Discord, Telegram, etc.) without polling delay.
        """
        if self._sse_notifier:
            try:
                await self._sse_notifier.broadcast(event)
            except Exception:
                pass  # non-critical
        elif self._event_log:
            # No SSE notifier — write directly so push adapters still receive the event
            try:
                await self._event_log.append(event)
            except Exception:
                pass  # non-critical

        # Messenger adapters (Discord, Telegram, …) — direct delivery, no polling lag
        if self._messenger_manager:
            try:
                await self._messenger_manager.dispatch(event)
            except Exception:
                pass  # non-critical

        for listener in list(self._event_listeners):
            try:
                await listener(event)
            except Exception as exc:  # a listener must not break the scheduler, but its failure is logged
                self._log(f"event listener {getattr(listener, '__qualname__', listener)} failed: {exc}", "warning")

    def _note_outcome(self, task: Task, outcome: str, error: Optional[str] = None, result: Optional[Any] = None) -> None:
        """Declare how this run ended; _execute_task turns it into a ledger record."""
        self._run_notes[task.id] = {"outcome": outcome, "error": error, "result": result}

    def _finish_run(self, task: Task, started: datetime, attempt: int) -> None:
        """Write the run ledger entry and close any session still marked running."""
        note = self._run_notes.pop(task.id, None)
        if note is None:
            note = {"outcome": "error", "error": "run exited without declaring an outcome", "result": None}
        ended = datetime.now()
        result = note.get("result")
        metrics = (getattr(result, "metrics", None) or {}) if result is not None else {}
        resources = list(dict.fromkeys(
            it.get("resource") for it in (metrics.get("iteration_log") or []) if it.get("resource")
        ))
        if task.id in self._harvested_task_ids:
            self._harvested_task_ids.discard(task.id)
            trigger = "harvest"
        elif task.cron_expression:
            trigger = "cron"
        else:
            trigger = "retry" if attempt > 1 else "one_shot"
        error = note.get("error")
        entry = {
            "run_id": f"{task.id}@{started.isoformat(timespec='seconds')}",
            "task_id": task.id,
            "task_type": task.type.value,
            "role_id": (task.config or {}).get("role_id"),
            "trigger": trigger,
            "attempt": attempt,
            "started_at": started.isoformat(timespec="seconds"),
            "ended_at": ended.isoformat(timespec="seconds"),
            "duration_s": round((ended - started).total_seconds(), 1),
            "outcome": note["outcome"],
            "error": (str(error)[:500] if error else None),
            "error_class": classify_error(error),
            "resources": resources,
            "iterations": metrics.get("iterations"),
            "session_file": metrics.get("session_file"),
            "final_answer_chars": len(str(metrics.get("final_answer") or "")),
            "skipped_reason": metrics.get("reason") if metrics.get("skipped") else None,
        }
        try:
            self._run_ledger.append(entry)
        except Exception as e:
            self._log(f"Run ledger write failed for {task.id}: {type(e).__name__}: {e}", "error")

        # A run that ended badly must not leave its session reading "running".
        if note["outcome"] in ("failed", "timed_out", "failed_infra", "error"):
            try:
                from app.scheduler.session_storage import SessionStorage
                storage = SessionStorage()
                session = storage.load_session(task.id)
                if session is not None and session.status == "running":
                    storage.update_status(
                        task.id, "timed_out" if note["outcome"] == "timed_out" else "failed",
                        error_message=str(error)[:500] if error else None,
                    )
            except Exception as e:
                self._log(f"Could not finalize session for {task.id}: {type(e).__name__}: {e}", "error")

    async def _execute_task(self, task: Task):
        """Run one task, then record how it ended in the run ledger (any task type, any outcome)."""
        started = datetime.now()
        attempt = (task.retry_count or 0) + 1
        self._run_notes.pop(task.id, None)
        try:
            await self._execute_task_body(task)
        except asyncio.CancelledError:
            self._note_outcome(task, "error", "cancelled")
            raise
        finally:
            self._finish_run(task, started, attempt)

    async def _execute_within(self, task: Task, max_duration: float):
        """Run the task with a wall-clock limit, like asyncio.wait_for -- except that time the task spent
        in line for its model's request slot is not counted: a task must not time out because another
        task was using the model (that wait is capped separately and fails explicitly)."""
        agentic = getattr(self.executor, "_agentic_executor", None)
        rm = getattr(agentic, "_rm", None)
        run = asyncio.ensure_future(self.executor.execute(task))
        started = time.monotonic()
        try:
            while True:
                waited = rm.queue_wait_s(task.id) if rm is not None else 0.0
                remaining = max_duration + waited - (time.monotonic() - started)
                if remaining <= 0:
                    raise asyncio.TimeoutError
                done, _ = await asyncio.wait({run}, timeout=min(remaining, 5.0))
                if done:
                    return run.result()
        except BaseException:
            if not run.done():
                run.cancel()
                with contextlib.suppress(BaseException):
                    await run
            raise
        finally:
            if rm is not None:
                rm.clear_queue_wait(task.id)

    async def _execute_task_body(self, task: Task):
        """
        Execute a single task

        Args:
            task: Task to execute
        """
        # current_task tracks the most recently started task (informational only)
        self.current_task = task
        self.stats["tasks_executed"] += 1

        try:
            # Task is already marked as RUNNING by the ticker loop
            self._log(f"Task {task.id} started")
            await self._broadcast({
                "event_type": "task_started",
                "task_id": task.id,
                "task_type": task.type.value,
                "severity": "info",
                "title": f"Task {task.id} started",
                **self._task_routing_fields(task),
            })

            # Execute via executor — enforce wall-clock timeout so a hung LLM
            # call can't leave the task stuck in RUNNING forever.
            # Default cap: 30 minutes for tasks with no max_duration_seconds set.
            # Dreaming makes several long LLM calls (a thinking model needs ~5-10 min per call on a real
            # chunking prompt), so it gets a longer default than an ordinary assistant task.
            from app.scheduler.deadline_review import DEFAULT_TASK_TIMEOUT_S
            _DEFAULT_TASK_TIMEOUT = 3600 if task.type == TaskType.DREAMING else DEFAULT_TASK_TIMEOUT_S
            max_duration = (
                task.resources.max_duration_seconds
                if task.resources and task.resources.max_duration_seconds
                else _DEFAULT_TASK_TIMEOUT
            )
            try:
                result = await self._execute_within(task, max_duration)
            except asyncio.TimeoutError:
                self._log(
                    f"Task {task.id} exceeded max duration ({max_duration}s) — marking failed",
                    "error",
                )
                task.mark_failed(f"Task timed out after {max_duration}s")
                self._note_outcome(task, "timed_out", task.last_error)
                self.stats["tasks_failed"] += 1
                self._reschedule_recurring_after_failure(task, task.last_error)
                self.queue.update(task)
                await self._broadcast({
                    "event_type": "task_failed",
                    "task_id": task.id,
                    "task_type": task.type.value,
                    "error": f"Task timed out after {max_duration}s",
                    "severity": "error",
                    "title": f"Task {task.id} timed out",
                    "notify_user": True,
                    **self._task_routing_fields(task),
                })
                return

            # Infrastructure failures (coding-agent backend unreachable) are
            # reported via waiting_for_input but nobody "replies" to fix a
            # dead backend — fail outright instead of leaving a permanent
            # orphan that also spams Discord as if it were a real question.
            # dispatch_subtask's own poll loop already special-cases this
            # signature for sub-tasks it's actively watching (see
            # capability_registry.py), but that cleanup never runs once the
            # polling parent itself has died or timed out — exactly what
            # produced 7 stuck orphan tasks live 2026-09-23. Catching it here,
            # at the source, covers every task regardless of whether anything
            # is still polling it.
            if result.waiting_for_input and is_infra_failure_question(result.waiting_for_input):
                task.mark_failed(result.waiting_for_input)
                self._note_outcome(task, "failed_infra", task.last_error, result)
                self.stats["tasks_failed"] += 1
                self._reschedule_recurring_after_failure(task, task.last_error)
                self.queue.update(task)
                await self._broadcast({
                    "event_type": "task_failed",
                    "task_id": task.id,
                    "task_type": task.type.value,
                    "error": result.waiting_for_input,
                    "severity": "error",
                    "title": f"Task {task.id} failed (infrastructure unreachable)",
                    "notify_user": True,
                    **self._task_routing_fields(task),
                })
                self._log(f"Task {task.id} failed: infra unreachable — {result.waiting_for_input}", "warning")
                return

            # Agent paused — waiting for user input
            if result.waiting_for_input:
                task.status = TaskStatus.WAITING_FOR_INPUT
                task.pending_question = result.waiting_for_input
                self._note_outcome(task, "waiting_for_input", str(result.waiting_for_input)[:300], result)
                task.config["resume_from_task_id"] = task.id
                if result.waiting_for_input_choices:
                    task.config["pending_options"] = result.waiting_for_input_choices
                self.queue.update(task)
                # Always notify for waiting_for_input — a stuck task needs human
                # attention regardless of who created it (user, agent, or cron).
                # _should_notify_completion() returns False for agent-spawned sub-tasks,
                # which would silently drop the Discord/Telegram message.
                cfg = task.config or {}
                role_id = cfg.get("role_id", "")
                goal_preview = str(cfg.get("goal", task.description or ""))[:300]
                base_url = __import__("os").getenv("MOJO_BASE_URL", "").rstrip("/")
                dashboard_url = f"{base_url}/dashboard/tasks/{task.id}" if base_url else ""
                await self._broadcast({
                    "event_type": "task_waiting_for_input",
                    "task_id": task.id,
                    "task_type": task.type.value,
                    "question": result.waiting_for_input,
                    "choices": result.waiting_for_input_choices,
                    "severity": "warning",
                    "title": f"Agent is waiting for your input on task {task.id}",
                    "notify_user": True,
                    "context": {
                        "role_id": role_id,
                        "goal_preview": goal_preview,
                        "dashboard_url": dashboard_url,
                        "description": task.description or "",
                    },
                    "data": {
                        "task_id": task.id,
                        "question": result.waiting_for_input,
                        "choices": result.waiting_for_input_choices,
                        "description": task.description,
                    },
                    **self._task_routing_fields(task),
                })
                self._log(f"Task {task.id} is waiting for user input")
                return

            if result.success:
                task.mark_completed(result)
                self._note_outcome(task, "completed", None, result)
                self.stats["tasks_succeeded"] += 1
                self._log(f"Task {task.id} completed successfully")
                # Record execution metrics (non-blocking, errors are swallowed)
                try:
                    self._benchmark_store.record_execution(task, result)
                    # If this is a benchmark rerun, trigger async LLM-as-judge comparison
                    if task.config.get("is_benchmark_rerun") and result.metrics.get("final_answer"):
                        asyncio.create_task(
                            self._run_benchmark_judge(task, result),
                            name=f"bench-judge-{task.id}",
                        )
                except Exception as _be:
                    self._log(f"Benchmark record failed (non-fatal): {_be}", "debug")
                final_answer = (result.metrics or {}).get("final_answer")
                is_assistant = task.type == TaskType.INTERNAL_ASSIGNMENT
                notify = self._should_notify_completion(task)
                title = (
                    f"{task.description or task.id} completed"
                    if is_assistant
                    else f"Task {task.id} completed"
                )
                await self._broadcast({
                    "event_type": "task_completed",
                    "task_id": task.id,
                    "task_type": task.type.value,
                    "status": "completed",
                    "final_answer": final_answer,
                    "session_file": (result.metrics or {}).get("session_file"),
                    "severity": "info",
                    "title": title,
                    "notify_user": notify,
                    **self._task_routing_fields(task),
                })

                # Auto-schedule dreaming for completed assistant tasks
                if task.type == TaskType.INTERNAL_ASSIGNMENT:
                    self._schedule_dreaming_for_agentic_task(task)
                    # add_assistant_message rewrites the whole conversations JSON
                    # (seconds, measured 6-23 s) — keep it off the event loop.
                    await asyncio.to_thread(self._store_agentic_result_to_memory, task, result)

                # Check if recurring task needs rescheduling
                if task.cron_expression:
                    from app.scheduler.triggers import CronTrigger
                    trigger = CronTrigger(task.cron_expression)
                    next_run = trigger.get_next_run_time(after=datetime.now())
                    task.last_completed_at = task.completed_at
                    task.last_started_at = task.started_at
                    task.status = TaskStatus.PENDING
                    task.schedule = next_run
                    task.started_at = None
                    task.completed_at = None
                    task.last_error = None  # clear stale error from a previous failed run
                    task.pending_question = None  # clear stale HITL state between cron cycles
                    self._clear_run_state_logged(task, "rescheduled after completion")
                    self._log(f"Task {task.id} rescheduled for {next_run.isoformat()}")
                else:
                    self._log(f"Task {task.id} completed (non-recurring)")
            else:
                # A failed dreaming run is not retried at once: it holds the local model for minutes, and
                # the same input fails the same way. It stays FAILED, with its error in the ledger and the
                # notification, for the owner to look at.
                if task.type != TaskType.DREAMING and task.can_retry():
                    self._note_outcome(task, "failed_will_retry", result.error_message, result)
                    task.retry_count += 1
                    task.status = TaskStatus.PENDING  # Re-queue for retry
                    self._log(
                        f"Task {task.id} failed, will retry ({task.retry_count}/{task.max_retries})"
                    )
                else:
                    self._note_outcome(task, "failed", result.error_message, result)
                    task.status = TaskStatus.FAILED
                    task.completed_at = datetime.now()
                    task.result = result
                    self.stats["tasks_failed"] += 1
                    self._log(f"Task {task.id} failed permanently", "error")
                    await self._broadcast({
                        "event_type": "task_failed",
                        "task_id": task.id,
                        "task_type": task.type.value,
                        "error": result.error_message or "Unknown error",
                        "severity": "error",
                        "title": f"Task {task.id} failed",
                        "notify_user": True,
                        **self._task_routing_fields(task),
                    })

                    # Dream partial output from failed assistant tasks so the role
                    # remembers what was attempted (skip if no final answer at all)
                    if task.type == TaskType.INTERNAL_ASSIGNMENT:
                        final_ans = (result.metrics or {}).get("final_answer")
                        if final_ans:
                            self._schedule_dreaming_for_agentic_task(task)

                    # Cron tasks reschedule even after permanent failure
                    self._reschedule_recurring_after_failure(task, result.error_message)

            # Save updated task
            self.queue.update(task)

        except Exception as e:
            self._log(f"Error executing task {task.id}: {e}", "error")
            task.mark_failed(str(e))
            self._note_outcome(task, "error", task.last_error)
            self.stats["tasks_failed"] += 1
            self._reschedule_recurring_after_failure(task, task.last_error)
            self.queue.update(task)
            await self._broadcast({
                "event_type": "task_failed",
                "task_id": task.id,
                "task_type": task.type.value,
                "error": str(e),
                "severity": "error",
                "title": f"Task {task.id} failed",
                "notify_user": True,
                **self._task_routing_fields(task),
            })

        finally:
            self.current_task = None

    def _reschedule_recurring_after_failure(self, task: Task, error: Optional[str]) -> bool:
        """Put a failed recurring task back on its cron schedule.

        Every failure exit must go through this: timeout, infrastructure
        failure and unexpected exceptions used to mark the task FAILED and
        return, so a recurring job that hit any of them never ran again
        (scott_daily_news_0600 sat in FAILED from 2026-09-06 to 2026-10-08).
        Returns True when the task was rescheduled.
        """
        if not task.cron_expression:
            return False
        from app.scheduler.triggers import CronTrigger
        next_run = CronTrigger(task.cron_expression).get_next_run_time(after=datetime.now())
        task.last_error = error
        task.last_failed_at = datetime.now()
        task.status = TaskStatus.PENDING
        task.schedule = next_run
        task.retry_count = 0
        task.started_at = None
        task.completed_at = None
        task.result = None
        task.pending_question = None  # clear stale HITL state between cron cycles
        self._clear_run_state_logged(task, "rescheduled after failure")
        self._log(f"Task {task.id} failed but rescheduled (cron) for {next_run.isoformat()}")
        return True

    def _should_notify_completion(self, task: Task) -> bool:
        """
        Decide whether a task completion should push a notification to the user.

        Priority order:
        1. Explicit per-task override: task.config["notify_on_completion"] (True/False)
        2. Role default: role["notify_on_completion"] (True/False)
        3. Fallback: notify if the task was created by a human user (not system/cron)
        """
        # 1. Explicit task-level override
        cfg = task.config or {}
        if "notify_on_completion" in cfg:
            return bool(cfg["notify_on_completion"])

        # 2. Role default (for assistant tasks with a role_id)
        role_id = cfg.get("role_id")
        if role_id and task.type == TaskType.INTERNAL_ASSIGNMENT:
            try:
                from app.roles.role_manager import RoleManager
                role = RoleManager().get(role_id)
                if role and "notify_on_completion" in role:
                    return bool(role["notify_on_completion"])
            except Exception:
                pass

        # 3. Fallback: user-initiated tasks get a notification; system/cron do not
        return task.created_by == "user"

    async def _maybe_harvest_quota(self) -> None:
        """When a quota-bearing resource would let allowance expire unspent, pull
        forward a task that is about to be due anyway so the quota does the work.

        Config (scheduler_config.json "harvest"): {"enabled", "task_ids",
        "pull_forward_seconds" (only tasks due within this long are eligible, so
        a task that already ran this cycle is never repeated), "cooldown_seconds"}.
        One task per cooldown, and only while the scheduler is otherwise idle.
        """
        try:
            from app.config.config_loader import load_layered_json_config
            cfg = (load_layered_json_config("config/scheduler_config.json") or {}).get("harvest") or {}
            if not cfg.get("enabled"):
                return
            now = datetime.now()
            last = getattr(self, "_last_harvest_at", None)
            if last and (now - last).total_seconds() < cfg.get("cooldown_seconds", 600):
                return
            rm = self.executor._get_agentic_executor()._rm
            candidates = await asyncio.to_thread(rm.harvest_candidates)
            if not candidates:
                return
            horizon = cfg.get("pull_forward_seconds", 21600)
            allowed = set(cfg.get("task_ids", []))
            eligible = [
                t for t in self.queue.list_tasks()
                if t.id in allowed and t.status == TaskStatus.PENDING and t.schedule
                and 0 < (t.schedule - now).total_seconds() <= horizon
            ]
            if not eligible:
                return
            task = min(eligible, key=lambda t: t.schedule)
            c = candidates[0]
            original = task.schedule
            task.schedule = now
            self.queue.update(task)
            self._harvested_task_ids.add(task.id)
            self._last_harvest_at = now
            self._log(
                f"Quota harvest: '{c['resource_id']}' {c['window']} window renews in {c['resets_in_s']}s with "
                f"{c['headroom_pct']}% headroom -> running '{task.id}' now (was due {original.isoformat()})"
            )
            await self._broadcast({
                "event_type": "quota_harvest",
                "severity": "info",
                "title": f"Quota harvest: running {task.id} early",
                "data": {**c, "task_id": task.id, "was_due": original.isoformat()},
            })
        except Exception as e:
            self._log(f"Quota harvest check failed: {type(e).__name__}: {e}", "error")

    WATCHDOG_DEFAULTS = {
        "enabled": True, "stale_factor": 2.0, "grace_seconds": 3600, "in_progress_days": 7,
        "blocked_days": 14, "dreams_max_age_days": 3.0, "realert_hours": 24,
        "hitl_remind_hours": 24, "hitl_escalate_hours": 72,
    }

    def _watchdog_state_path(self):
        from pathlib import Path
        from app.config.paths import get_memory_subpath
        return Path(get_memory_subpath("state", "watchdog_alerts.json"))

    async def _run_watchdogs(self) -> None:
        """Deterministic checks that the automation itself is still running (no LLM involved).

        Findings are de-duplicated per key and re-alerted every realert_hours while they persist;
        a key that stops being a finding is forgotten, so a later relapse alerts again. Delivery goes
        through the ordinary event path (ntfy / slack / discord), which does not depend on any model.
        """
        try:
            from app.config.config_loader import load_layered_json_config
            from app.config.paths import get_memory_subpath
            from app.scheduler import project_tracker, watchdogs
            cfg = {**self.WATCHDOG_DEFAULTS,
                   **((load_layered_json_config("config/scheduler_config.json") or {}).get("watchdogs") or {})}
            if not cfg["enabled"]:
                return
            now = datetime.now()
            findings = {}
            for f in watchdogs.stale_watchers(list(self.queue.tasks.values()), self._run_ledger, now,
                                              cfg["stale_factor"], cfg["grace_seconds"]):
                findings[f"watcher_stale:{f['task_id']}"] = ("watcher_stale", f)
            stalled = await asyncio.to_thread(
                lambda: watchdogs.stalled_project_items(project_tracker.list_projects(), now,
                                                        cfg["in_progress_days"], cfg["blocked_days"]))
            if stalled:
                findings["project_stalled"] = ("project_stalled", {"count": len(stalled), "items": stalled[:25]})
            waiting = watchdogs.waiting_for_human(list(self.queue.tasks.values()), self._run_ledger, now,
                                                  cfg["hitl_remind_hours"], cfg["hitl_escalate_hours"])
            if waiting:
                findings["hitl_waiting"] = ("hitl_waiting", {"count": len(waiting), "items": waiting[:15],
                                                              "escalated": sum(1 for w in waiting if w["level"] == "escalated"),
                                                              "orphaned": sum(1 for w in waiting if w["orphaned"]),
                                                              "how_to_reply": 'reply_to_task(task_id=..., reply=...) or scheduler(action="remove", task_id=...) for an orphan'})
            dreams = watchdogs.dreams_stale(get_memory_subpath("dreams"), now, cfg["dreams_max_age_days"])
            if dreams:
                findings["dreams_stale"] = ("dreams_stale", dreams)

            import json as _json
            path = self._watchdog_state_path()
            try:
                seen = _json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                seen = {}
            realert = timedelta(hours=cfg["realert_hours"])
            fresh = {}
            for key, (kind, data) in findings.items():
                last = seen.get(key)
                due = last is None or now - datetime.fromisoformat(last) >= realert
                fresh[key] = now.isoformat() if due else last
                if not due:
                    continue
                title = {
                    "watcher_stale": f"Watcher has not succeeded: {data.get('task_id')} ({data.get('hours_since_success')}h since last success)",
                    "project_stalled": f"{data.get('count')} project item(s) have stopped moving",
                    "dreams_stale": f"Memory consolidation output is {data.get('age_days')} days old",
                    "hitl_waiting": (f"{data.get('count')} question(s) waiting for you "
                                     f"({data.get('escalated')} over 72h, {data.get('orphaned')} orphaned)"),
                }[kind]
                severe = kind == "hitl_waiting" and data.get("escalated")
                await self._broadcast({"event_type": kind, "severity": "error" if severe else "warning", "notify_user": True,
                                       "title": title, "data": data})
                self._log(f"Watchdog: {title}", "warning")
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(_json.dumps(fresh), encoding="utf-8")
            tmp.replace(path)
        except Exception as e:
            self._log(f"Watchdog check failed: {type(e).__name__}: {e}", "error")

    def _refresh_model_limits(self) -> None:
        """Refresh public model metadata and re-apply real context/output limits (runs in a thread)."""
        try:
            from app.scheduler.resource_pool import get_shared_resource_manager
            changed = get_shared_resource_manager().apply_registry_limits(refresh=True)
            self._log(f"model limits refreshed; {len(changed)} resource(s) changed: {changed}")
        except Exception as e:
            self._log(f"model limits refresh failed: {e}", "error")

    async def _probe_resources_and_notify(self) -> None:
        """Probe resource endpoints and tell the user about failures, recoveries and new resources.

        Failures name the best live replacement from the same tier as a proposal only;
        the pool's normal priority walk already skips the dead resource, and any
        config change stays a human decision.
        """
        self._probing_resources = True
        try:
            rm = self.executor._get_agentic_executor()._rm
            transitions = await asyncio.to_thread(rm.probe_all)
            new_ids = await asyncio.to_thread(rm.detect_new_resources)
            for rid in new_ids:
                res = rm._resources.get(rid)
                await self._broadcast({
                    "event_type": "resource_new",
                    "severity": "info",
                    "notify_user": True,
                    "title": f"New resource: {rid}",
                    "data": {"resource_id": rid, "model": getattr(res, "model", ""),
                             "tier": res.tier.value if res else None,
                             "base_url": getattr(res, "base_url", "")},
                })
            for t in transitions:
                rid, new = t["resource_id"], t["to"]
                if new == "live" and t["from"] is None:
                    continue  # first sighting of a healthy resource is not news
                failed = new in ("unreachable", "auth_failed", "error", "model_missing")
                data = dict(t)
                if failed:
                    res = rm._resources.get(rid)
                    repl = rm.acquire(tier_preference=[res.tier], exclude_ids={rid}) if res else None
                    data["proposed_replacement"] = repl.id if repl else None
                await self._broadcast({
                    "event_type": "resource_health",
                    "severity": "warning" if failed else "info",
                    "notify_user": True,
                    "title": f"Resource {rid}: {t['from'] or 'unknown'} -> {new}",
                    "data": data,
                })
        except Exception as e:
            self._log(f"Resource probe failed: {type(e).__name__}: {e}", "error")
        finally:
            self._probing_resources = False

    async def _maybe_run_benchmark_rerun(self) -> None:
        """
        When the scheduler is idle, pick a completed production task and re-run
        it with the next untested free resource for cross-model comparison.

        Shadow tasks are low-priority and marked with is_benchmark_rerun=True so
        they don't appear in the user's HITL inbox and don't trigger dreaming.
        If both the original and rerun produce final answers, an LLM-as-judge
        step scores answer quality and the result is stored in the benchmark log.
        """
        try:
            candidate = self._benchmark_store.get_rerun_candidate()
            if candidate is None:
                self._log("Benchmark: no rerun candidates (all resources tested or rate limit)", "debug")
                return

            resource_id = candidate.get("pinned_resource", "unknown")
            self._log(f"Benchmark: scheduling rerun with resource '{resource_id}'")

            shadow = Task(
                type=TaskType.INTERNAL_ASSIGNMENT,
                config=candidate,
                priority=TaskPriority.LOW,
            )
            shadow.created_by = "benchmark"
            self.queue.add(shadow)
            self.wake()

            await self._broadcast({
                "event_type": "system_notification",
                "severity": "info",
                "title": f"Benchmark rerun queued ({resource_id})",
                "notify_user": False,
                "data": {
                    "resource_id": resource_id,
                    "goal_preview": candidate.get("goal", "")[:60],
                    "original_task_id": candidate.get("benchmark_original_task_id"),
                },
            })
        except Exception as e:
            self._log(f"Benchmark rerun scheduling failed (non-fatal): {e}", "warning")

    async def _run_benchmark_judge(self, rerun_task: Task, rerun_result) -> None:
        """
        After a benchmark rerun completes, compare its answer against the original
        using an LLM-as-judge. Stores the score in the benchmark log.
        """
        try:
            config = rerun_task.config or {}
            original_task_id = config.get("benchmark_original_task_id")
            if not original_task_id:
                return

            # Load original answer from task report
            original_answer = self._load_final_answer(original_task_id)
            rerun_answer = (rerun_result.metrics or {}).get("final_answer", "")
            if not original_answer or not rerun_answer:
                return

            goal = config.get("goal", "")
            rm = self.executor._agentic_executor._rm if hasattr(self.executor, "_agentic_executor") else None
            if rm is None:
                return

            score, winner = await self._benchmark_store.judge_async(
                goal=goal,
                original_answer=original_answer,
                rerun_answer=rerun_answer,
                resource_manager=rm,
            )
            self._benchmark_store.record_judge_result(rerun_task.id, score, winner)
            self._log(
                f"Benchmark judge: {rerun_task.id} vs {original_task_id} → "
                f"winner={winner} score={score}"
            )
        except Exception as e:
            self._log(f"Benchmark judge failed (non-fatal): {e}", "debug")

    def _load_final_answer(self, task_id: str) -> Optional[str]:
        """Try to load the final answer for a completed task from its task report."""
        try:
            from app.config.paths import get_memory_subpath
            report_path = Path(get_memory_subpath("task_reports", f"{task_id}.json"))
            if report_path.exists():
                with open(report_path) as f:
                    d = json.load(f)
                return d.get("final_answer") or d.get("content")
        except Exception:
            pass
        return None

    def _schedule_dreaming_for_agentic_task(self, task: Task):
        """
        After a successful agentic task, auto-create a dreaming task
        to consolidate the session into long-term memory.

        config["ephemeral"] opts out (probes and tests must not write into long-term memory).
        """
        if (task.config or {}).get("ephemeral"):
            return
        try:
            from app.scheduler.session_storage import SessionStorage

            # Load the session file
            session_file = None
            if task.result and task.result.output_file:
                session_file = task.result.output_file
            if task.result and task.result.metrics:
                session_file = session_file or task.result.metrics.get("session_file")

            if not session_file:
                self._log(f"No session file for task {task.id}, skipping dreaming", "debug")
                return

            storage = SessionStorage()
            session = storage.load_session(task.id)
            if session is None:
                self._log(f"Could not load session for task {task.id}", "warning")
                return

            # Convert messages to conversation text
            lines = []
            for msg in session.messages:
                lines.append(f"[{msg.role}] {msg.content}")
            conversation_text = "\n".join(lines)

            if not conversation_text.strip():
                self._log(f"Empty session for task {task.id}, skipping dreaming", "debug")
                return

            # Get goal and final answer for metadata
            goal = (task.config or {}).get("goal", "")
            role_id = (task.config or {}).get("role_id")
            final_answer = session.final_answer or ""
            iterations = len(session.messages)

            dreaming_task_id = f"dreaming_agentic_{task.id}"

            # Use session_compactor for better serialization and structured storage
            try:
                from app.dreaming.session_compactor import build_session_text
                compacted_text = build_session_text(task.id)
                if compacted_text:
                    conversation_text = compacted_text
            except Exception:
                pass  # fall back to the naive serialization already in conversation_text

            from app.config.config_loader import load_layered_json_config
            from app.scheduler.dreaming_input import split_for_dreaming
            max_chars = int(((load_layered_json_config("config/scheduler_config.json") or {})
                             .get("dreaming") or {}).get("max_input_chars", 24000))
            pinned_id = ((load_layered_json_config("config/scheduler_config.json") or {})
                         .get("dreaming") or {}).get("resource_id")
            if pinned_id:
                # The pinned connection's profile may allow less text per call than the global limit.
                from app.scheduler.prompt_profiles import resolve_call_profile
                from app.scheduler.resource_pool import get_shared_resource_manager
                pinned = get_shared_resource_manager()._resources.get(pinned_id)
                if pinned is None:
                    raise ValueError(f"dreaming.resource_id {pinned_id!r} is not a configured resource")
                limit = resolve_call_profile(pinned, "memory.dreaming.chunk").max_input_chars
                if limit:
                    max_chars = min(max_chars, limit)
            parts = split_for_dreaming(conversation_text, max_chars)
            for n, part in enumerate(parts, 1):
                suffix = "" if n == 1 else f"_p{n}"
                part_id = f"{dreaming_task_id}{suffix}"
                dreaming_task = Task(
                    id=part_id,
                    type=TaskType.DREAMING,
                    priority=TaskPriority.LOW,
                    config={
                        "conversation_id": f"sessions/session_{task.id}{suffix}",
                        "conversation_text": part,
                        "quality_level": "basic",
                        "source": "task_output",  # not the owner's own chat: dreaming.scopes.task_output applies
                        "role_id": role_id,  # role-scope the session memory
                        "metadata": {
                            "source": "session_compaction",
                            "original_task_id": task.id,
                            "role_id": role_id,
                            "goal": goal,
                            "final_answer": final_answer[:500] if final_answer else None,
                            "message_count": iterations,
                            "part": n,
                            "parts": len(parts),
                        },
                    },
                    description=f"Session compaction for task {task.id} (part {n}/{len(parts)})",
                    created_by="system",
                )
                if self.queue.add(dreaming_task):
                    self._log(f"Scheduled dreaming task {part_id} for agentic task {task.id} (part {n}/{len(parts)})")
                else:
                    self._log(f"Dreaming task {part_id} already exists", "debug")

            # Queue atomic fact extraction if the final answer is a substantial report
            MIN_REPORT_LENGTH = 500  # chars — skip trivial or empty outputs
            role_id = role_id or "unknown"
            if final_answer and len(final_answer) >= MIN_REPORT_LENGTH:
                doc_task_id = f"dreaming_doc_{task.id}"
                doc_task = Task(
                    id=doc_task_id,
                    type=TaskType.DREAMING,
                    priority=TaskPriority.LOW,
                    config={
                        "mode": "document",
                        "doc_id": f"reports/{role_id}/report_{task.id}",
                        "conversation_text": final_answer,
                        "quality_level": "basic",
                        "source": "task_output",
                        "role_id": role_id,
                        "metadata": {
                            "source": "report_extraction",
                            "original_task_id": task.id,
                            "goal": goal,
                            "role_id": role_id,
                        },
                    },
                    description=f"Atomic fact extraction for task {task.id} report",
                    created_by="system",
                )
                if self.queue.add(doc_task):
                    self._log(f"Scheduled document dreaming task {doc_task_id} for task {task.id}")

        except Exception as e:
            self._log(f"Failed to schedule dreaming for task {task.id}: {e}", "error")

    def _store_agentic_result_to_memory(self, task: Task, result) -> None:
        """
        After a successful agentic task, write the goal + final answer to memory
        so the user (and future agents) can find it without reading the session file.
        config["ephemeral"] opts out.
        """
        if (task.config or {}).get("ephemeral"):
            return
        try:
            if not self.memory_service:
                return
            final_answer = (result.metrics or {}).get("final_answer", "")
            goal = (task.config or {}).get("goal", task.id)
            role_id = (task.config or {}).get("role_id")
            role_tag = f" (role: {role_id})" if role_id else ""

            user_message = f"Task{role_tag}: {goal}"
            assistant_message = final_answer or "(task completed — no final answer extracted)"

            self.memory_service.add_user_message(user_message)
            self.memory_service.add_assistant_message(assistant_message)
            self._log(f"Stored result of task {task.id} to memory")
        except Exception as e:
            self._log(f"Failed to store result to memory for task {task.id}: {e}", "error")

    async def _connect_mcp_servers(self):
        """Eagerly connect all configured external MCP servers at startup."""
        try:
            mgr = self.executor._mcp_client_manager
            if mgr and mgr.has_servers():
                tool_registry = self.executor._get_agentic_executor()._tool_registry
                # discover_and_register calls connect_all() internally — don't pre-call it
                # or the second connect_all() inside sees already-connected servers and
                # returns {} causing no tools to be registered.
                count = await mgr.discover_and_register(tool_registry)
                self._log(f"MCP startup: connected {list(mgr._sessions.keys())}, registered {count} tools")
        except Exception as e:
            self._log(f"MCP server startup connect failed (non-fatal): {e}", "warning")

    def _seed_tasks_from_config(self):
        """
        Seed default recurring tasks from config/scheduler_config.json.
        Tasks already in the queue are skipped; disabled tasks are ignored.
        """
        from app.config.config_loader import load_layered_json_config
        from app.scheduler.triggers import CronTrigger

        try:
            cfg = load_layered_json_config("config/scheduler_config.json")
        except Exception as e:
            self._log(f"Could not load scheduler_config.json: {e}", "warning")
            return

        priority_map = {
            "critical": TaskPriority.CRITICAL,
            "high": TaskPriority.HIGH,
            "medium": TaskPriority.MEDIUM,
            "low": TaskPriority.LOW,
        }
        type_map = {t.value: t for t in TaskType}

        for entry in cfg.get("default_tasks", []):
            if not entry.get("enabled", True):
                continue

            task_id = entry.get("id")
            if not task_id:
                self._log("Skipping default_task with no id", "warning")
                continue

            if self.queue.get(task_id):
                continue  # already seeded

            task_type_str = entry.get("type", "")
            task_type = type_map.get(task_type_str)
            if task_type is None:
                self._log(f"Unknown task type '{task_type_str}' for {task_id}", "warning")
                continue

            cron = entry.get("cron")
            priority = priority_map.get(entry.get("priority", "low"), TaskPriority.LOW)
            resources_cfg = entry.get("resources", {})

            # Compute first run from cron expression
            first_run = None
            if cron:
                try:
                    trigger = CronTrigger(cron)
                    first_run = trigger.get_next_run_time(after=datetime.now())
                except Exception as e:
                    self._log(f"Invalid cron '{cron}' for {task_id}: {e}", "warning")

            task = Task(
                id=task_id,
                type=task_type,
                schedule=first_run,
                cron_expression=cron,
                priority=priority,
                config=entry.get("config", {}),
                resources=TaskResources(**resources_cfg) if resources_cfg else TaskResources(),
                description=entry.get("description", ""),
                created_by="system",
            )
            if self.queue.add(task):
                self._log(
                    f"Seeded default task {task_id}"
                    + (f" scheduled at {first_run.isoformat()}" if first_run else "")
                )

    def _clear_run_state_logged(self, task: Task, why: str) -> None:
        """Drop per-run bookkeeping from a recurring task's config and say so."""
        removed = clear_run_state(task.config)
        if removed:
            self._log(f"Task {task.id}: cleared per-run state {sorted(removed)} ({why})")

    def _sanitize_recurring_run_state(self) -> None:
        """Repair recurring tasks that already carry per-run state from an earlier cycle.

        A PENDING cron task with no retry in progress and no waiting HITL reply is between
        runs, so any resume/HITL bookkeeping on it is stale and would make the next run
        resume an old session. Tasks mid-retry (retry_count > 0) or holding a reply
        (reply_to_question) legitimately keep it.
        """
        repaired = 0
        for task in list(self.queue.tasks.values()):
            between_runs = (
                task.cron_expression
                and task.status == TaskStatus.PENDING
                and task.retry_count == 0
                and "reply_to_question" not in task.config
            )
            if not between_runs:
                continue
            removed = clear_run_state(task.config)
            if removed:
                repaired += 1
                self._log(f"Startup repair: recurring task {task.id} cleared stale per-run state {sorted(removed)}")
                self.queue.update(task)
        if repaired:
            self._log(f"Startup repair: {repaired} recurring task(s) no longer resume a stale session")

    def _recover_stuck_running_tasks(self) -> None:
        """
        Startup recovery: reset any task left in RUNNING state from a previous
        daemon run.  These are zombies — the previous process died (SIGKILL,
        crash, forced restart) before it could update the queue.

        Strategy:
          - Cron tasks  → reschedule for the next natural fire time so they
                          run on schedule.  The last successful result (if any)
                          is preserved so the queue doesn't lose history.
          - One-shot    → reset to PENDING so the task is retried.  We don't
                          mark them FAILED because daemon restarts are often
                          rapid (config reloads, /mcp reconnects) and killing
                          a task that barely started would be surprising.
                          Long-running zombies (> max_duration_seconds) will
                          be caught by the wall-clock timeout in _execute_task.
        """
        from app.scheduler.triggers import CronTrigger

        recovered = 0
        for task in list(self.queue.tasks.values()):
            if task.status != TaskStatus.RUNNING:
                continue

            recovered += 1
            if task.cron_expression:
                try:
                    trigger = CronTrigger(task.cron_expression)
                    next_run = trigger.get_next_run_time(after=datetime.now())
                except Exception:
                    next_run = None

                # Preserve last error info but clear runtime state
                task.last_error = "Daemon restarted while task was running (zombie recovered)"
                task.last_failed_at = datetime.now()
                task.status = TaskStatus.PENDING
                task.schedule = next_run
                task.started_at = None
                task.completed_at = None
                task.pending_question = None  # clear stale HITL state on restart
                self._clear_run_state_logged(task, "zombie recovery")
                # NOTE: task.result is intentionally kept — it reflects the last
                # successful run and is valuable for history / debug.
                self._log(
                    f"Startup recovery: cron zombie {task.id} → rescheduled for "
                    + (next_run.isoformat() if next_run else "ASAP")
                )
            else:
                # One-shot: reset to PENDING so it retries immediately.
                task.status = TaskStatus.PENDING
                task.started_at = None
                task.completed_at = None
                self._log(f"Startup recovery: one-shot zombie {task.id} → PENDING (will retry)")

            self.queue.update(task)

        if recovered:
            self._log(f"Startup recovery: cleaned up {recovered} zombie RUNNING task(s)")

    async def _drain_running_tasks(self, timeout: float = 30.0):
        """
        Wait for all in-flight asyncio tasks to finish before shutdown.
        If they don't finish within the timeout, mark the corresponding
        queue tasks as FAILED so the next startup doesn't see them as zombies.
        """
        if not self._running_tasks:
            return
        self._log(f"Draining {len(self._running_tasks)} running task(s) (timeout={timeout}s)")
        try:
            await asyncio.wait_for(
                asyncio.gather(*self._running_tasks, return_exceptions=True),
                timeout=timeout,
            )
            self._log("All running tasks drained")
        except asyncio.TimeoutError:
            self._log(
                f"{len(self._running_tasks)} task(s) still running after drain timeout — "
                "marking as failed to prevent zombies on next startup",
                "warning",
            )
            # Mark every task still in RUNNING state as FAILED so the queue on
            # disk is clean when the next daemon picks it up.
            for task in list(self.queue.tasks.values()):
                if task.status == TaskStatus.RUNNING:
                    task.mark_failed("Daemon shutdown: task did not complete before timeout")
                    self.queue.update(task)
                    self._log(f"Drain timeout: marked {task.id} as FAILED")

    def stop(self):
        """Stop the scheduler gracefully.

        Sets running=False and immediately signals _wake_event so the ticker
        loop exits on its next iteration rather than waiting out the full
        tick_interval. This prevents the old event loop's ticker from still
        being alive when daemon_restart creates a new loop and new asyncio
        primitives — which would cause 'bound to a different event loop' errors.
        """
        self._log("Stop requested")
        self.running = False
        # Wake the ticker so it sees running=False immediately instead of
        # sleeping for up to tick_interval seconds.
        if self._wake_event is not None and self._scheduler_loop is not None:
            try:
                self._scheduler_loop.call_soon_threadsafe(self._wake_event.set)
            except RuntimeError:
                pass  # loop already closed — that's fine

    def add_task(self, task: Task) -> bool:
        """
        Add a new task to the queue

        Args:
            task: Task to add

        Returns:
            True if added successfully
        """
        success = self.queue.add(task)
        if success:
            self._log(f"Task added: {task.id} ({task.type.value})")
            self.wake()  # Don't wait for the next tick — run now
        else:
            self._log(f"Task already exists: {task.id}", "warning")
        return success

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID"""
        return self.queue.get(task_id)

    def remove_task(self, task_id: str) -> bool:
        """Remove task by ID"""
        success = self.queue.remove(task_id)
        if success:
            self._log(f"Task removed: {task_id}")
        return success

    def list_tasks(self, **filters) -> list:
        """List tasks with optional filters"""
        return self.queue.list_tasks(**filters)

    def get_status(self) -> Dict[str, Any]:
        """
        Get scheduler status

        Returns:
            Dictionary with current state and statistics
        """
        queue_stats = self.queue.get_statistics()

        return {
            "running": self.running,
            "tick_count": self.tick_count,
            "tick_interval": self.tick_interval,
            "max_concurrent": self.max_concurrent,
            "running_tasks": len(self._running_tasks),
            "current_task": {
                "id": self.current_task.id,
                "type": self.current_task.type.value,
                "started_at": self.current_task.started_at.isoformat()
                if self.current_task.started_at
                else None,
            }
            if self.current_task
            else None,
            "statistics": {
                **self.stats,
                "started_at": self.stats["started_at"].isoformat()
                if self.stats["started_at"]
                else None,
                "last_tick": self.stats["last_tick"].isoformat()
                if self.stats["last_tick"]
                else None,
            },
            "queue": queue_stats,
        }
