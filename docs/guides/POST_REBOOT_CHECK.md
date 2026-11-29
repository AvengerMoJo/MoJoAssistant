# Post-reboot check

After a reboot, run:

    venv/bin/python scripts/post_reboot_check.py          # table; exit 1 if anything fails
    venv/bin/python scripts/post_reboot_check.py --json   # machine-readable
    venv/bin/python scripts/post_reboot_check.py --only LM   # a subset by name

It only reads and reports. It never starts or restarts anything.

**Checklist** (data, not code): `~/.memory/config/reboot_checklist.json`. Add a check by adding an
entry. Types: `systemd_user`, `systemd_system`, `http` (with `expect` status codes, optional `json`
body and `headers`), `tcp`, `mount`, `docker`, `failed_units` (with `ignore`), `scheduler`. A `note`
on a check is printed next to a failure as the first thing to look at.

**At boot:** the user unit `post-reboot-check.service` waits 4 minutes (so slow services settle),
runs the check, logs to the journal (`journalctl --user -u post-reboot-check`) and writes the latest
result to `~/.memory/state/post_reboot_check.json`.

**Known traps it covers:** LM Studio bound to loopback while clients use the tailnet address; a
NAS automount that is registered but not mounted; an MCP endpoint that answers its dashboard but
returns 503 on `/mcp`.

## Failure notification

When any check fails the script pushes the failure list to the enabled `ntfy` adapter in `~/.memory/config/notifications_config.json` (endpoint and token variable come from that file). Exit 1 = checks failed and notified; exit 2 = checks failed and the notification itself failed. Use `--no-notify` to suppress.
