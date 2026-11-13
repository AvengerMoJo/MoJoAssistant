"""Prompt profiles: how to ask a given kind of connection for a given kind of task.

A task says what it needs back (a task class such as "memory.dreaming.chunk", optionally a JSON schema).
A connection is described by traits (type, provider, and whatever the resource config lists under
"traits": thinking, structured_output ...). A profile matches on both and sets request details:

  response_format  "schema": send the task's JSON schema as a constrained response_format
  extra_payload    request fields added as they are (a provider's reasoning switch ...)
  prompt_suffix    text appended to the prompt
  exclude          reason string: the resource is not offered for this task class
  max_input_chars  most conversation text one call should carry to this connection; long sessions are
                   split into several tasks of at most this size (measured per connection, e.g. a
                   reasoning model that finishes 6,000 characters but not 24,000)

Layers (later wins): config/prompt_profiles.json, then ~/.memory/config/prompt_profiles.json. Every
matching profile applies, least specific first; a more specific one overrides keys of a less specific
one, and null clears a key. A malformed profile file is an error, never ignored.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from app.config.config_loader import load_layered_json_config

CONFIG_NAME = "config/prompt_profiles.json"
SET_KEYS = {"response_format", "extra_payload", "prompt_suffix", "exclude", "max_input_chars"}
RESERVED_MATCH = {"task_class"}


def _validate(profiles: Any) -> List[Dict[str, Any]]:
    if not isinstance(profiles, list):
        raise ValueError(f"{CONFIG_NAME}: 'profiles' must be a list")
    seen = set()
    for i, p in enumerate(profiles):
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not isinstance(p.get("match"), dict) \
                or not isinstance(p.get("set"), dict):
            raise ValueError(f"{CONFIG_NAME}: profile {i} needs string 'id', object 'match' and object 'set'")
        if p["id"] in seen:
            raise ValueError(f"{CONFIG_NAME}: duplicate profile id {p['id']!r}")
        seen.add(p["id"])
        unknown = set(p["set"]) - SET_KEYS
        if unknown:
            raise ValueError(f"{CONFIG_NAME}: profile {p['id']!r} sets unknown keys {sorted(unknown)}; allowed {sorted(SET_KEYS)}")
        if p["set"].get("response_format") not in (None, "schema"):
            raise ValueError(f"{CONFIG_NAME}: profile {p['id']!r} response_format must be 'schema' or null")
        mic = p["set"].get("max_input_chars")
        if mic is not None and (isinstance(mic, bool) or not isinstance(mic, int) or mic <= 0):
            raise ValueError(f"{CONFIG_NAME}: profile {p['id']!r} max_input_chars must be a positive whole number or null")
        if not isinstance(p["set"].get("extra_payload") or {}, dict):
            raise ValueError(f"{CONFIG_NAME}: profile {p['id']!r} extra_payload must be an object")
    return profiles


def load_profiles() -> List[Dict[str, Any]]:
    """Layered profile list. Profiles in the runtime layer replace a default profile with the same id."""
    data = load_layered_json_config(CONFIG_NAME) or {}
    return _validate(data.get("profiles", []))


def resource_traits(resource) -> Dict[str, str]:
    """What a profile can match on for this resource."""
    traits = {"resource_id": resource.id, "type": resource.type, "provider": resource.provider}
    traits.update({k: str(v) for k, v in (getattr(resource, "traits", None) or {}).items()})
    return traits


def _task_matches(pattern: str, task_class: Optional[str]) -> bool:
    if pattern == "*":
        return True
    if not task_class:
        return False
    if pattern.endswith(".*"):
        return task_class == pattern[:-2] or task_class.startswith(pattern[:-1])
    return task_class == pattern


def _matches(profile: Dict[str, Any], traits: Dict[str, str], task_class: Optional[str]) -> bool:
    for key, want in profile["match"].items():
        if key == "task_class":
            if not _task_matches(str(want), task_class):
                return False
        elif traits.get(key) != str(want):
            return False
    return True


@dataclass
class CallProfile:
    response_format: Optional[str] = None
    extra_payload: Dict[str, Any] = field(default_factory=dict)
    prompt_suffix: Optional[str] = None
    exclude: Optional[str] = None
    max_input_chars: Optional[int] = None
    applied: List[str] = field(default_factory=list)  # profile ids, least specific first

    def request_fields(self, schema: Optional[Dict[str, Any]], schema_name: str = "reply") -> Dict[str, Any]:
        """The extra request fields for one call. A "schema" response_format is only sent when the task
        supplied a schema."""
        fields = dict(self.extra_payload)
        if self.response_format == "schema" and schema is not None:
            fields["response_format"] = {"type": "json_schema",
                                         "json_schema": {"name": schema_name, "strict": True, "schema": schema}}
        return fields


def resolve_call_profile(resource, task_class: Optional[str],
                         profiles: Optional[List[Dict[str, Any]]] = None) -> CallProfile:
    profiles = load_profiles() if profiles is None else profiles
    traits = resource_traits(resource)
    hits = [p for p in profiles if _matches(p, traits, task_class)]
    hits.sort(key=lambda p: len(p["match"]))  # stable: file order breaks ties
    out = CallProfile()
    for p in hits:
        for key, value in p["set"].items():
            if key == "extra_payload":
                out.extra_payload = {**out.extra_payload, **(value or {})} if value else {}
            else:
                setattr(out, key, value)
        out.applied.append(p["id"])
    return out


def excluded_for(resources: Iterable, task_class: Optional[str],
                 profiles: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
    """resource id -> reason, for every resource a profile keeps out of this task class."""
    profiles = load_profiles() if profiles is None else profiles
    result = {}
    for r in resources:
        reason = resolve_call_profile(r, task_class, profiles).exclude
        if reason:
            result[r.id] = reason
    return result
