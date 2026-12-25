# LLM Offload — Plan & Spec

Goal: cut cloud (Claude) token spend by handing bounded, low-risk work (docs first, simple code edits second) to the local Qwen models on a pool of home or lab servers of different sizes, with capacity-aware fallback to cloud and per-job savings telemetry.

## 1. Architecture

```
                         ┌──────────── cloud ────────────┐
                         │ Claude orchestrator (Sonnet    │
                         │ default, Opus on demand)       │
                         └──────────────┬────────────────┘
                                        │ MCP (stdio, local)
                         ┌──────────────▼────────────────┐
  orchestrator machine   │ offload-mcp                    │
                         │  router → pipeline → validate  │
                         │  → critic → retry → telemetry  │
                         └──────────────┬────────────────┘
                                        │ OpenAI-compatible API (LAN)
  Open WebUI (humans) ─────────►┌───────▼───────┐
                                │ LiteLLM       │  one model group per size, spend logs (Postgres)
                                └──┬─────┬─────┬┘
                             ┌─────▼──┐ ┌▼─────┐ ┌▼───────┐
                             │ small  │ │medium│ │ large  │
                             │ Ollama │ │Ollama│ │ Ollama │
                             └────────┘ └──────┘ └────────┘
```

- **Agents and humans share one front door.** offload-mcp → LiteLLM → nodes, alongside Open WebUI → LiteLLM → nodes. offload-mcp never talks to an Ollama node directly.
- LiteLLM picks the server inside a model group and returns which one served the call in `x-litellm-model-api-base`. Token counts come from the response `usage` block.
- Every agent call carries `x-litellm-end-user-id`, `x-litellm-spend-logs-metadata` (job_id, task, stage, round, fallback_model) and `x-litellm-tags`, so offload work appears in LiteLLM's spend logs next to per-user Open WebUI traffic.
- offload-mcp can't see server load directly, so it infers it from observed throughput per model group and caps itself at `max_agent_slots` per process (and at each group's `concurrency`) to leave headroom for people. An optional lease service (docs/LEASE-API.md) can make the limit shared across sessions.
- **Effort routing.** The job's `fallback_model` can also pick the local tier (`router.effort`, section 4). Claude itself stays on its own plan; the mapping lives in offload-mcp because only it knows each group's context size and the job's size, so LiteLLM keeps plain named groups (no Claude model names as aliases). Pointing Claude Code itself at the gateway is not part of the plan: Anthropic's documentation says it does not support routing Claude Code to non-Claude models through a gateway, and Remote Control does not work with a custom `ANTHROPIC_BASE_URL`.
- The cloud fallback is done by the **orchestrator** (spawn a Haiku/Sonnet subagent with the same brief), so it runs on the Claude plan. offload-mcp never holds an Anthropic API key, only a LiteLLM virtual key.

## 2. Servers (a pool of different sizes)

The pool has two or three servers of different sizes, described as named groups (`small`, `medium`, `large` in the examples). Each group has its own context size, largest file, concurrency and speed (the `groups:` block in the offload config) and its own model group in LiteLLM. Do not put unequal servers in one least-busy group: the slow one would get as many jobs as the fast one; servers of equal size and the same model go in **one** LiteLLM group with `least-busy`. With only two servers of nearly the same size, or no large one, leave `opus` empty in `router.effort` so such jobs stay in the cloud. Set the context size on each server; models return **whole files**, so the prompt plus a full copy must fit, and **Ollama does not reject a too-long prompt: it cuts it silently** (HTTP 200, part of the prompt missing, prompt count taken after the cut; measured on Ollama 0.40.25). Size routing (step 4) and the check after the reply (step 7a) exist because of that.

`deploy/ollama.env` (an example for one server; tune it per size):

| Var | Value | Why |
|---|---|---|
| `OLLAMA_HOST` | `0.0.0.0:11434` | LAN access (firewall to the gateway host only) |
| `OLLAMA_MAX_LOADED_MODELS` | `3` | models kept resident (a small GPU: `1`) |
| `OLLAMA_KEEP_ALIVE` | `-1` | never unload |
| `OLLAMA_NUM_PARALLEL` | `2` | start low; keep equal to the group's `concurrency` |
| `OLLAMA_MAX_QUEUE` | `4` | fail fast with 503 instead of queueing deep |

Models: `qwen3-coder-next` (MoE, fast — default for docs and code), `qwen3-coder:30b` (MoE, code fallback), `qwen3:32b` (dense, slow — critic only). Verify exact tags with `ollama list`; they are config, not code.

