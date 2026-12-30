<div align="center">

# llm-offload

**Let your own GPUs write the docs. Keep the cloud model for planning and review.**

[![CI](https://github.com/CodyRWhite/llm-offload/actions/workflows/ci.yml/badge.svg)](https://github.com/CodyRWhite/llm-offload/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/CodyRWhite/llm-offload)](https://github.com/CodyRWhite/llm-offload/releases)
[![PyPI](https://img.shields.io/pypi/v/llm-offload-mcp)](https://pypi.org/project/llm-offload-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/llm-offload-mcp)](https://pypi.org/project/llm-offload-mcp/)
[![GHCR](https://img.shields.io/badge/ghcr.io-llm--offload-2ea44f?logo=github)](https://github.com/CodyRWhite/llm-offload/pkgs/container/llm-offload)
[![License](https://img.shields.io/github/license/CodyRWhite/llm-offload)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-server-6f42c1)](https://registry.modelcontextprotocol.io)
[![Sponsors](https://img.shields.io/github/sponsors/CodyRWhite)](https://github.com/sponsors/CodyRWhite)

</div>

<!-- mcp-name: io.github.codyrwhite/llm-offload -->

<p align="center">
  <img src="docs/assets/architecture.svg" alt="Architecture: Claude orchestrator calls offload-mcp over stdio, which calls a LiteLLM gateway that sends each job to one of several model servers of different sizes; Open WebUI uses the same gateway" width="900">
</p>

## Why

Cloud tokens are expensive, and a lot of what an agent spends them on is routine: rewriting a README after a feature lands, updating docstrings, making a small, well-specified edit. That work does not need a frontier model. It needs a decent local one and someone checking the risky parts.

`llm-offload` is an MCP server (`offload-mcp`) that hands that bounded work to local models you own, for example Qwen models on two or three servers of different sizes, through a [LiteLLM](https://github.com/BerriAI/litellm) proxy. The cloud model only plans the job and reviews the hunks the pipeline flagged. It passes file **paths, not contents**, so the tokens it spends stay small. Package name on PyPI is `llm-offload-mcp`, the import package is `offload_mcp`, and the command is `offload-mcp`.

## Features

- Three MCP tools: capacity check, edit, and a debug report.
- Gateway-only: talks to a LiteLLM proxy (OpenAI-compatible API), never to the servers. LiteLLM picks the server inside a model group; every call is tagged so it shows up in LiteLLM's spend logs.
- Capacity-aware admission control: a slot cap per process, named model groups for servers of different sizes (context size, largest file, concurrency and measured speed per group, jobs routed by size), a learned tokens/sec per group (EWMA) for wait estimates, a cooldown after the gateway says 429/503, a model preference list per task, and optional effort routing (the job's `fallback_model` haiku, sonnet or opus picks the local tier). An optional lease service gives a limit shared across sessions.
- Draft, deterministic validation, local critic, bounded retry, then flagging. Models return whole files and the server computes the diff itself.
- Always flags what matters: code fences, shell commands, config blocks, hardware-sensitive patterns, every validator warning and critic issue.
- Safe by construction: path allowlist, a sensitive-path deny-list (`.env`, keys, secrets folders), no links and no git-ignored files, nothing written if a file changed meanwhile, refuses protected branches (`main`/`integration` or your own patterns), keeps line endings and BOMs, never commits or pushes, holds no Anthropic API key.
- A `done` job whose critic could not run says so in the result (`critic_skipped`, `warning`): read the full diff then.
- `busy` / `failed` results tell the orchestrator to fall back to a cloud subagent with the same brief.
- Per-job telemetry (JSONL and/or webhook, optional project and session labels, bearer token for the webhook) with LiteLLM call IDs and a token-level counterfactual priced as the cloud model you pass as `fallback_model`.
- stdio by default, `streamable-http` available. Docker image included.

## How it works

<p align="center">
  <img src="docs/assets/pipeline.svg" alt="Pipeline: Router, Draft, Validate, Critic with a retry loop, then Flag, Apply and the result" width="900">
</p>

1. **Router.** Admission control in front of the gateway. During a cooldown, or with all `max_agent_slots` in use, or when the estimated wait exceeds `max_wait_s`, the job returns `busy` immediately (optionally polling for `queue_wait_s` first). Groups whose context window or file limit is too small for the job are skipped. Otherwise it tries the task's first fitting group; on 429/503, or a 5xx from that group, it tries the next, and if all are busy it starts the cooldown and returns `busy`. A group whose speed is not known yet starts usable and is learned. Only replies of at least `min_sample_tokens` (200) count, because a short one mostly measures prompt reading. The wait is estimated for the job's own expected reply (about the size of its files), and one measured sample can make a group look faster than its seed but never slower: it takes two to take a group out. A learned speed that keeps a group out of `max_wait_s` with an empty queue is forgotten after `relearn_after_s` (5 minutes), so a slow moment cannot lock a group out for good; a caller's own smaller `max_wait_s` and `offload_status` never delete it. LiteLLM chooses the server inside a group.
2. **Draft.** The local model gets the brief, context files and target files, and returns every changed file in full between `<<<FILE path>>>` / `<<<END>>>` markers. Whole files, because small models write broken diffs.
3. **Validate.** Plain code, no LLM. Hard errors trigger a retry: file outside `paths`, unparsable output, a file marker inside a file body, unbalanced fences, `.py` failing `py_compile`, `.sh` failing `bash -n`, invalid JSON/YAML, a docs file shrinking by more than 60 percent. Soft findings (missing relative links, backticked paths that do not exist, unknown commands in code blocks) become flags.
4. **Critic.** A second, local pass reviews the diff against the context files and returns JSON issues. High severity sends the job back to Draft with the issues attached; the rest become flags.
5. **Retry.** Up to `max_rounds` (default 3). Out of rounds means `failed` and nothing is written.
6. **Flag.** Hunks touching code fences, shell commands or config blocks, or matching `flag_patterns`, plus all warnings and critic issues, are flagged as `{file, hunk, reason}`.
7. **Apply.** `mode="write"` puts the edits in the working tree, uncommitted. `mode="patch"` writes `.offload/patches/<job_id>.patch` and leaves the tree alone. Right before that, every target is compared with what was read at the start and the git checks run again. If anything changed, the job is `failed` (retryable) and nothing is written. Each file is written next to its target and renamed into place, all of them or none: files are replaced, not written in place, so a target without write permission or with other hard links is refused (`write` mode; a patch is still made), and extended attributes are copied to the new file where the platform allows.
8. **Result.** `{summary, diffstat, flagged[]}` goes back to the orchestrator, which reads only the flagged hunks and commits.

## Quick start

You need a LiteLLM proxy reachable over the network, serving the model group names from your config, and a virtual key for this host exported as `LITELLM_API_KEY`. See [deploy/README.md](deploy/README.md) to set one up.

### pip

```bash
pip install llm-offload-mcp          # Python 3.10+
offload-mcp --help
```

### uvx

```bash
uvx --from llm-offload-mcp offload-mcp --config /path/to/offload.yaml
```

### Docker

```bash
docker pull ghcr.io/codyrwhite/llm-offload:latest     # or a pinned tag, e.g. :v0.1.0
```

The image runs `offload-mcp` over stdio and reads `$OFFLOAD_CONFIG` (default `/config/offload.yaml`).

### Create a config

```bash
curl -O https://raw.githubusercontent.com/CodyRWhite/llm-offload/integration/config/offload.example.yaml
mv offload.example.yaml offload.yaml        # edit gateway.url and the model group names
```

Config path resolution: `--config`, then `$OFFLOAD_CONFIG`, then `config/offload.yaml`.

### Register with Claude Code

```bash
claude mcp add offload --scope user -- offload-mcp --config /path/to/offload.yaml
claude mcp list
```

Docker variant. Repos must be mounted at the same absolute path as on the host, because the orchestrator passes host paths as `repo`:

```bash
claude mcp add offload --scope user -- \
  docker run -i --rm \
    -v /home/me/src:/home/me/src \
    -v /path/to/config:/config:ro \
    -v offload-telemetry:/data \
    -e LITELLM_API_KEY \
    ghcr.io/codyrwhite/llm-offload:latest --config /config/offload.yaml
```

Point the JSONL sink at `/data/telemetry.jsonl` in that config; the config mount is read-only. The container must be able to reach the gateway, and `LITELLM_API_KEY` must be passed in (`-e LITELLM_API_KEY`).

### Other MCP clients

```json
{
  "mcpServers": {
    "offload": {
      "command": "offload-mcp",
      "args": ["--config", "/path/to/offload.yaml"]
    }
  }
}
```

## Configuration

Everything lives in one YAML file; relative paths resolve against the file's directory. The key knobs:

| Section | Key | Meaning |
|---|---|---|
| `gateway` | `url`, `timeout_s` | The LiteLLM proxy. Calls go to `POST {url}/v1/chat/completions` |
| `gateway` | `api_key_env` | Name of the env var holding the virtual key (default `LITELLM_API_KEY`). The key never goes in the file |
| `gateway` | `end_user_id` | Sent as `x-litellm-end-user-id`; default `offload@<hostname>` |
| `models` | `draft.docs`, `draft.code`, `critic` | Preference lists, best first. LiteLLM model group names (`model_name` in the gateway config) |
| `groups` | `<name>.context_tokens`, `max_file_bytes`, `concurrency`, `tps`, `extra_body` | Size and limits of each model group (one per server class). All optional; groups you leave out have no limits, as in older configs, but then a too-long prompt cannot be checked (see [Prompts that are too long](#prompts-that-are-too-long)). `extra_body` is merged over `gateway.extra_body` for that group's calls |
| `router` | `max_agent_slots` | Concurrent gateway calls per offload-mcp process; the rest is headroom for humans |
| `router` | `max_wait_s`, `queue_wait_s` | Busy threshold, and how long to poll for a free slot |
| `router` | `max_wait_large_s`, `large_bytes` | The wait limit for jobs whose targets hold more than `large_bytes` (10240): 300 s, if that is more than `max_wait_s`. `max_wait_s` in the call wins |
| `router` | `cooldown_s` | After a 429/503 or connection error, new jobs return `busy` immediately for this long |
| `router` | `expected_tokens`, `default_tps` | Inputs to the wait estimate; `default_tps` (or `groups.<name>.tps`) seeds tokens/sec. With no seed a group starts usable and its speed is learned |
| `router` | `min_sample_tokens`, `relearn_after_s` | Shortest reply that counts as a speed measurement, and when a learned speed that keeps a group out is forgotten |
| `router` | `route`, `chars_per_token`, `context_reserve_tokens` | `route: smallest_fit` tries the smallest fitting group first (default `list` keeps your order); the other two size the fit estimate |
| `router` | `dense_estimate`, `cut_check`, `cut_min_chars_per_token` | The conservative size estimate (default on) and the check of a reply for a cut prompt (default on, threshold 6 characters per token); see [Prompts that are too long](#prompts-that-are-too-long) |
| `router` | `effort` | Optional: `fallback_model` label to model groups, best first (for example `haiku: [small, medium]`). Off when not set. See [Effort routing](#effort-routing) |
| `lease` | `url`, `token_env`, `ttl_s`, `fallback_slots`, `required` | Optional shared limit across sessions ([docs/LEASE-API.md](docs/LEASE-API.md)). Off by default. `required: true` makes jobs `busy` when the service cannot be used, instead of running under the local limit |
| `pipeline` | `max_rounds`, `critic_enabled` | Draft rounds; critic on/off |
| `pipeline` | `protected_branches` | Default `[main, integration]`; jobs refuse to run there. Names or patterns such as `release/*` |
| `pipeline` | `deny_paths`, `deny_defaults` | Files never read or sent to a model (`paths` and `context_paths`). The built-in list is on by default; `deny_paths` adds to it |
| `pipeline` | `allow_ignored_context` | Default `false`: git-ignored files are refused as context. As targets they are always refused |
| `pipeline` | `flag_patterns` | Regexes always flagged for cloud review |
| `pipeline` | `allowlisted_commands` | Only these get `<cmd> --help` run to check CLI flags. Empty by default |
| `telemetry` | `sinks`, `prices_path`, `counterfactual` | Where records go, price table, savings model. An `http` sink takes `token_env` (name of an env var holding a bearer token) |
| `telemetry` | `project`, `session` | Optional labels (names only); also `OFFLOAD_PROJECT` / `OFFLOAD_SESSION` |

<details>
<summary>Full example config (config/offload.example.yaml)</summary>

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

The shipped file has more options and comments, including the complete `flag_patterns` list.

</details>

## Tools

| Tool | Parameters | Returns |
|---|---|---|
| `offload_status()` | none | `local_available`, `gateway_reachable`, `inflight`, `slots`, `cooldown_s`, and per model group `tps` (`null` until known) and `est_wait_s`, plus limits and `inflight` for configured groups. Cheap; call when unsure |
| `offload_edit(...)` | `task` (`docs` or `code`), `brief`, `paths`, `repo`, `fallback_model`, `context_paths?`, `mode?` (`write` default, or `patch`), `job_id?`, `max_wait_s?` | `status` (`done`, `busy`, `failed`), `job_id`, `route`, `fallback_model`, `node`, `model`, `summary`, `diffstat`, `flagged[]`, `patch_path`, `rounds`, `critic`. A `done` job adds `critic_skipped` and `warning` when the critic could not run, `unbudgeted` when the lease service was unreachable, and `lease_lost` (with `unbudgeted`) when the shared slot was lost while the job ran. `busy`/`failed` add `reason`; `busy` adds `best_est_wait_s`; `failed` adds `retryable` |
| `offload_report(job_id)` | `job_id` | The full telemetry record. Debug only |

`fallback_model` is required: the cloud model you would run this job on yourself (and will, if this returns busy or failed), for example `haiku`, `sonnet` or `opus`. It is the cost baseline and, with `router.effort` set, it also picks the local tier (see [Effort routing](#effort-routing)), so choose it by the effort the job needs. Non-empty, at most 64 characters, `[A-Za-z0-9._:-]+`.

`paths` are the repo-relative files the model may change (nonexistent ones may be created). `context_paths` are read-only source-of-truth files. A path is read exactly as written: `./`, `//` and `..` are folded, `~`, `$HOME` and `*` are ordinary characters, and an odd spelling (white space around a name, a backslash, control or invisible characters, decomposed accents, an absolute path) is refused, never corrected. One job at a time works on a file; a second one for the same file returns `busy`. `repo` is an absolute path on a branch other than `main`/`integration`, with no uncommitted changes in `paths`.

<details>
<summary>Sample offload_edit result</summary>

```json
{
  "status": "done",
  "job_id": "20261214-a1b2c3",
  "route": "local",
  "fallback_model": "sonnet",
  "node": "medium-host",
  "model": "qwen3-coder-next",
  "summary": "Rewrote the install section and updated the config table to match the new flags.",
  "diffstat": " README.md | 41 +++++++++++++++++++++++-----------\n 1 file changed, 28 insertions(+), 13 deletions(-)",
  "flagged": [
    {"file": "README.md", "hunk": "@@ -12,6 +12,9 @@", "reason": "touches code fence"},
    {"file": "README.md", "hunk": "@@ -40,4 +43,4 @@", "reason": "matches flag pattern: sudo"}
  ],
  "patch_path": null,
  "rounds": 2,
  "critic": "ran"
}
```

The `job_id` and flag reasons above are illustrative. Review a flagged hunk with `git diff -U3 -- README.md` and jump to its `@@` header.

</details>

## Telemetry and savings

Every job, including `busy` and `failed` ones and requests that were cancelled (`route: cancelled`), writes one JSON record to each configured sink (a JSONL file by default, optionally an HTTP POST). Records are not returned to the orchestrator beyond the `job_id`. They carry names and counts only, never briefs or file content, plus optional `project` and `session` labels. JSONL appends are locked, so several processes can share one file; an `http` sink with `token_env` sends `Authorization: Bearer <token>` and is skipped (with a warning) if that variable is unset. A record carries the route, `fallback_model` (and `effort`, the `router.effort` label that picked the groups, only when that setting is used), the node that served the first draft call (plus `nodes` if calls landed on several), model, `litellm_call_ids`, local tokens in and out per stage (from the gateway's `usage` block; `null` if it is missing), rounds, seconds, tokens/sec, flag and file counts, a counterfactual, and an estimated cloud overhead. `node` comes from the `x-litellm-model-api-base` response header and is `null` if the gateway does not send it. `local_cache` is always `null` because the gateway does not report KV-cache hits; local tokens cost nothing, so this does not affect savings.

The counterfactual estimates what a cloud subagent running the job's `fallback_model` would have spent on the **first successful draft round** (the cloud would not repeat the local model's mistakes):

```text
in          = draft_in  * tokenizer_factor * agent_turns
out         = draft_out * tokenizer_factor
cache_read  = cached_prefix_tokens * agent_turns
cache_write = cache_write_tokens
```

`cloud_overhead` estimates what the orchestrator spends calling the tool and reading the result (`len(args)/4` in, `len(result)/4` out). For real numbers, join on `job_id` with Claude Code OpenTelemetry data.

**The dollar fields are a convenience estimate.** The authoritative cost calculation is done by the orchestrator's nightly job, from these records plus LiteLLM spend logs, joined on `job_id`. Every gateway call carries `job_id`, `task`, `stage`, `round` and `fallback_model` in `x-litellm-spend-logs-metadata`. Estimates use `config/prices.yaml` (USD per million tokens, per model and token type, keyed by `fallback_model`). **Prices ship as `null`.** Copy `config/prices.example.yaml`, fill it from the official pricing page, and until you do, every dollar field stays `null` while token fields still populate. On a subscription plan the real currency is usage limits; dollars are only a proxy.

## Server pool setup

The reference setup is two or three Ollama servers of **different sizes**, for example a small older GPU, a mid-size one and a large one. Give each size its own LiteLLM model group (`small`, `medium`, `large` in the examples) and describe it under `groups:` in the offload config: the context window the server really runs with, the largest file it should be given, how many calls it can take at once, and (optionally) a starting speed. offload-mcp then sends each job only to groups it fits, tries them in your order (or smallest first), and never gives a server more concurrent calls than its `concurrency`. Do not mix servers of different sizes in one least-busy group; servers of equal size and the same model go in **one** LiteLLM group with `routing_strategy: least-busy`.

With only two servers of nearly the same size, or no large one, leave `opus` empty in `router.effort` so such jobs stay in the cloud.

### Effort routing

Claude itself stays on its own plan; only the offloaded edits move. Each `offload_edit` names `fallback_model` (`haiku`, `sonnet` or `opus`: the cloud model that would otherwise do the job). With `router.effort` set, that label also picks the local tier:

```yaml
router:
  effort:                  # label -> model groups, best first
    haiku: [small, medium]
    sonnet: [medium, large]
    opus: [large]
```

Rules:

- **Off by default.** Without `router.effort` nothing changes.
- **Matching.** The plain label (case-insensitive) or a full model ID that contains exactly one label as a whole word part (`claude-haiku-x-y` is `haiku`; a name with two labels, or none, does not match). A label without an entry uses the task's normal list (`models.draft.docs` or `.code`) and is not marked with an effort.
- **Combining with the task lists.** For a matched job the effort list replaces `models.draft.<task>`: both the choice and the order. A task whose own list is empty stays disabled. The critic list is unchanged.
- **Checks still apply** to every group in the list: context size and `max_file_bytes` (the file read cap is the largest of the listed groups), `concurrency`, cooldown, `max_wait_s` and the lease. The lease request names only the groups that fit and are allowed.
- **`route: smallest_fit`** only orders jobs without an effort list. An effort list is already written best first, so its order wins.
- **No silent downgrade.** If none of the listed groups can take the job, it is not sent to another tier: too big gives `failed` (not retryable), too slow or full gives `busy`, as without the setting, and the orchestrator uses the cloud. The reason names the effort.
- **Empty list** (`opus: []`): never local for that effort. The job returns `busy` at once with a reason saying to do it yourself; no call, no lease, no cooldown.
- **Validation.** Group names must exist under `groups:` when that block is present (a typo fails at startup); label keys are lower-cased and repeated names removed.
- **Visibility.** `offload_status` shows the mapping when set. Telemetry records carry `effort` and the spend-log metadata of draft calls carries `effort`, both only when a label matched (the schema number stays 2: the key is new and optional).

The mapping lives in offload-mcp, not in LiteLLM, because only offload-mcp knows each group's context size and the size of the job. LiteLLM keeps plain named groups, with no Claude model names as aliases. Pointing Claude Code itself at the gateway is not part of this plan: Anthropic's documentation says routing Claude Code to non-Claude models through a gateway is not supported, and Remote Control does not work with a custom `ANTHROPIC_BASE_URL`.

Apply `deploy/ollama.env` (or the systemd override `deploy/ollama-override.conf`) on each server and tune it for that server:

| Variable | Example | Why |
|---|---|---|
| `OLLAMA_HOST` | `0.0.0.0:11434` | LAN access; firewall to the gateway only |
| `OLLAMA_MAX_LOADED_MODELS` | `3` (small GPU: `1`) | How many models stay resident |
| `OLLAMA_KEEP_ALIVE` | `-1` | Never unload |
| `OLLAMA_NUM_PARALLEL` | `2` (small GPU: `1`) | Keep equal to the group's `concurrency` |
| `OLLAMA_MAX_QUEUE` | `4` | Fail fast with 503 instead of queueing deeply |
| `OLLAMA_CONTEXT_LENGTH` | `16384` | Keep equal to the group's `context_tokens`. Models return whole files, so the prompt plus a full copy must fit; Ollama does **not** reject an over-long prompt: it cuts it silently (see [Prompts that are too long](#prompts-that-are-too-long)) |

Model tags are config, not code.

### Free memory: one PC per group

For desktop PCs that also play games or encode video. With `memory` set, the PC of a group is asked for its free memory right before each call, and only a PC with room gets it:

```yaml
groups:
  medium:
    context_tokens: 16384
    concurrency: 1
    memory:
      url: "http://192.0.2.10:8765/"     # a small server on that PC, not the model server
      min_available_mb: 16500            # to load the model
      min_available_loaded_mb: 3500      # while it is loaded already
      min_swap_free_mb: 0
      required: true                     # no answer: do not use this group
```

- The answer is `{"mem_available_mb": N, "swap_free_mb": N, "swap_total_mb": N}`, and `"model_loaded": 1` or `0` if the PC knows it. The ClaudeBox `claudebox-offload` plugin ships such a server.
- The groups keep the order of `models.*` or `router.effort`. The first one with room gets the job; a 429 or 5xx from the gateway means that its PC is not free, and the next one is tried. The later rounds and the review stay with the PC that has the model loaded.
- A PC that is off costs 2 seconds, once per job. When none is free, the job is `busy` with "no model PC is free" and what each one said.
- `OFFLOAD_GROUP_MEMORY` (JSON, `{"medium": {"url": ..., "min_available_mb": ...}}`) sets the same for whoever starts the process; it wins over the file.

### Shared limit across sessions (optional)

`max_agent_slots` counts per process, and every Claude session starts its own process. To enforce one total across sessions, run a lease service that follows [docs/LEASE-API.md](docs/LEASE-API.md) and set `lease.url`. A job then asks for a lease before its first model call and releases it afterwards. If the service says there is no capacity the job returns `busy`; if it cannot be reached the job runs under a local limit of one slot per process and the result is marked `unbudgeted` (or returns `busy`, with `lease.required`). A rejected token (401, 403) fails the job, so revoking a token stops that machine. The lease is renewed while the job runs, given back when it ends or is cancelled, and when the service names a group the job uses only that one. Critic calls are not covered by the lease. A gateway-side limit (a parallel-request limit per virtual key and per deployment in LiteLLM) works without this client.

### Gateway and per-user tracking

Run LiteLLM and Open WebUI on a machine that is not one of the model servers. `deploy/litellm.config.yaml` lists one model group per server class, stores spend logs and keys in Postgres (`DATABASE_URL`), and maps the `X-OpenWebUI-User-Email` header to a LiteLLM customer. `deploy/open-webui.env` turns on `ENABLE_FORWARD_USER_INFO_HEADERS` so each person's chats show up as their own row on the LiteLLM Logs page. Create a dedicated virtual key for Open WebUI and one per offload-mcp host; never hand out the master key. Step by step, including the verification curl: [deploy/README.md](deploy/README.md).

Agents use the same gateway. Each offload-mcp call sends `x-litellm-end-user-id` (`offload@<hostname>` by default), `x-litellm-spend-logs-metadata` and `x-litellm-tags: offload,<task>,<stage>`, so agent traffic is separable from human traffic. offload-mcp cannot see human load, so it infers it from observed throughput and caps itself at `max_agent_slots` per process. If the gateway is down, jobs return `busy` and the orchestrator falls back to cloud. Full spec and rollout phases: [docs/PLAN.md](docs/PLAN.md).

## Orchestrator integration

The step-by-step brief for the orchestrating agent (bring-up phases, measurement, redo tracking) is in [docs/HANDOFF.md](docs/HANDOFF.md). The short version for your `CLAUDE.md`; keep it stable, since edits break prompt caching:

```markdown
## Offloading to local models
- Docs phases (README, guides, changelogs, comments/docstrings) go to `offload_edit` with task="docs".
- Pass **paths, never file contents**. Put source-of-truth files in context_paths.
- Set `fallback_model` to the cloud model the job needs (haiku: mechanical, sonnet: needs judgement, opus: hard). With effort routing it also picks the local tier.
- The brief must be self-contained: goal, audience, what to change, what not to touch, facts to use.
- Batch: one docs job per feature merge, not per change.
- On `done`: read `summary` + `diffstat`, then `git diff` only the flagged hunks. Fix or reject, then commit.
- On `done` with `critic_skipped: true`: no local critic reviewed it, so read the full diff.
- On `busy`: spawn a cloud subagent with the same brief. Don't wait or poll.
- On `failed` with retryable=true: retry once, then use the cloud subagent. Never loop.
- On `failed` with retryable=false: read `reason`, fix the precondition, or use the cloud subagent.
```

## Prompts that are too long

**Ollama does not refuse a prompt that is longer than the context window.** Measured on Ollama 0.40.25 with a model set to 16384 tokens context, on `/api/chat` and on `/v1/chat/completions` alike: the server answers HTTP 200 with a normal-looking answer and no warning, and part of the prompt is missing. One 24,669-token message was cut to 8,194 tokens (its start was lost); with many messages the oldest were dropped until the rest fitted (15,653 left). The prompt token count in the reply is taken after the cut. A draft written from half a file is bad; a critic that never saw the text and answers `[]` is worse. LiteLLM does not add a check by default. offload-mcp therefore protects itself in two places:

1. **Before the call**, every call (first draft, every retry round, whose prompt grows by the error list, and the critic) is checked against each group's `context_tokens`: the estimated prompt, plus the expected answer, plus `context_reserve_tokens` (for the system prompt and a model's thinking) must fit, or the group is not used. The estimate is deliberately on the high side, but it is not always high (`router.dense_estimate`, on by default; in a second live test it was 1.15 to 1.3 times high for text and code, and up to 4% LOW for numeric CSV data and for a diff of numbers; the reserve covered it, and only a small window with little spare room would not): letters and spaces count `1/chars_per_token` (3.5) token each, an ASCII digit 1 token (Qwen-family tokenizers split every number into single digits; confirmed with the published Qwen3 `tokenizer.json`), ASCII punctuation 0.7, any non-ASCII character 1 token, and a long space-free run with at least 10 % digits (hex, UUIDs, base64, hashes) 0.9 per non-digit character. Measured against the Qwen3 tokenizer on random samples of 35 to 40 KB, the estimate came out at 1.00x of the true token count for digits, 0.99x for a CSV of decimals, 1.09x for hex, 1.24x for base64, 1.07x for UUID lines, 1.05x for log lines, 1.18x for minified JSON and 1.77x for Japanese (the old estimate: 0.29x, 0.29x, 0.32x, 0.39x, 0.32x, 0.37x, 0.47x, 0.51x). Ordinary text and code come out 1.3x to 1.4x too high on purpose (this repository's Python 1.40x, YAML 1.31x, Markdown 1.31x, German 1.55x; old: 1.15x, 1.12x, 1.11x, 1.24x), so they lose a little capacity; it is the price of not under-counting the dense kinds. The check cannot know the tokenizer of your model: a model that groups digits (some Llama-family tokenizers take three at a time) is over-counted, a model with a poorer tokenizer for some text may still be under-counted. Set `dense_estimate: false` for the old plain length / `chars_per_token`. Groups without `context_tokens` have no check: a warning is logged once at start and `offload_status` lists them under `no_context_limit`. Give every group its `context_tokens`.
2. **After the reply**, when the usage block is there, the reply is discarded (never applied, never counted as a critic pass) if
   - the prompt token count is below what the text sent can possibly hold (the characters, runs of one repeated character counted as two, divided by `router.cut_min_chars_per_token`, default 6; real text is 2 to 5 characters per token, and the template around the messages only adds tokens, so a short prompt does not trip it), or
   - prompt plus completion tokens reached the group's `context_tokens` (the start may have shifted out while writing), or
   - the prompt as counted leaves less room than the answer needs (a server cuts down to just under the window, so a small cut shows up this way).

   Prompt tokens a gateway reports apart from `prompt_tokens` are added first: the largest of `prompt_tokens_details.cached_tokens`, `cache_read_input_tokens`, `prompt_eval_cached_count` and `cache_creation_input_tokens` (the same number may appear under two names, so they are not summed), and only when that figure is larger than `prompt_tokens`; otherwise it is taken to be inside it already, because adding it again would hide a cut. If a gateway keeps a smaller cached figure apart, the count stays low and the result is a false alarm (one job), never a hidden cut. A discarded reply moves the call on to the next allowed group, like a "does not fit" answer, and when none is left the job is `failed` (`retryable: false`) with the reason; a discarded critic reply gives `critic: skipped` with the usual loud warning. It never starts a cooldown. A false alarm costs one job (cloud fallback), a miss costs correctness, so the thresholds lean to alarming. `cut_check: false` switches the check off.

**What stays unprotected:** replies without a usage block (recorded as null tokens; the check cannot compare anything, and a warning is logged); a group without `context_tokens` for rules 2 and 3 and for the pre-send check (rule 1 still applies); text whose true size is over the window but whose estimate is not (the tokenizer of the model is not known, see above; rule 1 cannot help there, because a cut to about half the window is only seen when the text has more than about 3 characters per token, so for dense text the estimate before the call is the only protection); a cut that leaves the count above all three limits (for instance a server that cuts the prompt and also reports the full count); and a `context_tokens` that is larger than the context the server really runs with. Keep `context_tokens` equal to `OLLAMA_CONTEXT_LENGTH` (or the model's `num_ctx`). A canary (a marker the answer must repeat) was not added: it would change the answer format of both stages (the critic must return only JSON), it only notices a lost start, and a small model that drops or rewrites it would raise false alarms that cannot be measured without real servers.

**Making the server refuse instead.** `groups.<name>.extra_body` (merged over `gateway.extra_body`) sends a request field to one group. Ollama's native API has a `truncate` field on `/api/chat` (`truncate: false` keeps every message). Set it on the gateway, so that every client is covered: `extra_body: {truncate: false}` under the deployment's `litellm_params` (`deploy/litellm.config.yaml`). Seen on a live LiteLLM with `ollama_chat/` and Ollama 0.40.25: the field arrives at the top level of the `/api/chat` request, an over-long prompt gets HTTP 400 at once, with and without streaming, and the server takes the next request normally. `truncate: false` alone was tested through a separate test LiteLLM on Ollama 0.40.25 with one long message and with many messages, each with and without streaming: all got HTTP 400 on two servers, and a short request right after worked. offload-mcp recognises that 400 and tries the next group. Do not add `shift: false` for now: on Ollama 0.40.25 a request with an image plus `shift: false` crashed the whole Ollama server (seen twice on a live server; text requests were fine). Without it Ollama may shift the context window while an answer is written, dropping the oldest tokens; the reply is then discarded by the check after the reply (prompt plus completion tokens reached `context_tokens`), whatever its `finish_reason`. Not checked: later Ollama versions (the crash may be fixed there), and the same field sent by a client through `groups.<name>.extra_body`, and other versions. A text-only model answers a request that contains an image with HTTP 400 when `truncate` is false (reported by the owner's live deployment; not measured here). Ollama's `/v1/chat/completions` does not read `truncate`. Without `shift: false`, Ollama may drop the older half of the context while a long answer is written, with HTTP 200 and no notice. offload-mcp discards such a reply (the check after the reply); a chat UI on the same gateway has no such check, so there the model can lose track of the earlier conversation unnoticed (the text already written stays). How often this happens was not measured. LiteLLM's `enable_pre_call_checks` can refuse a too-long prompt before the call, but only for a deployment whose `model_info` sets `max_input_tokens`, counts input with LiteLLM's default tokenizer (not the model's) and does not count the answer; treat it as an extra, not a replacement for the checks above.

## Replies that end badly: thinking models, empty and cut-off answers

First live test (a small thinking model behind LiteLLM and Ollama): the gateway returns the model's thinking in `message.reasoning_content`, apart from `message.content`, and counts the thinking in `completion_tokens`. The `usage` block had only `prompt_tokens`, `completion_tokens` and `total_tokens` (no cached field, also on an identical repeat). What offload-mcp does with such replies:

- **`finish_reason: "length"`** (the model ran out of room, usually while thinking, in one run 6,860 tokens for a 5 KB file): the reply is discarded, the next group is tried, and the reason says "ran out of room ... thinking included". It is checked before the cut-prompt rules 2 and 3, so an intact prompt is not reported as a cut one; the "fewer tokens than the text holds" rule still applies, so a really cut prompt that also ends with `length` is still caught. It starts no cooldown. If every group ends this way the job is `failed`, not retryable.
- **Empty `content`** (the text, if any, sits only in `reasoning_content`): its own reason ("empty answer ... reasoning_content, which is never used as an answer"), next group. Reasoning text is never parsed as an answer.
- **Chatter before the first FILE block** ("Understood, here is the file:") is ignored when the blocks are complete and valid. Text between blocks or after the last one is still rejected, because it can be the rest of a block that an `<<<END>>>` line inside the file closed early. The retry feedback says that only FILE blocks and one SUMMARY line may be sent.
- **HTTP 408** (a server too slow): tried on the next group; `failed` and retryable when none is left; no cooldown. 401 and 403 stop the job.
- **Mixed failures** (one group busy, another out of room, another erroring) give one reason that names every group and what happened to it. Only a 429/503 starts a cooldown.
- **Damage outside the change**: see the next section.

## Only the change is kept

A model returns whole files, and copying is where it does damage: non-breaking spaces become ordinary ones, a blank line appears at the end, untouched lines are wrapped anew, the line that frames the file in the prompt (`=== END TARGET FILE ===`) ends up in it. Before a draft is validated, reviewed or written, `offload_mcp/keep.py` compares it with the original:

- Every difference that is only white space, special spaces, line wrapping or the end of the file is put back to the original, outside the lines whose words changed. In a changed line, special spaces are put back too; ordinary ones, columns that moved with the edit and the wrapping of the changed paragraph stay as the model wrote them.
- Indentation stays when a run of lines moved right beside a change (a block put inside an `if`). Elsewhere it is put back.
- Line ends (LF or CRLF), the byte order mark and a missing final line break stay as they were. A file with both kinds of line end is refused before any call.
- The framing lines are removed from the start and the end of the answer. One in the middle, or a file that has such lines itself, is refused.
- **What is not certain is not written.** Words put in exactly where a non-breaking space was, a lone change of indentation in Python or YAML, tabs swapped for spaces around the edit, or a file indented anew: the reason goes back to the model for the next round, and the job fails with it if that does not help. An answer that changed nothing but white space fails at once, so white-space-only edits cannot be offloaded.

`restored` in the result says how many places were put back per file.

**Limiting thinking and output.** There is no default `max_tokens`: a limit such as 4096 would break larger files, and the right value depends on the file sizes and on the model. Set one per group when a model thinks too long: `groups.<name>.extra_body: {max_tokens: 8192}`. Thinking counts towards `max_tokens`, so give it room for the thinking plus the whole file. A run that hits the limit ends with `finish_reason: "length"` and is handled as above. Some servers can switch thinking off with a request field (look up the field for your server and model, for example a `think` flag for Ollama models); that is also a per-group `extra_body`. `groups.<name>.extra_body: {think: false}` worked through LiteLLM's `ollama_chat/` (the reply's `reasoning_content` stayed empty) and made drafts 2 to 5 times faster with the thinking model tested, with no worse drafts in a small sample (9 jobs; not a proof). Switching it off has a price: **a quiet critic is no evidence.** With thinking off, the critic found nothing, also on a documentation edit that had lost a sentence; with thinking on it flagged that edit. So read the whole diff of prose edits. A critic group with thinking on (a second group name for the same server) is an option; not tested. With thinking on, plan for a few hundred tokens of thinking even for a tiny edit and for an empty critic answer, and keep `router.context_reserve_tokens` at 1500 or more.

## Security model

- **Sensitive-path deny-list.** The server reads files itself, so Claude's own read restrictions do not apply to it. Paths in `paths` and `context_paths` are checked against a deny-list (on by default: `.env*`, `*.pem`, `*.key`, `id_*` keys, `secrets/`, `.ssh/`, `.aws/`, credentials files, `*.tfstate` and similar; `*.example` templates are exempt). It is applied after `..` is folded and after symlinks are resolved, so a link named `notes.md` that points at `.env` is refused. The job fails before anything is read, naming each refused path. Add patterns with `pipeline.deny_paths`. Hard links are not detected.
- **Path allowlist.** The model may only write files listed in `paths`. Absolute paths, `..` escapes, symlink escapes and anything under a `.git` (also behind a link) are rejected, and so is any file the model returns that is not listed. A target may not be a link or lie behind one. A context file may be a link only if the file it leads to is listed too. Files over `max_file_bytes` and binary files are refused.
- **What gets executed.** Only an in-process `py_compile` on `.py`, `bash -n` on `.sh`, and `<cmd> --help` for commands you explicitly list in `allowlisted_commands` (empty by default). Model output is never run.
- **Git.** offload-mcp never commits or pushes. It refuses to run on a protected branch (`main` and `integration` by default; names or patterns), and when the target paths have uncommitted changes, are git-ignored, or are marked `skip-worktree` or `assume-unchanged`: git would have no copy of what gets replaced. Git-ignored context files are refused as well, since they are often private; `pipeline.allow_ignored_context: true` allows them. `mode="patch"` leaves the working tree untouched.
- **Secrets and network.** No Anthropic API key is held; cloud fallback is done by the orchestrator. The LiteLLM virtual key is read from an environment variable named in the config, never stored in the config file or logged. Firewall Ollama ports to the gateway; give each offload-mcp host its own virtual key. Optionally also put a key-checking proxy in front of every model server (a deliberate choice of the owner, in addition to the firewall; `deploy/README.md`). Keep model server addresses stable: if one changes, the server looks offline.
- **Residual risk.** Plausible but wrong text can pass both local checks. That is why commands, config and hardware-sensitive content are always flagged for cloud review, and why you should review the flagged hunks rather than skim them. Repo files are treated as untrusted input to the model, but prompt injection is not fully solvable; the allowlist limits what it can touch.

## Limitations and status

Early software (v0.1).

- **Nothing has been tested on real servers.** All tests use a fake gateway (`httpx.MockTransport`) and hand-written responses that follow the documented shapes of LiteLLM and Ollama replies (`tests/test_realistic.py`); none were recorded from a live system. Not yet verified against real hardware: the real `usage` block and `x-litellm-*` headers, the 429/503/`Retry-After` behaviour under load, how an over-long prompt is handled by servers other than Ollama (Ollama cuts it silently unless told to refuse; a refusal is recognised by the context-window error text, matched by pattern), and the cut-prompt check against a live system (its thresholds come from measured cuts, not from a recording), Qwen3 `<think>` output as the servers really emit it, the measured speeds, `user_header_mappings`, and the lease client against a real service (only a fake one exists).
- A file that contains the answer format itself (a line `<<<FILE ...` or ending in `<<<END>>>`, as in this project's own sources) cannot be edited; the job fails and says so.
- The one-job-per-file rule holds inside one process. Two sessions that finish at the same moment are caught by the comparison before writing, except within the last few milliseconds.
- A request that is cancelled in the instant the files are being written still leaves the edit in the working tree.
- Size routing uses a character-count estimate of tokens (`chars_per_token`, with a higher count for punctuation and non-ASCII text), not a tokenizer; it can come out slightly low for numeric data. The check for a cut prompt is only as good as the usage block of the server; see [Prompts that are too long](#prompts-that-are-too-long).
- **Free memory on a model server is only checked with `groups.<name>.memory`** (see [Free memory](#free-memory-one-pc-per-group)). Without it, keep other heavy work off a server while a model loads, or load models ahead of time.
- Prompts have not been tuned on real Qwen output. Check the first drafts carefully.
- The `streamable-http` transport has not been exercised.
- The `--help` flag check is off until you allow-list commands.
- Code edits (`task="code"`) are the second priority after docs; track the redo rate before relying on them.

## Development

```bash
git clone https://github.com/CodyRWhite/llm-offload.git && cd llm-offload
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
pytest
```

Tests fake the LiteLLM gateway, so no network or GPU is needed. Work on a `feature/<topic>` branch and merge into `integration`.

## Branching and pull requests

```
feature/* | fix/* | docs/* | chore/* | ci/*  →  integration  →  main
```

- Work happens on topic branches that merge into `integration`. `main` only accepts pull requests **from `integration`**.
- Every PR runs **CI**: the test matrix on Python 3.10–3.13 against `mcp` 1.x and 2.x, a stdio smoke test, and a build of the dist and the image.
- Every PR also runs **PR checks**:
  - The branch flow above is enforced.
  - PR titles must use [Conventional Commits](https://www.conventionalcommits.org/) (`feat(router): …`).
  - Dependency review fails on high-severity advisories.
  - On PRs into `main`, a warning appears if the package changed without a version bump.
- Branch rules are kept as code in [`.github/rulesets/`](.github/rulesets):
  - `main`: no direct pushes, force-pushes or deletion. Merges go through a PR with all checks green.
  - `integration`: no force-pushes or deletion.
  - `v*` tags: immutable.

  Apply or update them with (repo admin):

  ```bash
  for f in .github/rulesets/*.json; do
    gh api -X POST repos/CodyRWhite/llm-offload/rulesets --input "$f"
  done
  ```

## Releasing

1. On a topic branch, bump the version in `pyproject.toml` and `server.json` (CI fails if they disagree). Merge into `integration`.
2. Tag the `integration` commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.
3. Open a PR from `integration` to `main` and merge it once the checks are green.

The `v*` tag triggers `.github/workflows/release.yml`. It checks that the tag matches both version files and that the commit is on `integration`, then reruns CI. After that it:

- builds the sdist and wheel,
- pushes `ghcr.io/codyrwhite/llm-offload` for amd64 and arm64,
- creates the GitHub Release, marked as a pre-release while the version is 0.x,
- publishes to **PyPI** (trusted publishing) and the **MCP Registry** (`io.github.codyrwhite/llm-offload`, GitHub OIDC).

The PyPI and MCP Registry steps run only after this one-time setup:

1. On PyPI, add a [pending trusted publisher](https://docs.pypi.org/trusted-publishers/adding-a-publisher/) with project `llm-offload-mcp`, owner `CodyRWhite`, repository `llm-offload`, workflow `release.yml`, and environment `pypi`.
2. Create the environment and turn the steps on:

   ```bash
   gh api -X PUT repos/CodyRWhite/llm-offload/environments/pypi
   gh variable set PYPI_ENABLED --body true --repo CodyRWhite/llm-offload
   ```

## Sponsor

This project exists because I wanted my own GPUs to do the boring work. If it saves you tokens and you would like to see it kept maintained, sponsorship helps cover GPU hardware time for testing against real models and the ongoing maintenance of the project. Thank you either way for using it and for the bug reports.

<p align="center">
  <a href="https://github.com/sponsors/CodyRWhite"><img src="https://img.shields.io/badge/Sponsor-CodyRWhite-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white" alt="Sponsor CodyRWhite on GitHub Sponsors"></a>
</p>

## License

[MIT](LICENSE)
