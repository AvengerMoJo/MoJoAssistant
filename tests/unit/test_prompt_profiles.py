import asyncio
import unittest
from types import SimpleNamespace

from app.llm.resource_pool_interface import DreamingLLMError, ResourcePoolLLMInterface
from app.llm.unified_client import UnifiedLLMClient
from app.scheduler import prompt_profiles as pp

PROFILES = [
    {"id": "skip-thinkers", "match": {"task_class": "memory.dreaming.*", "thinking": "always"},
     "set": {"exclude": "always reasons"}},
    {"id": "schema", "match": {"task_class": "memory.dreaming.*", "structured_output": "json_schema"},
     "set": {"response_format": "schema"}},
    {"id": "base-suffix", "match": {"task_class": "*"}, "set": {"prompt_suffix": "Be brief."}},
    {"id": "one-resource", "match": {"resource_id": "r_special", "task_class": "memory.dreaming.*"},
     "set": {"prompt_suffix": None, "extra_payload": {"seed": 7}}},
]


def res(rid="r", **traits):
    return SimpleNamespace(id=rid, type="api", provider="p", traits=traits)


class ResolveTest(unittest.TestCase):
    def test_task_class_patterns(self):
        for pattern, task, want in [("memory.dreaming.*", "memory.dreaming", True),
                                    ("memory.dreaming.*", "memory.dreaming.chunk", True),
                                    ("memory.dreaming.*", "memory.dreamingX", False),
                                    ("agentic", "agentic", True), ("agentic", None, False), ("*", None, True)]:
            self.assertEqual(pp._task_matches(pattern, task), want, (pattern, task))

    def test_trait_match_and_exclusion(self):
        self.assertEqual(pp.excluded_for([res("a", thinking="always"), res("b", thinking="none")],
                                         "memory.dreaming.chunk", PROFILES), {"a": "always reasons"})
        self.assertEqual(pp.excluded_for([res("a", thinking="always")], "agentic", PROFILES), {})

    def test_schema_only_sent_when_task_gives_one(self):
        prof = pp.resolve_call_profile(res(structured_output="json_schema"), "memory.dreaming.chunk", PROFILES)
        self.assertEqual(prof.request_fields(None), {})
        fields = prof.request_fields({"type": "object"}, "chunk")
        self.assertEqual(fields["response_format"]["json_schema"], {"name": "chunk", "strict": True, "schema": {"type": "object"}})

    def test_more_specific_profile_overrides_and_null_clears(self):
        base = pp.resolve_call_profile(res("other"), "memory.dreaming.chunk", PROFILES)
        special = pp.resolve_call_profile(res("r_special"), "memory.dreaming.chunk", PROFILES)
        self.assertEqual(base.prompt_suffix, "Be brief.")
        self.assertIsNone(special.prompt_suffix)
        self.assertEqual(special.extra_payload, {"seed": 7})
        self.assertEqual(special.applied, ["base-suffix", "one-resource"])

    def test_bad_profiles_fail_loudly(self):
        for bad in ([{"id": "x", "match": {}, "set": {"nope": 1}}], [{"id": "x", "match": {}}],
                    [{"id": "x", "match": {}, "set": {"response_format": "json"}}],
                    [{"id": "x", "match": {}, "set": {}}, {"id": "x", "match": {}, "set": {}}], "not a list"):
            with self.assertRaises(ValueError):
                pp._validate(bad)

    def test_shipped_default_profiles_load(self):
        self.assertTrue({"dreaming-skips-always-thinking", "schema-constrained-json"} <= {p["id"] for p in pp.load_profiles()})


class ClientFieldsTest(unittest.TestCase):
    def test_extra_payload_added_but_core_fields_protected(self):
        p = UnifiedLLMClient._build_payload([{"role": "user", "content": "x"}], "m", 100, "openai",
                                            extra_payload={"response_format": {"type": "json_object"}})
        self.assertEqual(p["response_format"], {"type": "json_object"})
        with self.assertRaises(ValueError):
            UnifiedLLMClient._build_payload([], "m", 100, "openai", extra_payload={"max_tokens": 1})


class InterfaceExclusionTest(unittest.TestCase):
    def test_excluded_pinned_resource_fails_and_pool_pick_skips_excluded(self):
        thinker = SimpleNamespace(id="t", type="api", provider="p", traits={"thinking": "always"},
                                  context_limit=10 ** 6, output_limit=10 ** 5)
        seen = {}
        rm = SimpleNamespace(_resources={"t": thinker},
                             acquire_by_id=lambda rid: thinker,
                             acquire=lambda **k: seen.update(k) or None)
        pinned = ResourcePoolLLMInterface(rm, max_tokens=100, resource_id="t")
        with self.assertRaisesRegex(DreamingLLMError, "excluded for memory.dreaming"):
            asyncio.run(pinned._generate("hi"))
        free = ResourcePoolLLMInterface(rm, max_tokens=100)
        with self.assertRaises(DreamingLLMError):
            asyncio.run(free._generate("hi"))
        self.assertEqual(seen["exclude_ids"], {"t"})


if __name__ == "__main__":
    unittest.main()


class MaxInputCharsTest(unittest.TestCase):
    def test_resolved_per_connection_and_validated(self):
        profiles = [{"id": "small", "match": {"resource_id": "slow", "task_class": "memory.dreaming.*"},
                     "set": {"max_input_chars": 6000}}]
        self.assertEqual(pp.resolve_call_profile(res("slow"), "memory.dreaming.chunk", profiles).max_input_chars, 6000)
        self.assertIsNone(pp.resolve_call_profile(res("fast"), "memory.dreaming.chunk", profiles).max_input_chars)
        for bad in (0, -5, "6000", True, 1.5):
            with self.assertRaises(ValueError):
                pp._validate([{"id": "x", "match": {}, "set": {"max_input_chars": bad}}])
