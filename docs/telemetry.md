# Telemetry and Savings

Do the local models really save you something? The records help you find out. This page shows what is recorded about each job, where
it goes and how savings are estimated. Records hold names and counts, **never** briefs or file contents, and they go only
to the places you set.

## Where Records Go

Every job writes one JSON record to each sink, also a `busy` or `failed` one, and one that was cancelled
(`route: cancelled`). The orchestrator sees only the `job_id`.

| Sink | Notes |
|---|---|
| `jsonl` | The default, `.offload/telemetry.jsonl` next to the config. Appends are locked, so several processes can share one file |
| `http` | A `POST` per record. With `token_env` it sends `Authorization: Bearer <token>`, and is skipped with a warning if that variable is not set |

## What a Record Holds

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
- `node` comes from the `x-litellm-model-api-base` response header, and is `null` if the gateway doesn't send it.
- `local_cache` is always `null`, because the gateway doesn't report hits of the KV cache. Local tokens cost nothing, so
  this doesn't change the savings.

One record in full:

```json
{
  "schema": 2, "job_id": "...", "ts": "...", "task": "docs",
  "route": "local", "fallback_model": "sonnet", "effort": "sonnet",
  "node": "medium-host", "nodes": ["medium-host"], "model": "medium",
  "litellm_call_ids": ["..."],
  "local": {"in": 0, "out": 0, "calls": 0, "rounds": 0, "secs": 0.0, "tps": 0.0,
            "by_stage": {"draft": {"in": 0, "out": 0}, "critic": {"in": 0, "out": 0}}},
  "call_log": [{"stage": "draft", "round": 1, "model": "...", "node": "medium-host", "model_id": "...",
                "duration_ms": 0, "call_id": "...", "in": 0, "out": 0}],
  "local_cache": {"read": null, "write": null},
  "counterfactual": {"model": "sonnet", "in": 0, "out": 0, "cache_read": 0, "cache_write": 0, "est_cost_usd": null},
  "cloud_overhead": {"in_est": 0, "out_est": 0, "est_cost_usd": null},
  "est_savings_usd": null, "est_savings_tokens": 0,
  "flags": 0, "files": 0, "critic": "ran", "budget": null,
  "project": null, "session": null
}
```

Optional keys can be added without a new `schema` number, so ignore keys that you don't know.

## How Savings Are Estimated

The *counterfactual* estimates what a cloud subagent on the job's `fallback_model` would have spent on the **first
successful draft round**. The cloud wouldn't repeat the mistakes of the local model.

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

On a subscription plan the real currency is usage limits. Dollars are only a proxy.

## Work Out the Real Savings

To calculate them yourself, note the outcome of each job on the side of the orchestrator, with its `job_id` and the cloud
tokens spent on it. LiteLLM's spend logs are the source for local tokens, these records for rounds, flags and the
counterfactual. Price the avoided work at the rates of the job's `fallback_model`, and the overhead at those of the
orchestrator's own model:

| Outcome | Net saving |
|---|---|
| `done` | Avoided cost - overhead |
| `busy` or `failed`, done in the cloud | -overhead: you paid the cloud anyway, plus the attempt |
| `done`, then redone in the cloud | -(overhead + the cost of doing it again) |

Leave local models without a price in LiteLLM, so that the savings come from one place only. If a price or a token count is
missing, report that job without dollars instead of guessing.

## Is It Worth It?

Track the redo rate: the jobs that were `done` locally and then had to be redone in the cloud. If it's high for a kind of
task, that task saves nothing. Take it out of `models.draft`.

As a rule of thumb, look closer when more than about 25 % of a kind of task is redone, or when it saves nothing over a
week. If more than half of a day's jobs were `busy` or `failed`, the servers may be too small for the load.