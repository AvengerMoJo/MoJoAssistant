"""A role with dispatch_allowed_roles may dispatch only to those roles; no field means unrestricted."""
import unittest
from unittest.mock import MagicMock, patch

from app.scheduler.capability_registry import CapabilityRegistry
from app.scheduler.exec_context import cv_role_id

GOAL = (
    "Add a page. Done when: the page exists. Out of scope: other pages. "
    "Verify by: the page loads."
)


class DispatchAllowedRolesTest(unittest.IsolatedAsyncioTestCase):
    def _reg(self):
        reg = CapabilityRegistry.__new__(CapabilityRegistry)
        reg._scheduler = MagicMock()
        reg._scheduler.add_task.return_value = False  # stop right after the guard: nothing to wait for
        reg.set_task_context("t1", dispatch_depth=0)
        return reg

    async def _dispatch(self, caller_role, target):
        reg = self._reg()
        token = cv_role_id.set("cecilia")  # after set_task_context, which resets the role
        try:
            rm = MagicMock()
            rm.return_value.get.return_value = caller_role
            with patch("app.roles.role_manager.RoleManager", rm):
                return await reg._dispatch_subtask({"role_id": target, "goal": GOAL})
        finally:
            cv_role_id.reset(token)

    async def test_other_target_is_refused(self):
        result = await self._dispatch({"dispatch_allowed_roles": ["paul"]}, "popo")
        self.assertFalse(result["success"])
        self.assertIn("may only dispatch to ['paul']", result["error"])

    async def test_listed_target_passes_the_guard(self):
        result = await self._dispatch({"dispatch_allowed_roles": ["paul"]}, "paul")
        self.assertNotIn("may only dispatch", result.get("error", ""))

    async def test_no_field_is_unrestricted(self):
        result = await self._dispatch({}, "popo")
        self.assertNotIn("may only dispatch", result.get("error", ""))


if __name__ == "__main__":
    unittest.main()
