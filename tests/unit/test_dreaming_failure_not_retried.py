"""A failed dreaming run stays FAILED for the owner to look at; it is not put straight back in the queue."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from app.scheduler.core import Scheduler
from app.scheduler.models import Task, TaskType, TaskPriority, TaskResult, TaskStatus


class TestDreamingFailureNotRetried(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.s = Scheduler(storage_path=str(Path(self._tmp.name) / "tasks.json"), tick_interval=60)
        self.s._broadcast = AsyncMock()

    async def asyncTearDown(self):
        self._tmp.cleanup()

    async def _fail(self, task_type):
        task = Task(id="t1", type=task_type, priority=TaskPriority.MEDIUM, status=TaskStatus.RUNNING,
                    config={}, created_by="test")
        self.s.queue.add(task)
        self.s.executor.execute = AsyncMock(return_value=TaskResult(success=False, error_message="boom"))
        await self.s._execute_task(task)
        return self.s.queue.get("t1")

    async def test_dreaming_failure_is_final_and_recorded(self):
        stored = await self._fail(TaskType.DREAMING)
        self.assertEqual(stored.status, TaskStatus.FAILED)
        self.assertEqual(stored.retry_count, 0)
        self.assertIn("boom", stored.result.error_message)

    async def test_other_task_types_still_retry(self):
        stored = await self._fail(TaskType.INTERNAL_ASSIGNMENT)
        self.assertEqual(stored.status, TaskStatus.PENDING)
        self.assertEqual(stored.retry_count, 1)


if __name__ == "__main__":
    unittest.main()
