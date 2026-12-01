# Runtime configuration

The runtime can be configured through `.env` or command-line flags.

## Environment variables

```env
ODOO_URL=https://odoo.example.com
API_KEY=your-runtime-api-key
# Optional: select this Odoo database before runtime API calls.
ODOO_DATABASE=production
RUNTIME_NAME=agent-worker-01
POLL_INTERVAL=10
MAX_CONCURRENT=3
```

## CLI flags

```bash
python3 daemon.py \
  --odoo-url https://odoo.example.com \
  --api-key your-runtime-api-key \
  --odoo-database production \
  --name agent-worker-01 \
  --poll-interval 10
```

## Multi-database Odoo

`ODOO_DATABASE` (or `--odoo-database`) is optional. Configure it only when the
Odoo server hosts more than one database and the runtime must use a specific
one. Leaving it unset or blank preserves the existing single-database behavior.

Before making runtime API calls, the runtime selects the configured database by
requesting `/web/login?db=<URL-encoded database>` and following redirects. The
resulting session cookie is retained and used for subsequent runtime API calls.

This is supported multi-database behavior. A release may claim it is E2E-proven
only after it passes the real multi-database scenario in the release checklist.

Keep the Odoo URL free of credentials and API keys. Set `API_KEY` through the
environment variable or `--api-key` flag; never put API keys in a URL.

## Poll interval

Start with `10` seconds. Lower values feel more responsive but increase traffic. Higher values reduce traffic but make queues feel slower.

The heartbeat payload reports `poll_interval` (seconds), so Odoo can compute the
runtime's offline threshold as 3× `poll_interval`, floored at 60 seconds and
capped at 10 minutes.

## Concurrency

`MAX_CONCURRENT` (or `--max-concurrent`) sets how many agent executions a
runtime runs at once. The default is `3`.

The main loop does only two things: poll for pending executions and send the
heartbeat. It never runs a CLI inline, so a long execution cannot block the
heartbeat — a live run is never marked stale by Odoo. Executions run on a thread
pool of `MAX_CONCURRENT` workers; executions beyond that wait in an internal
queue for a free worker.

Cancellation and runtime timeout are detected independently of this pool: every
`5` seconds the runtime re-reads the execution status from Odoo
(`{status, cancel_requested, lease_until}`). When a cancellation is requested it
sends `SIGTERM` to the whole process group, waits up to `10` seconds for a
well-behaved CLI to exit, then escalates to `SIGKILL`, and acks the cancellation
to Odoo. If the status endpoint is not present yet (HTTP 404) the runtime keeps
working and logs a one-time warning.

## Runtime name

Use stable names that identify the machine or workload:

- `linux-ci-agent-01`
- `mac-mini-design-01`
- `windows-qa-agent-01`

## API key rotation

1. Stop the daemon.
2. Generate a new API key in Odoo.
3. Update `.env`.
4. Start the daemon.
5. Confirm heartbeat.
6. Revoke or discard the old key.

## Agent CLI commands

The runtime executes the command configured on each Odoo agent.

Passing skills and MCP server configuration into the final instruction is
supported. Successful execution against a custom skill or a concrete MCP stdio
or HTTP server requires release-specific E2E evidence.

Supported placeholders:

| Placeholder | Value |
| --- | --- |
| `{instruction}` | Full instruction text. |
| `{task_name}` | Execution name. |
| `{task_id}` | Execution ID. |
| `{model}` | Agent model. |

Example:

```text
opencode run {instruction}
```
