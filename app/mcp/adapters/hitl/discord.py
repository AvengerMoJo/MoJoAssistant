"""Discord HITL Adapter.

Implements the HITLAdapter contract using the Discord bot already running for
community chat. The bot is owned by discord_gateway.py; this adapter registers
itself so the shared on_ready hook wires the Discord client in.

Transport lifecycle:
  start()  — registers self with discord_gateway; the bot task is started
             separately by http.py (shared with community chat)
  stop()   — unregisters; pending HITL messages remain visible in Discord
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.mcp.adapters.hitl.base import HITLAdapter

logger = logging.getLogger(f"mojo_assistant.{__name__}")

# Durable stamp (in task.config, persisted by the queue) recording when this
# adapter last successfully posted a HITL message for the task. Mirrors
# Quality Monitor's _qm_escalated_at pattern (app/scheduler/quality_monitor.py).
HITL_POSTED_KEY = "_hitl_posted_at"
# Re-post once if still unanswered after this long, matching Quality
# Monitor's WAITING_TOO_LONG_HOURS convention — never silence forever.
HITL_REPOST_AFTER_HOURS = 24
# Catch-up after a restart: at most this many questions as separate messages,
# the rest (and all reminders) in a single digest. Spacing avoids a burst.
HITL_CATCHUP_MAX_INDIVIDUAL = 5
HITL_CATCHUP_SPACING_SECONDS = 1.5


class DiscordHITLAdapter(HITLAdapter):
    """Sends HITL proposals to the owner's private Discord channel with buttons."""

    adapter_type = "discord_owner"

    def __init__(self, adapter_id: str, config: dict[str, Any]) -> None:
        super().__init__(adapter_id, config)
        self._client: Any = None
        self._channel_id: Optional[int] = self._channel_id_from_config()
        # message_id -> (task_id, choices)
        self._pending: Dict[int, Tuple[str, List[str]]] = {}

    def _channel_id_from_config(self) -> Optional[int]:
        import os
        raw = (
            self.config.get("channel_id")
            or os.getenv("DISCORD_OWNER_CHANNEL_ID", "")
        ).strip()
        return int(raw) if str(raw).isdigit() else None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        from app.community.discord_gateway import register_hitl_adapter
        register_hitl_adapter(self)
        logger.info("[hitl/discord] registered with discord_gateway (channel=%s)", self._channel_id)

    async def stop(self) -> None:
        from app.community.discord_gateway import register_hitl_adapter
        register_hitl_adapter(None)
        logger.info("[hitl/discord] unregistered from discord_gateway")

    # ------------------------------------------------------------------
    # Called by discord_gateway.on_ready
    # ------------------------------------------------------------------

    def set_client(self, client: Any) -> None:
        self._client = client
        logger.info("[hitl/discord] client set, channel_id=%s", self._channel_id)

    async def on_ready_hook(self) -> None:
        """Catch up any tasks already waiting for input when the bot connects."""
        await self._catchup_waiting_tasks()

    async def _catchup_waiting_tasks(self) -> None:
        logger.info("[hitl/discord] catch-up: running, scheduler=%s", self._scheduler is not None)
        if not self._scheduler:
            logger.warning("[hitl/discord] catch-up: no scheduler set — skipping")
            return
        try:
            from app.scheduler.models import TaskStatus
            waiting = self._scheduler.queue.list_tasks(status=TaskStatus.WAITING_FOR_INPUT)
            logger.info("[hitl/discord] catch-up: found %d waiting task(s)", len(waiting))
            fresh, stale = [], []
            for task in waiting:
                if not task.pending_question:
                    continue
                if self._hitl_recently_posted(task):
                    logger.info("[hitl/discord] catch-up: task %s HITL already posted — skipping", task.id)
                    continue
                if task.id in {tid for tid, _ in self._pending.values()}:
                    continue
                # Never posted -> a real new question, post it on its own.
                # Posted before but past the reminder window -> reminder only.
                (stale if (task.config or {}).get(HITL_POSTED_KEY) else fresh).append(task)

            # 2026-11-16: a restart reposted all 25 waiting questions as 25
            # messages. At most HITL_CATCHUP_MAX_INDIVIDUAL are posted one by
            # one (spaced out); everything else — reminders and overflow —
            # goes into ONE digest message the owner can read in one go.
            individual = fresh[:HITL_CATCHUP_MAX_INDIVIDUAL]
            digest = fresh[HITL_CATCHUP_MAX_INDIVIDUAL:] + stale
            for i, task in enumerate(individual):
                if i:
                    await asyncio.sleep(HITL_CATCHUP_SPACING_SECONDS)
                choices = task.config.get("pending_options") or task.config.get("pending_choices") or []
                logger.info("[hitl/discord] catch-up: notifying task %s", task.id)
                await self.send_hitl(task.id, task.pending_question, choices)
            if digest:
                logger.info("[hitl/discord] catch-up: %d question(s) in one digest", len(digest))
                await self._run_on_client_loop(self._send_digest_impl(digest))
        except Exception as exc:
            logger.warning("[hitl/discord] catch-up failed: %s", exc, exc_info=True)

    @staticmethod
    def _digest_line(index: int, task: Any) -> str:
        question = " ".join((task.pending_question or "").split())
        choices = (task.config or {}).get("pending_options") or (task.config or {}).get("pending_choices") or []
        line = f"{index}. `{task.id}` — {question[:160]}"
        if len(question) > 160:
            line += "…"
        if choices:
            line += "\n    options: " + " | ".join(str(c)[:40] for c in choices[:5])
        return line

    async def _send_digest_impl(self, tasks: List[Any]) -> None:
        """One message listing every unanswered question (id, text, options).

        Replaces N separate messages after a restart. Reply with the
        reply_to_task tool or in this channel; each listed task is stamped so
        the next reminder is a full window away."""
        ch = await self._get_channel()
        if ch is None:
            logger.warning("[hitl/discord] owner channel not available — cannot send digest")
            return
        import discord  # type: ignore
        lines = [self._digest_line(i, t) for i, t in enumerate(tasks, 1)]
        pages, cur = [], ""
        for line in lines:
            if cur and len(cur) + len(line) + 1 > 3800:
                pages.append(cur)
                cur = ""
            cur += line + "\n"
        if cur:
            pages.append(cur)
        for n, body in enumerate(pages, 1):
            title = f"{len(tasks)} question(s) still waiting for you"
            if len(pages) > 1:
                title += f" ({n}/{len(pages)})"
            embed = discord.Embed(title=title, description=body, color=discord.Color.orange())
            embed.set_footer(text="digest — answer with reply_to_task(task_id, reply)")
            await ch.send(embed=embed)
        for t in tasks:
            self._stamp_hitl_posted(t.id)
            if self._is_notification_only(t.id):
                self._complete_notification_only_task(t.id)

    # ------------------------------------------------------------------
    # Durable post dedupe (restart-safe)
    # ------------------------------------------------------------------

    def _stamp_hitl_posted(self, task_id: str) -> None:
        """Persistently mark that this task's HITL was posted to Discord.

        The in-memory self._pending map resets on every process restart
        while the task itself persists in WAITING_FOR_INPUT, so an
        in-memory-only guard cannot stop the catch-up hook from re-posting
        the same question after each restart. Same durable-stamp pattern as
        Quality Monitor's _mark_escalated: mutate task.config, then
        queue.update() so it hits disk. Best-effort — a stamp failure must
        not unwind a post that already succeeded."""
        if not self._scheduler:
            return
        try:
            task = self._scheduler.queue.get(task_id)
            if task is None:
                return
            task.config = dict(task.config or {})
            task.config[HITL_POSTED_KEY] = datetime.now().isoformat()
            self._scheduler.queue.update(task)
        except Exception as exc:
            logger.warning(
                "[hitl/discord] could not stamp %s on task %s: %s",
                HITL_POSTED_KEY, task_id, exc, exc_info=True,
            )

    def _hitl_recently_posted(self, task: Any, now: Optional[datetime] = None) -> bool:
        """True if this task's HITL was posted no more than
        HITL_REPOST_AFTER_HOURS ago. A stamp older than that means the
        question has been sitting in the owner channel unanswered for a day
        — allow exactly one re-post (the re-post re-stamps, so it repeats
        at most once per window)."""
        raw = (task.config or {}).get(HITL_POSTED_KEY)
        if not raw:
            return False
        try:
            posted_at = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return False
        now = now or datetime.now()
        # Strictly-past threshold re-posts, matching QM's classify_task
        # ((now - since) > WAITING_TOO_LONG_HOURS escalates): a stamp exactly
        # 24h old still suppresses.
        return (now - posted_at) <= timedelta(hours=HITL_REPOST_AFTER_HOURS)

    # ------------------------------------------------------------------
    # Cross-loop bridge
    # ------------------------------------------------------------------

    async def _run_on_client_loop(self, coro: Any) -> Any:
        """Run `coro` on the Discord client's own event loop and await the
        result from whatever loop/thread we're actually called on.

        The scheduler runs in its own dedicated thread with its own event
        loop (app/mcp/core/tools.py run_scheduler: loop.run_until_complete),
        separate from the loop discord.py's Client (and its aiohttp
        ClientSession) was started on. Awaiting a Discord API call directly
        from the scheduler's loop raises aiohttp's "Timeout context manager
        should be used inside a task" -- the session belongs to a different
        loop than the one actually executing the await. Found live
        2026-09-22: every ask_user HITL prompt failed to post to Discord
        with exactly this error, so nothing ever reached the owner channel
        to reply to.

        Mirrors the already-correct pattern in Scheduler.wake() (see
        app/scheduler/core.py) for the reverse direction.
        """
        target_loop = getattr(self._client, "loop", None)
        if target_loop is None:
            return await coro
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if current_loop is target_loop:
            return await coro
        future = asyncio.run_coroutine_threadsafe(coro, target_loop)
        return await asyncio.wrap_future(future)

    # ------------------------------------------------------------------
    # Channel helper
    # ------------------------------------------------------------------

    async def _get_channel(self) -> Any:
        if not self._client or not self._channel_id:
            return None
        ch = self._client.get_channel(self._channel_id)
        if ch is None:
            try:
                ch = await self._client.fetch_channel(self._channel_id)
            except Exception as exc:
                logger.warning(
                    "[hitl/discord] cannot fetch channel %s: %s", self._channel_id, exc, exc_info=True
                )
        return ch

    # ------------------------------------------------------------------
    # Outbound
    # ------------------------------------------------------------------

    async def send_hitl(
        self,
        task_id: str,
        question: str,
        choices: List[str],
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        await self._run_on_client_loop(
            self._send_hitl_impl(task_id, question, choices, context)
        )

    async def _send_hitl_impl(
        self,
        task_id: str,
        question: str,
        choices: List[str],
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        ch = await self._get_channel()
        if ch is None:
            logger.warning("[hitl/discord] owner channel not available — cannot send HITL")
            return
        try:
            import discord  # type: ignore
            ctx = context or {}
            role_id = ctx.get("role_id", "")
            goal_preview = ctx.get("goal_preview", "") or ctx.get("description", "")
            dashboard_url = ctx.get("dashboard_url", "")

            # Alerts (QM escalations, infra-failure questions) are FYI-only --
            # nobody replies to fix a dead backend or acknowledge a QM
            # classification. Visually distinct from real questions so a
            # human scanning the channel can tell at a glance which of N
            # messages is actually theirs to answer. Found live 2026-09-23:
            # both kinds rendered identically ("Owner Action Required",
            # orange), which is exactly what made a 16-message catch-up burst
            # unreadable.
            is_alert = self._is_notification_only(task_id)
            if is_alert:
                embed = discord.Embed(
                    title="System Alert (no reply needed)",
                    description=question[:4096],
                    color=discord.Color.light_grey(),
                )
            else:
                embed = discord.Embed(
                    title="Owner Action Required",
                    description=question[:4096],
                    color=discord.Color.orange(),
                )
            if role_id:
                embed.add_field(name="Role", value=role_id, inline=True)
            if goal_preview:
                embed.add_field(name="Goal", value=goal_preview[:512], inline=False)
            if not is_alert and not choices:
                embed.add_field(
                    name="How to reply",
                    value="Type your response in this channel — no buttons needed.",
                    inline=False,
                )
            if not is_alert and choices:
                # Discord button labels are hard-capped at 80 chars (the button
                # itself truncates the label below) -- a long option would
                # otherwise be silently unreadable, or reject the whole message
                # if it ever exceeded that cap before truncation. Spell out the
                # full text here so nothing is lost either way.
                options_text = "\n".join(f"{i}. {c}" for i, c in enumerate(choices[:5], 1))
                embed.add_field(name="Options", value=options_text[:1024], inline=False)
            if dashboard_url:
                embed.add_field(name="Dashboard", value=dashboard_url, inline=False)
            footer_text = f"task: {task_id}"
            embed.set_footer(text=footer_text)

            view = _HITLView(task_id=task_id, choices=choices, adapter=self) if not is_alert else None
            msg = await ch.send(embed=embed, view=view if choices else None)
            self._pending[msg.id] = (task_id, choices)
            logger.info("[hitl/discord] HITL posted (task=%s, msg=%s)", task_id, msg.id)
            self._stamp_hitl_posted(task_id)
            if is_alert:
                self._complete_notification_only_task(task_id)
        except Exception as exc:
            logger.error("[hitl/discord] failed to send HITL: %s", exc, exc_info=True)

    def _complete_notification_only_task(self, task_id: str) -> None:
        """A notification-only task (QM alert, infra-failure question) has
        now done its one job -- delivering the notification. Nothing will
        ever 'reply' to it, so leaving it in WAITING_FOR_INPUT just
        accumulates forever in the same queue as real pending questions.

        Found live 2026-10-03: 11 of 20 waiting_for_input tasks were these
        permanent notification-only entries, some over a week old, burying
        genuinely actionable ones (a real prioritization question sat
        unanswered the whole time, lost in the noise). Complete it right
        after delivery instead -- it already did the only thing it was
        for. Best-effort: a failure here must not unwind the post that
        already succeeded."""
        if not self._scheduler:
            return
        try:
            from app.scheduler.models import TaskResult, TaskStatus
            task = self._scheduler.queue.get(task_id)
            if task is None or task.status != TaskStatus.WAITING_FOR_INPUT:
                return
            task.pending_question = None
            task.mark_completed(TaskResult(success=True, metrics={"delivered_via": "discord_hitl_alert"}))
            self._scheduler.queue.update(task)
        except Exception as exc:
            logger.warning(
                "[hitl/discord] could not complete notification-only task %s: %s",
                task_id, exc, exc_info=True,
            )

    async def send_notification(self, title: str, body: str, severity: str = "info") -> None:
        await self._run_on_client_loop(self._send_notification_impl(title, body, severity))

    async def _send_notification_impl(self, title: str, body: str, severity: str = "info") -> None:
        ch = await self._get_channel()
        if ch is None:
            return
        try:
            import discord  # type: ignore
            color_map = {
                "info": discord.Color.blue(),
                "warning": discord.Color.yellow(),
                "error": discord.Color.red(),
                "critical": discord.Color.dark_red(),
            }
            embed = discord.Embed(
                title=title,
                description=body[:4096],
                color=color_map.get(severity, discord.Color.blue()),
            )
            await ch.send(embed=embed)
        except Exception as exc:
            logger.error("[hitl/discord] failed to send notification: %s", exc, exc_info=True)

    # ------------------------------------------------------------------
    # Inbound
    # ------------------------------------------------------------------

    async def handle_button_click(self, task_id: str, choice: str) -> None:
        self._resolve_pending_by_task(task_id)
        self.handle_response(task_id, choice)

    async def handle_owner_message(self, message: Any) -> None:
        """Route a free-text owner message to the most recent pending HITL
        task that actually expects a reply.

        Quality Monitor's alert tasks (config.source == "quality_monitor")
        are pure one-way notifications -- Task(type=CUSTOM, no "command")
        posted to WAITING_FOR_INPUT purely so this adapter's existing
        send_hitl path delivers them, never meant to be resumed. Found
        live 2026-09-22: a genuine reply ("where are we", meant for a real
        pending task) landed on a stale alert instead because it happened
        to be the most recently posted message -- resuming it flips it to
        PENDING and dispatches it through CustomHandler, which fails with
        "Missing 'command' in task config" since it was never meant to run.
        Skip notification-only tasks here even when they're most recent.
        """
        candidates = sorted(self._pending.items(), key=lambda kv: kv[0], reverse=True)
        for msg_id, (task_id, _choices) in candidates:
            if self._is_notification_only(task_id):
                continue
            self._resolve_pending_by_task(task_id)
            self.handle_response(task_id, message.content.strip())
            await message.add_reaction("✅")
            return
        await message.reply("No pending HITL task right now.", mention_author=False)

    def _is_notification_only(self, task_id: str) -> bool:
        """True for tasks posted to Discord purely as notifications -- Quality
        Monitor alerts, or infra-failure questions nobody can "reply" to fix
        (see app.scheduler.models.is_infra_failure_question) -- that must
        never consume a real reply or be resumed via one.

        Found live 2026-09-23: infra-failure tasks (coding-agent backend
        unreachable) weren't covered by this check, only QM alerts were --
        one could still have silently eaten a genuine reply if it happened
        to be the most recently posted message."""
        if self._scheduler is None:
            return False
        task = self._scheduler.queue.get(task_id)
        if task is None:
            return False
        from app.scheduler.models import is_infra_failure_question
        return (
            task.config.get("source") == "quality_monitor"
            or is_infra_failure_question(task.pending_question)
        )

    def _resolve_pending_by_task(self, task_id: str) -> None:
        self._pending = {k: v for k, v in self._pending.items() if v[0] != task_id}


# ---------------------------------------------------------------------------
# Lazy discord.ui classes — only constructed when discord.py is available
# ---------------------------------------------------------------------------

class _HITLView:
    def __new__(cls, task_id: str, choices: List[str], adapter: DiscordHITLAdapter):
        try:
            import discord  # type: ignore

            class _View(discord.ui.View):
                def __init__(self):
                    super().__init__(timeout=None)
                    for choice in choices[:5]:
                        self.add_item(_HITLButton(task_id=task_id, choice=choice, adapter=adapter))

            return _View()
        except Exception:
            return None  # discord.py not available — send without view


class _HITLButton:
    def __new__(cls, task_id: str, choice: str, adapter: DiscordHITLAdapter):
        import discord  # type: ignore

        cid = f"hitl:{task_id[:60]}:{choice[:30]}"

        class _Button(discord.ui.Button):
            def __init__(self):
                style = (
                    discord.ButtonStyle.success if choice.lower() in ("approve", "accept", "yes")
                    else discord.ButtonStyle.danger if choice.lower() in ("reject", "no", "deny")
                    else discord.ButtonStyle.primary
                )
                # Discord rejects the whole message if any button label exceeds
                # 80 chars -- found live 2026-09-27 (400 Invalid Form Body) on
                # a PM-interview question with a ~110-char option. The full
                # text still reaches the user via the embed's "Options" field
                # above; only the button's own label is shortened.
                label = choice if len(choice) <= 80 else choice[:79] + "…"
                super().__init__(label=label, style=style, custom_id=cid)
                self._adapter = adapter
                self._task_id = task_id
                self._choice = choice

            async def callback(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                await self._adapter.handle_button_click(self._task_id, self._choice)
                await interaction.followup.send(
                    f"Replied **{self._choice}** to task `{self._task_id}`.",
                    ephemeral=True,
                )

        return _Button()
