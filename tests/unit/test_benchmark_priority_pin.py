"""The daily AutoTuner must not rewrite a `priority` the owner pinned in resource_pool.json."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from app.scheduler import benchmark_store as bs  # noqa: E402


def _stat(rid: str, score: float) -> bs.ResourceStats:
    return bs.ResourceStats(resource_id=rid, model=rid, n_runs=10, success_rate=1.0,
                            median_iterations=5, median_duration_s=10.0, judge_win_rate=None,
                            composite_score=score)


class TestPriorityPin(unittest.TestCase):
    def _store(self) -> bs.BenchmarkStore:
        return bs.BenchmarkStore()

    def _suggest(self, pinned: set):
        store = self._store()
        stats = [_stat("minimax_m3", 0.9), _stat("glm_5_2", 0.5)]  # minimax ranks first, glm second
        with mock.patch.object(store, "analyze", return_value=stats), \
                mock.patch.object(bs, "_get_current_priorities", return_value={"minimax_m3": 17, "glm_5_2": 9}), \
                mock.patch.object(bs, "_get_pinned_priority_ids", return_value=pinned):
            return store.suggest_priority_updates()

    def test_unpinned_resources_are_retuned_from_benchmark_rank(self):
        self.assertEqual(self._suggest(set()), {"minimax_m3": 2, "glm_5_2": 4})

    def test_pinned_resource_is_left_alone(self):
        self.assertEqual(self._suggest({"glm_5_2"}), {"minimax_m3": 2})

    def test_all_pinned_means_no_updates(self):
        self.assertEqual(self._suggest({"glm_5_2", "minimax_m3"}), {})


class TestPinnedIdsFromPool(unittest.TestCase):
    def test_config_flag_reaches_the_resource(self):
        from app.scheduler.resource_pool import LLMResource
        self.assertFalse(LLMResource.__dataclass_fields__["priority_pinned"].default)


if __name__ == "__main__":
    unittest.main()
