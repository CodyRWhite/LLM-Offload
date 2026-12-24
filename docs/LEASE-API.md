# Lease service contract

An optional service that gives every `offload-mcp` process (every session, every host) one shared
limit on how many jobs run at once. `router.max_agent_slots` only counts inside one process; with
30 sessions it cannot stop 30 jobs reaching the servers.

`offload-mcp` is the client. It does not ship a service. Any HTTP service that follows this page
works. The client is `offload_mcp/lease.py`, and `tests/fakes.py` has a fake service that the tests use.

## Client behaviour

1. After the files are read and the model groups that fit the job are chosen, and before the first
   model call, the job asks for a lease. One lease per job, not per model call.
2. Granted: the job runs. The lease is released when the job ends, whatever the outcome (done,
   busy, failed, or an error).
3. `429` or `409`: no capacity. The job returns `status: busy` at once (with `best_est_wait_s` set from
   `retry_after_s` when given). The caller should use a cloud subagent and not wait.
4. The service is unusable (connection error, timeout, any other status such as 401/403/5xx, or a body
   that is not a valid grant): the job still runs, but under a local limit of `lease.fallback_slots`
   (default 1) concurrent jobs per process, and is marked `unbudgeted: true` in the result and
   `"budget": "unbudgeted"` in telemetry. If that local slot is taken the job returns `busy`.
5. After a failed call the client does not ask the service again for `lease.unreachable_backoff_s`
   (default 30 s) and uses the local limit directly.

No lease is requested when `lease.url` is not set (the default).

## Authentication

If `lease.token_env` names an environment variable that holds a token, every request carries
`Authorization: Bearer <token>`. The token is never in the config file.

## Endpoints

### `POST {url}/offload/leases`

Request, JSON:

```json
{
  "job_id": "docs-20260101T120000-ab12",
  "task": "docs",
  "groups": ["small", "medium", "large"],
  "est_tokens": 5200,
  "ttl_s": 600,
  "project": "my-project",
  "session": "session-name",
  "client": "offload-mcp/0.1.0"
}
```

- `groups`: the model groups that can take this job (size already checked), in preference order.
- `est_tokens`: rough prompt plus output size.
- `ttl_s`: lifetime asked for. It must be longer than the longest job; there is no renewal call yet.
- `project`, `session`: labels (names only), or `null`.

Responses:

| Status | Body | Meaning |
|---|---|---|
| `201` (or `200`) | `{"lease_id": "...", "ttl_s": 600, "group": "medium"}` | Granted. `group` is optional; if it is one of `groups`, the job tries it first (the others stay as fallbacks). |
| `429` (or `409`) | `{"status": "busy", "reason": "...", "retry_after_s": 20}` | No capacity. `reason` and `retry_after_s` are optional. |
| anything else | any | Treated as "service unusable" (see above). |

### `DELETE {url}/offload/leases/{lease_id}`

Release. Any `2xx` or `404` (already expired) is fine. A failure is only logged: the service frees the
lease when `ttl_s` runs out.

## What the service decides

Not part of the contract, left to the service: the total, a per-group total, one active lease per
session (fairness), and choosing `group`. Leases must expire after `ttl_s` so a crashed client cannot
hold capacity forever.

## Not covered yet

Renewal of long jobs, and any payload with prompts or file contents: the service only ever sees names
and counts.
