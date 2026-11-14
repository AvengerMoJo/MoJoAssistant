"""The scheduler must name event-loop stalls (it cannot report one while it is stalled)."""
import asyncio
import time
import unittest
from unittest.mock import MagicMock, patch

from app.scheduler.core import Scheduler


class TestLoopLagMonitor(unittest.TestCase):
    def _sched(self):
        s = Scheduler.__new__(Scheduler)
        s._log = MagicMock()
        s._running_tasks = set()
        s._record_stall = MagicMock()
        return s

    def test_blocking_call_is_reported_with_running_task_names(self):
        s = self._sched()

        async def run():
            async def blocker():
                time.sleep(0.6)  # the bug being detected: a sync call on the loop
            m = asyncio.create_task(s._loop_lag_monitor(interval=0.05, warn_after=0.3))
            await asyncio.sleep(0.12)  # let the monitor take its first readings
            t = asyncio.create_task(blocker(), name="task-dreaming_x")
            s._running_tasks.add(t)
            await t
            await asyncio.sleep(0.15)
            m.cancel()
        asyncio.run(run())
        msgs = [c.args[0] for c in s._log.call_args_list]
        self.assertTrue(any("Event loop stalled" in m and "task-dreaming_x" in m for m in msgs), msgs)

    def test_stall_is_recorded_with_where_the_loop_thread_was_stuck(self):
        s = self._sched()

        async def run():
            async def blocker():
                time.sleep(0.9)
            m = asyncio.create_task(s._loop_lag_monitor(interval=0.05, warn_after=0.3))
            await asyncio.sleep(0.12)
            await asyncio.create_task(blocker())
            await asyncio.sleep(0.15)
            m.cancel()
        asyncio.run(run())
        lag, running, stack = s._record_stall.call_args.args
        self.assertGreater(lag, 0.3)
        self.assertTrue(any("blocker" in ln for ln in stack), stack)

    def test_record_stall_appends_a_json_line(self):
        import json, tempfile
        from pathlib import Path
        s = Scheduler.__new__(Scheduler)
        s._log = MagicMock()
        with tempfile.TemporaryDirectory() as d:
            with patch("app.config.paths.get_memory_subpath", lambda *p: str(Path(d).joinpath(*p))):
                s._record_stall(80.94, ["task-x"], ["  File a.py\n"])
            row = json.loads((Path(d) / "state" / "loop_stalls.jsonl").read_text())
        self.assertEqual((row["lag_s"], row["running"], row["stack"]), (80.9, ["task-x"], ["  File a.py"]))

    def test_healthy_loop_is_silent(self):
        s = self._sched()

        async def run():
            m = asyncio.create_task(s._loop_lag_monitor(interval=0.05, warn_after=0.3))
            await asyncio.sleep(0.5)
            m.cancel()
        asyncio.run(run())
        s._log.assert_not_called()


if __name__ == "__main__":
    unittest.main()
