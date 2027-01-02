# LM Studio administration (lm_* tools)

Lets the system-admin assistant (Ahman) read and update LM Studio's inference engines on a host, with a check after every change.
Code: `app/scheduler/lmstudio_admin.py`. Config: `config/lmstudio_admin.json`, override `~/.memory/config/lmstudio_admin.json`
(hosts, transport `local` or `ssh`, `api_base`, `key_var` env name for the api key, `smoke.model_key`).

| Tool | Danger | What it does |
|---|---|---|
| `lm_status` | low | version, server, loaded models, engines, hardware survey |
| `lm_check_updates` | low | installed vs newest engine builds |
| `lm_engine_plan` | low | what is selected and which newer build would be selected |
| `lm_smoke_test` | medium | load the small smoke model on the selected engine, one chat, one tool call, unload |
| `lm_engine_apply` | high | install the newest build of the selected engine family only, select it, smoke test; restore the previous selection if the test fails |
| `lm_engine_rollback` | high | reselect the engine recorded before the last apply and smoke test |

Rules: only a fixed list of `lms` subcommands can run (no model download, engine removal or server start/stop); every call is appended to
`~/.memory/lmstudio_admin/ledger.jsonl`; a missing key or smoke model is an error, not a skipped check. Loaded models keep running on the
engine they started with; reload them to use the new one. Apply and rollback are high danger, so they need an L3 plan approval.

Adding a host is a config change only. Validated 2027-01-02 on `local` (Vulkan 2.65.0 to 2.91.0) and `evo-x3` over ssh (2.86.1 to 2.91.0).