LiteLLM and Open WebUI run on a small host that is not one of the model servers (avoids CPU/RAM contention with the models). `deploy/litellm.config.yaml` lists one model group per server class, backed by Postgres for spend logs, virtual keys and per-user tracking. See `deploy/README.md`.

## 3. MCP tools

| Tool | Purpose | Returns (kept small — every byte is cloud tokens) |
|---|---|---|
| `offload_status()` | cheap capacity check | `gateway_reachable`, `inflight`/`slots`, `cooldown_s`, per model group `tps` (null until known), `est_wait_s` and, for configured groups, `inflight`, `concurrency`, `context_tokens`, `max_file_bytes`; overall `local_available` |
| `offload_edit(task, brief, paths, repo, fallback_model, context_paths?, mode?, job_id?, max_wait_s?)` | run the pipeline | `status` (`done`\|`busy`\|`failed`), `job_id`, `summary`, `diffstat`, `flagged[]`, `patch_path`, `route`, `fallback_model`, `critic` (`ran`\|`skipped`\|`off`; `skipped` adds `critic_skipped`, `warning` and a summary prefix: read the full diff), `unbudgeted` when the lease service was unreachable |
| `offload_report(job_id)` | debug only | the full telemetry record |

- `fallback_model` (required): the cloud model you would run this job on yourself (and will, if this returns busy or failed). Cost baseline and, with `router.effort`, the tier picker (section 4). Validated: non-empty, at most 64 characters, `[A-Za-z0-9._:-]+`; anything else fails the job before any call. Recorded in telemetry, sent in the spend-logs metadata and echoed in the result.
- `task`: `docs` or `code`. Selects model preference list, validators and flag rules.
- `paths`: files the model may change (repo-relative). Anything outside is rejected. New files allowed only if listed.
- `context_paths`: read-only files given to the model as source of truth.
- Both lists go through a **sensitive-path deny-list** (on by default; `.env*`, key files, `secrets/`, `.ssh/`, credentials and similar; extend with `pipeline.deny_paths`). The server reads files itself, so Claude's own read restrictions do not apply. Symlinks and `..` are resolved before matching, and every refused path is named in the `failed` reason.
- Line endings, BOM and the final newline of each existing file are kept; models see and return LF text.
- `mode`: `write` (default — edits written to the working tree, **not committed**) or `patch` (write `.offload/patches/<job_id>.patch`, tree untouched). The orchestrator reviews and commits; offload-mcp never commits or pushes.
- Precondition: the repo is on a branch that is not in `protected_branches` (names or patterns such as `release/*`; default `main`, `integration`) and target paths have no uncommitted changes, are not git-ignored and are not links. Git-ignored context is refused unless `pipeline.allow_ignored_context` is on. The targets are compared with the disk again right before writing. Otherwise `failed` with the reason.

## 4. Router

LiteLLM chooses the server inside a model group, so the router does admission control and size routing:

