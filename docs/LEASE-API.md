# Lease Service Contract

Every session counts its own jobs and knows nothing of the others. `router.max_agent_slots` only counts inside one
process, so with 30 sessions it can't stop 30 jobs reaching the servers. An optional lease service can: it tells every
`offload-mcp` process, on every host, whether a job may run now.

This page is for developers who want to build one. It describes the HTTP interface. How to use such a service is in
[One Limit for All Sessions](model-servers.md#one-limit-for-all-sessions).

LLM-Offload is the client, and it does **not** ship a service. Any HTTP service that follows this page works. The
client is [`offload_mcp/lease.py`](../offload_mcp/lease.py), and
[`tests/fakes.py`](../tests/fakes.py) has a fake service that the tests use. The client has not been tried against a real
service yet.

## What the Client Does

The short version:

| The service | The job |
|---|---|
| Grants a lease | Runs, on the granted group |
| Has no capacity (`429`, `409`) | Is `busy` |
| Rejects the token (`401`, `403`) | Fails |
| Cannot be used | Runs under a local limit, marked `unbudgeted`, or is `busy` with `lease.required` |
| Loses the lease later | Goes on, marked `lease_lost` |

In detail:

1. The job asks for a lease after the files are read and the model groups that fit the job are
   chosen, and before the first model call. It is one lease per job, not per model call. It covers
   the draft calls. **Critic calls are outside the lease**: they are short, and may go to another
   group.
2. Granted: the job runs, on the granted `group` and on no other. If that group turns out to be busy
   or broken, the job ends (`busy` or `failed`) instead of using a server it holds no slot on. The
   lease is released when the job ends, whatever the outcome (done, busy, failed, an error, or a
   request that the caller cancelled).
3. `429` or `409`: no capacity. The job returns `status: busy` at once (with `best_est_wait_s` set from
   `retry_after_s` when given). The caller should use a cloud subagent and not wait.
4. `401` or `403`: the token was not accepted, for example because the owner revoked it. The job fails
   with a clear reason and is not retryable. It does not fall back to the local limit.
5. The service is unusable (connection error, timeout, any other status such as 5xx, or a body
   that is not a valid grant, also one for a group that was not asked for): the job still runs, but under a local limit of `lease.fallback_slots`
   (default 1) concurrent jobs per process, and is marked `unbudgeted: true` in the result and
   `"budget": "unbudgeted"` in telemetry. If that local slot is taken the job returns `busy`.
   With `lease.required: true` the job returns `busy` instead: no lease, no job.
6. While the job runs, the client renews the lease every third of its lifetime. A failed call is
   tried again at the next third.
7. The lease is lost when a renewal gets `404`, or when none has worked for a whole lifetime. The job
   goes on, because its work is already on a server, but the result says `lease_lost: true` and
   `unbudgeted: true`, and telemetry says `"budget": "lost"`. A `401` or `403` stops the job before its
   next model call.
8. After a failed call the client does not ask the service again for `lease.unreachable_backoff_s`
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
  "client": "offload-mcp/0.1.1"
}
```

- `groups`: the model groups that can take this job, in preference order. Groups whose context window
  or file limit is too small for it are left out, and so are groups that this process would not use
  right now (at their concurrency limit, or too slow for the job's wait limit).
- `est_tokens`: rough prompt plus output size.
- `ttl_s`: lifetime asked for (default 600). It does not have to outlast the job, because the client
  renews it.
- `project`, `session`: labels (names only), or `null`.

Responses:

| Status | Body | Meaning |
|---|---|---|
| `201` (or `200`) | `{"lease_id": "...", "ttl_s": 600, "group": "medium"}` | Granted. `ttl_s` may be less than what was asked for; the client goes by the answer. `group` is optional and must be one of `groups`; the job then runs there and nowhere else. Without it the job may use any of `groups`. |
| `429` (or `409`) | `{"status": "busy", "reason": "...", "retry_after_s": 20}` | No capacity. `reason` and `retry_after_s` are optional. |
| `401`, `403` | Any | The token is not accepted. The job fails. |
| Anything else | Any | Treated as "service unusable" (see above). |

### `POST {url}/offload/leases/{lease_id}:renew`

Request: `{"ttl_s": 600}`. The new lifetime counts from now.

| Status | Body | Meaning |
|---|---|---|
| `200` | `{"lease_id": "...", "ttl_s": 600}` | Renewed. The client goes by `ttl_s` if it is there. |
| `404` | Any | The lease has ended. The client marks the job as `lease_lost`. |
| `401`, `403` | Any | The token is not accepted any more. The job stops. |
| Anything else | Any | Tried again, until the lifetime has passed. |

A service without this call makes every job that lasts longer than a third of `ttl_s` say `lease_lost`.

### `DELETE {url}/offload/leases/{lease_id}`

This releases the lease. Any `2xx` or `404` (already expired) is fine. A failure is only logged: the service frees the
lease when `ttl_s` runs out.

## What the Service Decides

These are not part of the contract and are left to the service: the total, a per-group total, one active lease
per session (fairness), and choosing `group`. Leases must expire after `ttl_s`, so that a crashed client cannot
hold capacity forever.

## Not in the Contract

There is no payload with prompts or file contents. The service only ever sees names and counts.
