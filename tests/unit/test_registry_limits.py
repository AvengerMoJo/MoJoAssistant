"""API resources take their real context/output limits from the model registry, not the written numbers."""
import unittest
from types import SimpleNamespace

from app.scheduler.model_registry import ModelRegistryCache, ModelSpec
from app.scheduler.resource_pool import ResourceManager


def _registry(entries):
    reg = ModelRegistryCache.__new__(ModelRegistryCache)
    reg._ttl_hours, reg._loaded_at, reg._index = 24, 0.0, entries
    return reg


def _res(**kw):
    base = dict(id="r", type="api", provider="zai", model="glm-5.3-flash", context_limit=128000,
                output_limit=8192, input_limit=None, limits_source="auto")
    base.update(kw)
    return SimpleNamespace(**base)


def _rm(resources, cap=None):
    rm = ResourceManager.__new__(ResourceManager)
    rm._resources = {r.id: r for r in resources}
    rm._loaded_config = {"registry_output_cap": cap} if cap else {}
    rm._log = lambda *a, **k: None
    return rm


class RegistryLimitsTest(unittest.TestCase):
    def setUp(self):
        import app.scheduler.resource_pool as rp
        self.rp, self._orig = rp, rp.get_registry
        rp.get_registry = lambda: _registry({"z-ai/glm-5.3-flash": ModelSpec(1048576, None, 943717, "openrouter")})

    def tearDown(self):
        self.rp.get_registry = self._orig

    def test_api_resource_takes_registry_limits_capped(self):
        r = _res()
        self.assertEqual(_rm([r]).apply_registry_limits(), ["r"])
        self.assertEqual((r.context_limit, r.output_limit, r.limits_source), (1048576, 65536, "registry"))

    def test_config_pinned_and_local_untouched(self):
        pinned, local = _res(id="p", limits_source="config"), _res(id="l", type="local")
        _rm([pinned, local]).apply_registry_limits()
        self.assertEqual((pinned.context_limit, pinned.output_limit), (128000, 8192))
        self.assertEqual((local.context_limit, local.output_limit), (128000, 8192))

    def test_unknown_model_keeps_written_limits(self):
        r = _res(model="no-such-model")
        self.assertEqual(_rm([r]).apply_registry_limits(), [])
        self.assertEqual((r.context_limit, r.output_limit), (128000, 8192))

    def test_ambiguous_bare_name_is_not_guessed(self):
        reg = _registry({"a/x": ModelSpec(1000, None, 100, "t"), "b/x": ModelSpec(2000, None, 100, "t")})
        self.assertIsNone(reg.lookup("x"))


if __name__ == "__main__":
    unittest.main()


class DreamingBudgetReachesProviderTest(unittest.TestCase):
    def test_payload_uses_budget_above_client_default_cap(self):
        from app.llm.unified_client import UnifiedLLMClient
        p = UnifiedLLMClient._build_payload([{"role": "user", "content": "x"}], "m", 32000, "openai",
                                            max_tokens_cap=32000)
        self.assertEqual(p["max_tokens"], 32000)
        p = UnifiedLLMClient._build_payload([{"role": "user", "content": "x"}], "m", 32000, "openai")
        self.assertEqual(p["max_tokens"], 16000)  # the default cap is what dreaming must override


class DreamingResourcePinTest(unittest.TestCase):
    def _run(self, rm):
        import asyncio
        from app.llm.resource_pool_interface import ResourcePoolLLMInterface, DreamingLLMError
        llm = ResourcePoolLLMInterface(rm, max_tokens=1000, resource_id="pinned")
        with self.assertRaises(DreamingLLMError) as cm:
            asyncio.run(llm._generate("hello"))
        return str(cm.exception)

    def test_unavailable_pinned_resource_fails_without_fallback(self):
        rm = SimpleNamespace(_resources={}, acquire_by_id=lambda rid: None,
                             acquire=lambda **k: self.fail("must not fall back to the pool"))
        self.assertIn("no other resource was tried", self._run(rm))

    def test_too_small_pinned_resource_fails(self):
        small = SimpleNamespace(id="pinned", type="api", provider="p", traits={}, context_limit=10, output_limit=10)
        rm = SimpleNamespace(_resources={"pinned": small}, acquire_by_id=lambda rid: small)
        self.assertIn("too small", self._run(rm))
