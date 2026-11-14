# Dreaming input limits, live model limits and prompt profiles

How dreaming (memory consolidation) is kept inside what each model connection can actually do,
and how to tell the resource manager how to ask a particular connection for a particular task.

Config follows the usual layers: `config/*.json` is the shipped default, `~/.memory/config/*.json`
is yours and wins. Edit only the second.

## 1. Live model limits

An API resource's context and output limits come from the public model registry (LiteLLM and
OpenRouter), not from the numbers written in `resource_pool.json`. The registry is read at start,
on tick 2 and then daily. A resource keeps its written numbers when it sets
`"limits_source": "config"`. Local servers keep the loaded context they report.

The registry only adjusts limits; if both registry fetches fail the last good copy is kept.

## 2. Output budget

`dreaming.max_output_tokens` (default 16000) is the budget for one call and is passed to the client
as its cap, so it is no longer clamped to the client's own 16000 sanity limit.
`dreaming.min_output_tokens` hides a resource that cannot emit that many tokens.

A thinking model can spend the whole budget on reasoning and return nothing. That is reported as
an error that names `finish_reason=length` and the reasoning tokens used. It is never retried
on another model silently.

## 3. Input size

A session longer than `dreaming.max_input_chars` (default 24000) becomes several dreaming tasks
(`<id>`, `<id>_p2`, ...) cut on line boundaries. If `dreaming.resource_id` is set, the smaller of that
value and the pinned resource's profile `max_input_chars` is used.

## 4. Pinning dreaming to one resource

```json
"dreaming": { "resource_id": "lmstudio_ornith_15" }
```

Dreaming runs on that resource only. If it is missing, disabled, busy past the queue wait, excluded
by a profile, or too small for the prompt, the run fails with the reason. No other resource is tried.
Remove the pin to let the pool choose (data-scope rules still apply).

## 5. Prompt profiles

A task says what it needs (a task class such as `memory.dreaming.chunk`, optionally a JSON schema).
A connection is described by traits: `resource_id`, `type`, `provider`, and anything under
`"traits"` in its `resource_pool.json` entry (for example `"thinking": "always"`,
`"structured_output": "json_schema"`). A profile matches on both:

```json
{ "profiles": [ {
    "id": "ornith-small-dreaming-slices",
    "match": { "resource_id": "lmstudio_ornith_15", "task_class": "memory.dreaming.*" },
    "set":   { "max_input_chars": 6000 }
} ] }
```

`set` keys: `response_format` (`"schema"` sends the task's JSON schema as a constrained
response_format), `extra_payload` (extra request fields), `prompt_suffix`, `exclude` (a reason; the
resource is not offered for this task class), `max_input_chars`.

Rules: every matching profile applies, least specific first; a more specific one overrides keys,
`null` clears a key. A profile in `~/.memory/config/prompt_profiles.json` replaces a shipped profile
with the same `id`. A malformed file is an error, never ignored. `task_class` accepts `*` and
`prefix.*`. The log says which profiles a call used.

Shipped defaults: dreaming skips resources with `thinking: always`; resources with
`structured_output: json_schema` get the schema-constrained reply.

Choosing `max_input_chars`: it is measured, not guessed. A reasoning model that finishes
6,000 characters may not finish 24,000. Start low, raise it while parse failures stay at zero.

## 6. Chunker contract

The chunker numbers the input lines; the model returns `start_line`/`end_line` per chunk and the
code cuts the original text. The model never copies the conversation, so a long reply can no longer
break the JSON. Invalid, overlapping or out-of-range ranges fail loudly.

## 7. Failures and stalls

* A failed dreaming task is not retried at once; it stays failed with its error in the run ledger
  (`~/.memory/runs/`) and the failure notification. Re-queue it by hand after looking.
* If the scheduler's event loop is blocked for more than 5 seconds, the log names the tasks that
  were running, and `~/.memory/state/loop_stalls.jsonl` gets one line: time, seconds blocked,
  running tasks and the stack where the loop thread was stuck.
* Knowledge-base indexing after dreaming runs on a worker thread (embedding 33 clusters used to
  block the loop for 80 s).

## 8. Checking it live

Queue a small dreaming task through the running service and read the run ledger
(`scripts/scheduler_e2e_probe.py` has the client). Unit tests did not catch the blocking and
limit problems; real scheduled runs did.
