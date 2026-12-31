# Settings

Every setting lives in one YAML file, and you don't have to write it from scratch. Start from
[`config/offload.example.yaml`](../config/offload.example.yaml), which has every option with a comment.

Relative paths are resolved against the folder of the file. How the server finds the file is in
[Install](install.md#create-a-config).

> [!IMPORTANT]
> Keys and tokens never go in this file. Settings that end in `_env` take the **name** of an environment variable.

## gateway

The LiteLLM proxy. LLM-Offload talks to nothing else for its model calls: `POST {url}/v1/chat/completions`.

| Key | Default | Meaning |
|---|---|---|
| `url` | `http://litellm:4000` | Address of the gateway |
| `api_key_env` | `LITELLM_API_KEY` | Variable that holds the virtual key |
| `end_user_id` | `offload@<hostname>` | Sent as `x-litellm-end-user-id` |
| `timeout_s`, `connect_timeout_s` | 900, 5 | Read limit per call, and connection limit |
| `temperature` | 0.2 | Sent with each call |
| `extra_body` | Empty | Fields merged into each request, for example `{max_tokens: 8192}` |

## models

Preference lists, best first. The names are LiteLLM model groups (`model_name` in the gateway config), not Ollama tags.

| Key | Meaning |
|---|---|
| `draft.docs`, `draft.code` | Groups that write the drafts for each kind of task. An empty list switches the task off |
| `critic` | Groups that review. Use another model than the one that wrote the draft, if you can |

## groups

One entry per model group, that is, per class of server. Everything is optional. What you leave out has no limit, but
then a prompt that is too long [cannot be checked](troubleshooting.md#prompts-that-are-too-long).

| Key | Meaning |
|---|---|
| `context_tokens` | The context window that the server really runs with, prompt and output together |
| `max_file_bytes` | The largest file for this group (default `pipeline.max_file_bytes`) |
| `concurrency` | How many calls its servers take at once |
| `tps` | A first guess of tokens per second. Without it the speed is learned |
| `extra_body` | Request fields for this group, merged over `gateway.extra_body` |
| `memory` | Ask the PC for free memory first, see [Free Memory](model-servers.md#free-memory-one-pc-per-group) |

## router

| Key | Default | Meaning |
|---|---|---|
| `max_agent_slots` | 4 | Gateway calls at once, per LLM-Offload process. The rest is headroom for people |
| `max_wait_s` | 120 | Above this estimated wait, a job is `busy` |
| `max_wait_large_s`, `large_bytes` | 300, 10240 | The wait limit for jobs whose targets hold more than `large_bytes`, if it is more than `max_wait_s`. `max_wait_s` in the call wins |
| `queue_wait_s`, `poll_interval_s` | 0, 2 | How long to poll for a free slot before `busy`, and how often |
| `cooldown_s` | 30 | After a 429, a 503 or a connection error, new jobs are `busy` at once for this long. A longer `Retry-After` wins, up to 300 s |
| `expected_tokens` | docs 3000, code 3000, critic 800 | Expected output, for the wait estimate |
| `default_tps` | Empty | First guesses of tokens per second by group, the older way to write `groups.<name>.tps`. Without one, a group starts usable and its speed is learned |
| `default_tps_fallback` | Not set | A first guess for all groups that are not listed |
| `ewma_alpha` | 0.3 | Weight of the newest speed measurement |
| `min_sample_tokens` | 200 | Shorter replies don't count as a speed measurement |
| `relearn_after_s` | 300 | A learned speed that keeps a group out is forgotten after this time |
| `route` | `list` | `list` keeps your order. `smallest_fit` tries the smallest fitting group first |
| `chars_per_token`, `context_reserve_tokens` | 3.5, 1500 | For the estimate of whether a job fits: characters per token, and room for the system prompt and the model's thinking |
| `dense_estimate` | `true` | The [careful size estimate](troubleshooting.md#before-the-call-does-it-fit) |
| `cut_check`, `cut_min_chars_per_token` | `true`, 6 | The [check of a reply](troubleshooting.md#after-the-reply-was-it-cut) for a cut prompt |
| `effort` | Off | `fallback_model` label to model groups, see [Effort Routing](#effort-routing) |

## lease

An optional [limit for all sessions](model-servers.md#one-limit-for-all-sessions). Off as long as `url` is not set.

| Key | Default | Meaning |
|---|---|---|
| `url` | Not set | Address of the service |
| `token_env` | Not set | Variable that holds its token |
| `timeout_s` | 3 | Limit per call to the service |
| `ttl_s` | 600 | Lifetime of a lease. It is renewed every third of it |
| `fallback_slots` | 1 | Jobs at once per process while the service cannot be used |
| `required` | `false` | `true`: jobs are `busy` when the service cannot be used, instead of running under the local limit |
| `unreachable_backoff_s` | 30 | After a failed call, leave the service alone for this long |

## pipeline

| Key | Default | Meaning |
|---|---|---|
| `max_rounds` | 3 | Drafts per job |
| `max_file_bytes` | 204800 | Larger files are refused, and so are binary files |
| `critic_enabled` | `true` | The local review |
| `shrink_threshold` | 0.6 | A docs file that shrinks by more than this share is an error |
| `protected_branches` | `[main, integration]` | Jobs refuse to run there. Names, or patterns such as `release/*` |
| `deny_paths` | Empty | Files that are never read or sent to a model, in `paths` and `context_paths`. Added to the built-in list |
| `deny_defaults` | `true` | The [built-in list](security.md#files-it-never-reads) of sensitive files. Don't switch it off |
| `allow_ignored_context` | `false` | Allow git-ignored files as context. As targets they are always refused |
| `flag_patterns` | See the example file | Regular expressions that are always flagged for review |
| `max_flagged`, `max_summary_chars` | 30, 300 | Limits for the answer |
| `allowlisted_commands`, `help_timeout_s` | Empty, 5 | Only these commands get `<cmd> --help` run to check options in the text, with this time limit. List only commands whose top-level `--help` shows all their options |

## telemetry

| Key | Default | Meaning |
|---|---|---|
| `sinks` | A JSONL file | Where records go: `jsonl` with a `path`, or `http` with a `url`, `timeout_s` and `token_env` |
| `prices_path` | `prices.yaml` | The price table |
| `project`, `session` | Not set | Optional labels, names only. Also `OFFLOAD_PROJECT` and `OFFLOAD_SESSION` |
| `counterfactual` | See the example file | The model for the [savings estimate](telemetry.md#how-savings-are-estimated) |

## Environment Variables

| Variable | Meaning |
|---|---|
| `OFFLOAD_CONFIG` | Path of the config file, if `--config` is not given |
| `LITELLM_API_KEY` | The virtual key, unless `gateway.api_key_env` names another variable |
| `OFFLOAD_GROUP_MEMORY` | JSON with the `memory` settings of groups. It wins over the file |
| `OFFLOAD_PROJECT`, `OFFLOAD_SESSION` | Labels for telemetry |

## Full Example

```yaml
gateway:
  url: "http://litellm:4000"
  api_key_env: LITELLM_API_KEY      # name of the env var, never the key itself
  timeout_s: 900

models:
  draft:
    docs: ["small", "medium", "large"]
    code: ["large", "medium"]
  critic: ["medium"]

groups:                           # one per model group; every field optional
  small:  {context_tokens: 8192,  max_file_bytes: 16384,  concurrency: 1}
  medium: {context_tokens: 16384, max_file_bytes: 40960,  concurrency: 2}
  large:  {context_tokens: 32768, max_file_bytes: 204800, concurrency: 2}

router:
  max_agent_slots: 4
  max_wait_s: 120
  queue_wait_s: 0
  cooldown_s: 30
  expected_tokens: {docs: 3000, code: 3000, critic: 800}
  effort:                         # optional: fallback_model label -> groups, best first
    haiku: [small, medium]
    sonnet: [medium, large]
    opus: [large]                 # [] = opus jobs are never offloaded
  # no default_tps needed: speeds are learned (seed with groups.<name>.tps or default_tps if you know them)

pipeline:
  max_rounds: 3
  max_file_bytes: 204800
  critic_enabled: true
  shrink_threshold: 0.6
  protected_branches: [main, integration]   # or patterns such as "release/*"
  deny_paths: []                  # added to the built-in secrets deny-list
  max_flagged: 30
  allowlisted_commands: []
  flag_patterns: ['\bfans?\b', '\bpwm\b', '\bfirmware\b', '\brollback\b', '\brm\s', '\bsudo\b']  # abbreviated

telemetry:
  prices_path: prices.yaml
  sinks:
    - {type: jsonl, path: ".offload/telemetry.jsonl"}
    # - {type: http, url: "https://metrics.example/offload", timeout_s: 3, token_env: OFFLOAD_TELEMETRY_TOKEN}
  counterfactual:                 # priced as each job's fallback_model
    orchestrator_model: sonnet
    tokenizer_factor: 1.0
    agent_turns: 6
    cached_prefix_tokens: 8000
    cache_write_tokens: 8000
```

The example file in the repository has more options and comments, including the complete `flag_patterns` list.

## Effort Routing

This one is optional. Each job names a `fallback_model`: the cloud model that would otherwise do it. With `router.effort`
set, that label also picks the local groups. Claude itself stays on its own plan. Only the offloaded edits move.

```yaml
router:
  effort:                  # label -> model groups, best first
    haiku: [small, medium]
    sonnet: [medium, large]
    opus: [large]
```

With only two servers of nearly the same size, or no large one, leave `opus` empty so that such jobs stay in the cloud.

| Rule | What it means |
|---|---|
| Off by default | Without `router.effort` nothing changes |
| Matching | The plain label in any case, or a full model ID that holds exactly one label as a whole word part: `claude-haiku-x-y` is `haiku`. A name with two labels, or none, does not match |
| No entry for a label | The job uses the normal list (`models.draft.docs` or `.code`) and is not marked with an effort |
| Combining with `models` | For a matched job the effort list replaces `models.draft.<task>`, both choice and order. A task whose own list is empty stays off. The critic list is unchanged |
| Checks still apply | Context size, `max_file_bytes` (the read limit is the largest of the listed groups), `concurrency`, cooldown, `max_wait_s` and the lease. A lease request names only the groups that fit and are allowed |
| `route: smallest_fit` | Orders only jobs without an effort list. An effort list is already written best first |
| No silent downgrade | If no listed group can take the job, it goes to no other tier. Too big is `failed` (not retryable), too slow or full is `busy`. The reason names the effort |
| Empty list | `opus: []` means never local: `busy` at once, with a reason that says to do it yourself. No call, no lease, no cooldown |
| Validation | Group names must exist under `groups:` if that block is there. A typo fails at the start. Labels are lower-cased and repeated names removed |
| Where you see it | `offload_status` shows the mapping. Telemetry records and the spend-log metadata of draft calls carry `effort` when a label matched. The schema number stays 2, because the key is new and optional |

**Why it is here and not in LiteLLM.** Only LLM-Offload knows the context size of each group and the size of the job.
LiteLLM keeps plain named groups, with no Claude model names as aliases.

**Claude Code itself is not routed.** Pointing Claude Code at the gateway is not part of this project. Anthropic's
documentation says that routing Claude Code to non-Claude models through a gateway is not supported, and Remote Control
does not work with a custom `ANTHROPIC_BASE_URL`.
