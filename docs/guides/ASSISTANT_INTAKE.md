# Assistant intake: request, plan, approve, execute

The owner's front-desk assistant (Anna, in the Telegram owner hub) brainstorms, answers and keeps notes. She never
carries out work and cannot create tasks. When the owner asks for something to be done she files a **request**.

```
Brainstorm -> file_request -> Gate -> Plan (planner) -> Owner approves -> Execute (steps) -> Report
```

## Who may do what

| Stage | Who | Enforced by |
|---|---|---|
| File a request | Anna, owner chat only | `RoleChatSession._file_request` (member chats cannot) |
| Screen | code | `intake.screen`: secrets, injection phrasing, size, open-request limit, pause switch, risk level, untrusted flag |
| Plan | the planner role (`planner_role`, default paul) | task with `permission_ceiling: L0` and `planning_only`; plan submitted with `submit_plan` and validated at once |
| Approve | the owner, from their own Telegram chat | hub commands and buttons, decided in code before any text reaches an assistant |
| Execute | the roles in `executable_roles` | each step is a task carrying `permission_ceiling` = the step's level |

## Levels

L0 read-only (an explicit allowlist) - L1 drafts and own notes - L2 code, config, scheduled jobs (one approval) -
L3 shell, credentials, spend, outward-facing or irreversible (approval, then the exact action is shown and a second yes is needed).
A step's level is the higher of what the planner declared and what `intake.estimate_level` finds in its text.
A plan from untrusted content (web page, document, another person) always needs the owner, whatever its level.

## Permission ceiling

`SecurityGate.set_ceiling` binds the approved level to the task. Tools above it are `HARD_STOP` with `rule_source: ceiling`.
`dispatch_subtask` and `scheduler_add_task` copy the parent's ceiling to the task they create, so a step cannot escape it.
Coding-agent executors (OpenCode) do not pass through `SecurityGate`; they are limited by the owner's approval of the plan.

## Telegram

`/approve`, `/confirm`, `/reject`, `/requests`, `/plan <id>`, `/intake` (digest), `/intake pause|resume` (kill switch).
Typing `approve`, `confirm` or `reject` alone works when exactly one request is waiting. Plans and L3 confirmations also come with buttons.

## Config

`config/intake.json` holds the defaults; override per owner in `~/.memory/config/intake.json`. The planning tiers are
`["free_api", "free"]` (subscriptions and local models) with `spend_cap_usd: 0`; naming `paid` without a cap is a config error.
`planning.tools` must be a subset of the L0 allowlist. Records: `~/.memory/intake/requests/<id>.json`, ledger `~/.memory/intake/ledger.jsonl`.

## Consults

`consult_role(role_id, question)`: the other assistant answers read-only (`InteractionMode.CONSULT`), up to 6 turns, and the
transcript is saved under both roles' `consults/`. A decision whose text rates L2 or above is marked `needs_owner`.
The next owner one-on-one with the asking assistant lists the unreviewed consults once.
