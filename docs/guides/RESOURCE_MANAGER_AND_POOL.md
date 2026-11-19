# Resource Manager and the built-in pool: which one to trust

Two catalogs of LLM resources can exist on one machine.

| Layer | What it is | Use it for |
|---|---|---|
| **Built-in pool** | `~/.memory/config/resource_pool.json` + `ResourceManager`. MCP: `config(action="resource_status")`. | What the scheduler routes with **today**. |
| **Resource Manager** | The standalone `ai-credential-manager` service: vault catalog, live probes, OAuth leases. MCP `list_resources` / `acquire_resource`, REST `GET /api/v1/resources` (discover scope). | The **catalog of record** when it is running. |

Until Phase 2 is finished the pool is a mirror/cache of the service catalog, and the two can drift
(`scripts/credential_engine_import.py` syncs them). Resources with `credential_engine: true` already
fetch their keys from the service.

## Start here

1. **Service installed and healthy** (bootstrap file `~/.memory/config/ai_credential_manager_client.json`
   present and `GET /health` answers): ask the credential manager first (`list_resources` on its MCP, or the
   REST call). Use `resource_status` to see what the scheduler will actually pick.
2. **Service not installed:** `resource_status` is the whole picture. Nothing changes for you.
3. **Configured but down:** `resource_status` warns that it is showing a pool-only view and that keys for
   `credential_engine` resources may fail.

## What `resource_status` adds when the service is configured

- `resource_manager`: `available`, `service_url`, `mcp_endpoint`, `how_to_list`, and one sentence for agents.
  If the service is unreachable it holds a `warning` instead (also copied into `warnings`).
- `pool_label`: names the list as the local pool mirror.

The hint contains addresses only. It never includes keys or the client secret. Without the bootstrap file
the response is unchanged.
