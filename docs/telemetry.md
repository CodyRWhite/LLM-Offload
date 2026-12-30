# Telemetry and savings

What is recorded about each job, where it goes, and how savings are estimated. Records hold names and counts, never briefs
or file contents, and they go only to the places you set.

## Where records go

Every job writes one JSON record to each sink, also a `busy` or `failed` one, and one that was cancelled
(`route: cancelled`). The orchestrator sees only the `job_id`.

| Sink | Notes |
|---|---|
| `jsonl` | The default, `.offload/telemetry.jsonl` next to the config. Appends are locked, so several processes can share one file |
| `http` | A `POST` per record. With `token_env` it sends `Authorization: Bearer <token>`, and is skipped with a warning if that variable is not set |

## What a record holds

| Fields | Meaning |
|---|---|
| `route`, `fallback_model` | Where the job ran, and the cloud model it stood in for |
| `effort` | The `router.effort` label that picked the groups. Only there when that setting is used and a label matched |
| `node`, `nodes`, `model` | The server of the first draft call, all servers if there were several, and the model group |
| `litellm_call_ids` | To find the calls in LiteLLM |
| `local` | Tokens in and out per stage, rounds, seconds and tokens per second |
| `flags`, `files` | Counts |
| `counterfactual`, `cloud_overhead` | The [estimates](#how-savings-are-estimated) |
| `budget` | `unbudgeted` or `lost`, when a [shared limit](model-servers.md#one-limit-for-all-sessions) could not be kept |
| `project`, `session` | Your optional labels |

- Token counts come from the gateway's `usage` block, and are `null` if it is missing.
- `node` comes from the `x-litellm-model-api-base` response header, and is `null` if the gateway does not send it.
- `local_cache` is always `null`, because the gateway does not report hits of the KV cache. Local tokens cost nothing, so
  this does not change the savings.

## How savings are estimated

The *counterfactual* estimates what a cloud subagent on the job's `fallback_model` would have spent on the **first
successful draft round**. The cloud would not repeat the mistakes of the local model.

```text
in          = draft_in  * tokenizer_factor * agent_turns
out         = draft_out * tokenizer_factor
cache_read  = cached_prefix_tokens * agent_turns
cache_write = cache_write_tokens
```

`cloud_overhead` estimates what the orchestrator spends on calling the tool and reading the result: `len(args)/4` in,
`len(result)/4` out. For real numbers, join on `job_id` with the OpenTelemetry data of Claude Code.

## Prices

> [!NOTE]
> **Prices ship as `null`.** Until you fill them in, every dollar field stays `null`. Token fields are filled either way.

Copy [`config/prices.example.yaml`](../config/prices.example.yaml) to `config/prices.yaml` and fill it from the official
pricing page: US dollars per million tokens, per model and token type, keyed by `fallback_model`.

**The dollar fields are a convenience estimate.** For figures you rely on, calculate the costs yourself, for example in a
nightly job, from these records plus LiteLLM's spend logs, joined on `job_id`. Every gateway call carries `job_id`, `task`,
`stage`, `round` and `fallback_model` in `x-litellm-spend-logs-metadata`.

On a subscription plan the real currency is usage limits; dollars are only a proxy.

## Is it worth it?

Track the redo rate: the jobs that were `done` locally and then had to be redone in the cloud. If it is high for a kind of
task, that task saves nothing. Take it out of `models.draft`.