1. **Cooldown.** If the gateway recently answered 429/503 (or was unreachable), new jobs return `busy` immediately until `cooldown_s` (default 30 s, or the gateway's `Retry-After` if longer, capped at 300 s) has passed. No queueing during a cooldown.
2. **Lease (optional).** With `lease.url` set, the job asks the lease service for a shared slot before its first call and releases it afterwards (docs/LEASE-API.md). The request lists only groups that fit, a granted group is binding, and the lease is renewed while the job runs. No capacity: `busy`. Token rejected (401, 403): `failed`. Service unreachable: run under a local limit of `lease.fallback_slots` (default 1) and mark the job `unbudgeted`, or return `busy` with `lease.required`.
3. **Effort (optional, `router.effort`).** The job's `fallback_model` is matched to a label: the plain name, or a full model ID that holds exactly one label as a whole word part (`claude-haiku-x-y`); no match or two matches means no effort. A matched label's group list (best first) **replaces** `models.draft.<task>` for that job, choice and order; a task whose own list is empty stays disabled. The critic list is unchanged. An empty list means never local: `busy` at once (reason: do it yourself), no call, no lease, no cooldown. Every later step still applies to each listed group, and the order of the effort list wins over `route: smallest_fit` (which only orders jobs without one). If no listed group can take the job it is `failed` (too large) or `busy` (too slow or full) as usual, never a weaker tier. Names must exist under `groups:` when that block is present. Without the setting nothing changes.
4. **Size.** The prompt (brief, context, targets) plus a full copy of the targets, plus a reserve, is estimated in tokens (`chars_per_token` for letters and spaces; with `router.dense_estimate` an ASCII digit counts 1 token, punctuation 0.7, a non-ASCII character 1 and a long digit-bearing run such as hex, a UUID or base64 0.9 per character), and the same check runs before every call, also each retry round and the critic. Groups whose `context_tokens` or `max_file_bytes` are too small are dropped. With `router.route: smallest_fit` the rest are tried smallest first, otherwise in the configured order. With an effort list only its groups are considered. None fit: `failed`, not retryable, no call made (for the critic: skipped, with the warning). A group without `context_tokens` is never filtered: a warning at start and `no_context_limit` in `offload_status`.
5. **Slots.** A global limit `router.max_agent_slots` (default 4) of concurrent gateway calls per process, and each group's `concurrency`. Full → wait up to `queue_wait_s` (default 0), then `busy`.
6. **Estimate.** `est_wait_s = waves × output_tokens / tps[group]`, where `output_tokens` is the job's own expected reply (a draft is about the size of its files, at least `min_sample_tokens`; the critic and calls without a size use `expected_tokens[task]`). `tps` per group is an EWMA of `completion_tokens / duration` (from `x-litellm-response-duration-ms`, else wall time; when the reply has no `usage`, tokens are estimated from the text length). The first value comes from `groups.<name>.tps` or `router.default_tps`; **a group with no known speed starts usable (estimated wait 0)** and its speed is learned from replies of at least `router.min_sample_tokens`. One sample can make a group look faster than its seed but never slower (it takes two to lock a group out, because a first reply may be mostly prompt reading or model loading). A learned speed that keeps a group out of the configured `router.max_wait_s` with an empty queue is forgotten after `router.relearn_after_s`, when a job asks; a caller's own smaller `max_wait_s`, a long queue and `offload_status` never delete it. Human load shows up as lower `tps`.
7. **Admit.** Groups whose estimate is within `max_wait_s` stay in the list. None left → `busy` with `reason` and `best_est_wait_s`.
7a. **Cut prompt.** After each reply with a usage block, the reply is discarded when the prompt token count is below what the text can hold (`router.cut_min_chars_per_token`, default 6), when prompt plus completion reached `context_tokens`, or when the counted prompt leaves no room for the expected answer. Cached tokens reported apart are added (the largest cached figure, only when larger than the prompt count). A reply that ended with `finish_reason: length` skips the window rules (they would blame an intact prompt for a long run of thinking); it is reported as "ran out of room" instead, discarded, and the next group is tried. An empty `content` (text only in `reasoning_content`) is discarded the same way with its own reason. A cut is treated like a "does not fit" answer (next group; none left: `failed`, not retryable; critic: `skipped`), never starts a cooldown, never counts as a critic pass. No usage block: not protected. `groups.<name>.extra_body` passes server options per group. See README, "Prompts that are too long".
8. **Group choice.** Try the first admissible group. A 429/503 or a prompt that does not fit the group's context (400/413 naming the context window) moves to the next group. A 5xx or unreadable reply from one group also moves to the next group (another group is served by other deployments) and is not a capacity signal, so it does not start the cooldown. An HTTP 408 (server too slow) is treated like a 5xx. All exhausted: any 429/503 among them → cooldown (the only signal that starts one) and `busy`; otherwise `failed`, with a reason that names every group and what happened to it; `retryable: true` only when a group failed on an error (5xx, 408, unreadable reply), not when replies were discarded for length, emptiness or a cut.
9. **Errors.** Connection errors and timeouts mean the gateway is down: `busy` if the job has made no call yet, otherwise `failed` with `retryable: true` (cloud fallback); either way, cooldown. Any other 4xx (401, 403, bad request) is `failed`, `retryable: false`, with the response body truncated in `reason`. There are no cross-server retries; LiteLLM handles those.

`offload_status()` also shows the `router.effort` mapping when it is set. It adds a cheap `GET {gateway.url}/health/liveliness` (2 s timeout) to the slot, cooldown and per-model numbers.

## 5. Pipeline (all on the LAN, through the gateway)

1. **Draft** — prompt = system rules + brief + context files + target files. Model returns every changed file in full between `<<<FILE path>>>` / `<<<END>>>` markers. Full files (not diffs) because small models produce broken diffs; local tokens are free. offload-mcp computes the diff itself.
2. **Validate** — deterministic code, no LLM:
   - Hard errors (trigger retry): file outside `paths`, unparsable output, unbalanced code fences, `.py` fails `py_compile`, `.sh` fails `bash -n`, `.json`/`.yaml` fails to parse, file shrank > 60 % for `docs`.
   - Warnings (become flags): relative Markdown link targets missing, backticked repo paths missing, first word of a shell command in a code block not found in repo or on `PATH`, CLI flags not in `--help` output for allow-listed commands only.
3. **Critic** — second local pass (critic model) gets the context files + the diff and returns JSON issues `{file, quote, issue, severity}`. `high` → one more draft round with the issues fed back; others → flags.
4. **Retry** — hard errors or high-severity issues loop back to Draft with the error list, up to `max_rounds` (default 3). Out of rounds → `failed`, nothing written. Every round starts again at the first admissible group: a group that fails the format or validation checks is not skipped in the next round (the group fallback in section 4 and 8 is for call failures, not for bad drafts). Chatter before the first FILE block is not an error; text between or after blocks is.
   Trailing blank lines that the draft dropped are restored from the original before the diff is made.
5. **Flag** — always flag hunks that touch code fences, shell commands, config blocks, or match `flag_patterns` (default: fan, pwm, rpm, curve, voltage, firmware, flash, eeprom, persistent, rollback, `rm `, `dd `, `sudo`). Plus every validator warning and critic issue. Each flag: `{file, hunk, reason}` where `hunk` is the `@@` header.
6. **Apply** — `write` or `patch` per `mode`.

The orchestrator then reads only `summary`, `diffstat` and the flagged hunks (`git diff -U3 -- <file>` and jump to the headers), and commits if satisfied. Accuracy-critical content (commands, hardware settings, rollback steps) is always flagged, so the cloud model always sees it.

## 6. Telemetry

One JSON record per job, sent to every configured sink (JSONL file by default, optional HTTP POST webhook). JSONL appends are locked so several processes may share one file; the HTTP sink sends `Authorization: Bearer <token>` when `token_env` names an environment variable that holds one. Records carry optional `project` and `session` labels (names only, from `telemetry.project` / `telemetry.session` or `OFFLOAD_PROJECT` / `OFFLOAD_SESSION`) and never contain briefs or file content. **Not** returned to the orchestrator beyond `job_id`.

```json
{
  "schema": 2, "job_id": "...", "ts": "...", "task": "docs",
  "route": "local|busy|failed|cancelled", "fallback_model": "sonnet",
  "effort": "sonnet",        // only when router.effort matched the label; the key is absent otherwise
  "node": "medium-host", "nodes": ["medium-host"], "model": "qwen3-coder-next",
  "litellm_call_ids": ["..."],
  "local": {"in": 0, "out": 0, "calls": 0, "rounds": 0, "secs": 0.0,
            "tps": 0.0, "by_stage": {"draft": {"in":0,"out":0}, "critic": {"in":0,"out":0}}},
  "call_log": [{"stage": "draft", "round": 1, "model": "...", "node": "medium-host", "model_id": "...",
                "duration_ms": 0, "call_id": "...", "in": 0, "out": 0}],
  "local_cache": {"read": null, "write": null},
  "counterfactual": {"model": "sonnet", "in": 0, "out": 0,
                     "cache_read": 0, "cache_write": 0, "est_cost_usd": null},
  "cloud_overhead": {"in_est": 0, "out_est": 0, "est_cost_usd": null},
  "est_savings_usd": null,
  "est_savings_tokens": 0,
  "flags": 0, "files": 0,
  "critic": "ran|skipped|off|null", "budget": "leased|lost|unbudgeted|null",
  "project": null, "session": null
}
```

- **Cost authority.** The dollar fields are a convenience estimate only. The authoritative cost calculation is done by the **orchestrator's nightly job**, from these records plus LiteLLM spend logs, joined on `job_id` (spend-logs metadata) or `litellm_call_ids`. Token fields are exact when the gateway returns `usage`.
- `node` is the node that served the first draft call (from `x-litellm-model-api-base`); `nodes` lists every node seen if calls landed on several. Both are null when the header is missing. `call_log` keeps per-call node, model id, duration and call id.
- Token counts come from the response `usage` block. If it is missing, the call's tokens are `null`, a warning is logged and the job still completes; totals and the counterfactual become `null` rather than guessing.
- `local_cache` is always `null`: the gateway doesn't report KV-cache hits. Local tokens cost nothing, so it doesn't affect savings.
- **Counterfactual** (what a cloud subagent would have spent), priced as the job's `fallback_model`, first successful draft round only (cloud wouldn't repeat the local model's mistakes):
  - `in = draft_in × tokenizer_factor × agent_turns`
  - `out = draft_out × tokenizer_factor`
  - `cache_read = cached_prefix_tokens × agent_turns` (subagent system prompt + tool defs, assumed warm)
  - `cache_write = cache_write_tokens` per job
- **cloud_overhead** — orchestrator's cost to call the tool and read the result, estimated as `len(args)/4` in and `len(result)/4` out. For real numbers, join on `job_id` with Claude Code OpenTelemetry (`CLAUDE_CODE_ENABLE_TELEMETRY=1`, token usage by type: input/output/cacheRead/cacheCreation).
- **Prices** in `config/prices.yaml` (USD per million tokens per model and token type, keyed by `fallback_model`). Prices ship empty — fill from the official pricing page; any missing price makes the dollar fields `null`, token fields still populate. On a Pro/Max plan the real currency is usage limits; dollars are a proxy.
- `effort` (the `router.effort` label that picked the groups) is an additive optional key, present only when the setting matched; consumers must ignore unknown keys, so the schema number stays 2. The same label goes in the draft calls' spend-logs metadata.
- Local models stay at $0 in LiteLLM by decision: no per-token prices on them. Savings come only from the orchestrator's nightly pulse.
- Busy and failed jobs are recorded too (`route`), so fallback rate is measurable.

## 7. Orchestrator integration (summary — full brief in HANDOFF.md)

- Main session on Sonnet; Opus only for hard design/debug.
- At a docs (or simple code) phase: write a self-contained brief → call `offload_edit` with **paths, never contents**, and `fallback_model` set to the cloud model the job needs (it also picks the local tier when `router.effort` is set).
- `done` → review flagged hunks → commit. `busy`/`failed` → spawn Haiku/Sonnet subagent with the same brief.
- Batch docs per feature merge, not per change. Keep CLAUDE.md and the brief template stable (prompt caching).

## 8. Rollout

| Phase | Do | Exit when |
|---|---|---|
| 0 Servers | Apply `ollama.env` (tuned per size) on each server, set each server's context size, pull models, `ollama ps` shows them resident | all servers answer `/api/ps` |
| 1 Gateway | Postgres + LiteLLM + Open WebUI on the gateway host per `deploy/README.md`; virtual keys; Open WebUI on its own key | chat works through gateway; each group answers and its context limit is real; Logs page shows per-user rows |
| 2 MCP via gateway | `offload.yaml` pointing at LiteLLM with this host's virtual key, register in Claude Code, scratch repo | verification curl shows `usage` and `x-litellm-model-api-base`; 5 docs jobs `done`, flags sensible |
| 3 Load | tune `max_agent_slots`, per-group `concurrency` and `NUM_PARALLEL`; run parallel jobs | jobs land on the groups that fit their size; busy fallback observed once; offload rows tagged in spend logs |
| 4 Orchestrator | roll in per HANDOFF.md, passing `fallback_model` chosen by the effort the job needs (and `router.effort` set, if wanted) | docs phases route through offload |
| 5 Measure | 2 weeks of telemetry; nightly job joins records with spend logs | savings and fallback/redo rate known; decide on code tasks |

Track the **redo rate** (jobs `done` locally that the orchestrator then had to redo in the cloud). If it's high for a task type, that task type isn't saving money — turn it off in config.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Plausible-but-wrong docs pass both local passes | deterministic checks + always-flag rules; cloud reads every flagged hunk |
| Human chat slowed by agents | `max_agent_slots` cap; lower if people notice; per-group `concurrency` keeps room on every server |
| Gateway host down | it is now on the agent path too: offload-mcp returns `busy` (cooldown, no retries pile up) and the orchestrator falls back to a cloud subagent; Open WebUI is down as well |
| Server down mid-job | LiteLLM routes around it inside a group; a 5xx from a whole group moves the job to the next group; if the gateway itself errors, `failed retryable` → cloud fallback |
| Missing `usage` or headers from the gateway | tokens/node recorded as `null` with a warning; jobs still complete; cost job skips null rows |
| Secrets read by the server itself | deny-list on `paths` and `context_paths` (default on, symlink and `..` safe); nothing refused is ever read |
| Prompt injection via repo files | model output only touches `paths` inside `repo`; nothing executed except allow-listed `--help`, `py_compile`, `bash -n` |
| Endpoint exposure | Ollama ports firewalled to the gateway host only (optionally also a key-checking proxy in front of each, an owner's choice); the gateway reachable from orchestrator machines and Open WebUI, authenticated by per-host virtual keys; no internet exposure |
