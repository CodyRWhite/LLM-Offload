# LLM Offload — Plan & Spec

Goal: cut cloud (Claude) token spend by handing bounded, low-risk work (docs first, simple code edits second) to the internal Qwen models on the DGX cluster, with capacity-aware fallback to cloud and per-job savings telemetry.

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
                         └───┬──────────┬──────────┬─────┘
                             │ Ollama native API (LAN)
                     ┌───────▼──┐ ┌─────▼────┐ ┌───▼──────┐
                     │ dgx1     │ │ dgx2     │ │ dgx3     │
                     │ Ollama   │ │ Ollama   │ │ Ollama   │
                     └───────▲──┘ └─────▲────┘ └───▲──────┘
                             └──── LiteLLM (least-busy) ◄── Open WebUI (humans)
```

- **Agents** reach the nodes directly through offload-mcp (native Ollama API gives exact token counts and timings).
- **Humans** reach the nodes through Open WebUI → LiteLLM (`least-busy`).
- offload-mcp can't see human load directly, so it infers it from observed throughput per node and caps itself at `max_agent_slots` per node to leave headroom for people.
- The cloud fallback is done by the **orchestrator** (spawn a Haiku/Sonnet subagent with the same brief), so it runs on the Claude plan — offload-mcp never holds an Anthropic API key.

## 2. Nodes (all three identical)

`deploy/ollama.env`:

| Var | Value | Why |
|---|---|---|
| `OLLAMA_HOST` | `0.0.0.0:11434` | LAN access (firewall to orchestrator + gateway only) |
| `OLLAMA_MAX_LOADED_MODELS` | `3` | keep all three models resident (128 GB unified) |
| `OLLAMA_KEEP_ALIVE` | `-1` | never unload |
| `OLLAMA_NUM_PARALLEL` | `2` | start low; bandwidth-bound box |
| `OLLAMA_MAX_QUEUE` | `4` | fail fast with 503 instead of queueing deep |

Models: `qwen3-coder-next` (MoE, fast — default for docs and code), `qwen3-coder:30b` (MoE, code fallback), `qwen3:32b` (dense, slow — critic only). Verify exact tags with `ollama list`; they are config, not code.

LiteLLM and Open WebUI run on a small VM off the DGX boxes (avoid a single point of failure and CPU/RAM contention). `deploy/litellm.config.yaml` lists every model × node with `routing_strategy: least-busy`.

## 3. MCP tools

| Tool | Purpose | Returns (kept small — every byte is cloud tokens) |
|---|---|---|
| `offload_status()` | cheap capacity check | per node: up/down, loaded models, in-flight, est. wait s; overall `local_available` |
| `offload_edit(task, brief, paths, repo, context_paths?, mode?, job_id?, max_wait_s?)` | run the pipeline | `status` (`done`\|`busy`\|`failed`), `job_id`, `summary`, `diffstat`, `flagged[]`, `patch_path`, `route` |
| `offload_report(job_id)` | debug only | the full telemetry record |

- `task`: `docs` or `code`. Selects model preference list, validators and flag rules.
- `paths`: files the model may change (repo-relative). Anything outside is rejected. New files allowed only if listed.
- `context_paths`: read-only files given to the model as source of truth.
- `mode`: `write` (default — edits written to the working tree, **not committed**) or `patch` (write `.offload/patches/<job_id>.patch`, tree untouched). The orchestrator reviews and commits; offload-mcp never commits or pushes.
- Precondition: the repo is on a non-`main`, non-`integration` branch and target paths have no uncommitted changes. Otherwise `failed` with the reason.

## 4. Router

1. Candidate (node, model) pairs = nodes up × task's model preference list, filtered to models loaded on that node (`/api/ps`, cached 10 s).
2. Skip nodes in 503/connection-error cooldown (default 60 s) and nodes at `max_agent_slots`.
3. `est_wait_s = (inflight_on_node + 1) × expected_tokens[task] / tps[node, model]`.
   `tps` = EWMA of `eval_count / eval_duration` from that node+model's recent responses (seeded from config defaults). Human load on a node shows up as lower `tps`.
4. Pick the lowest `est_wait_s`; ties go to the earlier model in the preference list.
5. If best `est_wait_s ≤ max_wait_s` → run locally. Else, if `queue_wait_s > 0`, poll for a free slot up to `queue_wait_s`, then re-evaluate. Still over → return `busy` with `reason` and `best_est_wait_s`.
6. A node that dies mid-job: retry once on the next best pair, else `failed` (`retryable: true`).

## 5. Pipeline (all on the LAN)

1. **Draft** — prompt = system rules + brief + context files + target files. Model returns every changed file in full between `<<<FILE path>>>` / `<<<END>>>` markers. Full files (not diffs) because small models produce broken diffs; local tokens are free. offload-mcp computes the diff itself.
2. **Validate** — deterministic code, no LLM:
   - Hard errors (trigger retry): file outside `paths`, unparsable output, unbalanced code fences, `.py` fails `py_compile`, `.sh` fails `bash -n`, `.json`/`.yaml` fails to parse, file shrank > 60 % for `docs`.
   - Warnings (become flags): relative Markdown link targets missing, backticked repo paths missing, first word of a shell command in a code block not found in repo or on `PATH`, CLI flags not in `--help` output for allow-listed commands only.
3. **Critic** — second local pass (critic model) gets the context files + the diff and returns JSON issues `{file, quote, issue, severity}`. `high` → one more draft round with the issues fed back; others → flags.
4. **Retry** — hard errors or high-severity issues loop back to Draft with the error list, up to `max_rounds` (default 3). Out of rounds → `failed`, nothing written.
5. **Flag** — always flag hunks that touch code fences, shell commands, config blocks, or match `flag_patterns` (default: fan, pwm, rpm, curve, voltage, firmware, flash, eeprom, persistent, rollback, `rm `, `dd `, `sudo`). Plus every validator warning and critic issue. Each flag: `{file, hunk, reason}` where `hunk` is the `@@` header.
6. **Apply** — `write` or `patch` per `mode`.

The orchestrator then reads only `summary`, `diffstat` and the flagged hunks (`git diff -U3 -- <file>` and jump to the headers), and commits if satisfied. Accuracy-critical content (commands, hardware settings, rollback steps) is always flagged, so the cloud model always sees it.

## 6. Telemetry

One JSON record per job, sent to every configured sink (JSONL file by default, optional HTTP POST webhook). **Not** returned to the orchestrator beyond `job_id`.

```json
{
  "schema": 1, "job_id": "...", "ts": "...", "task": "docs",
  "route": "local|busy|failed", "node": "dgx2", "model": "qwen3-coder-next",
  "local": {"in": 0, "out": 0, "calls": 0, "rounds": 0, "secs": 0.0,
            "tps": 0.0, "by_stage": {"draft": {"in":0,"out":0}, "critic": {"in":0,"out":0}}},
  "local_cache": {"read": null, "write": null},
  "counterfactual": {"model": "sonnet", "in": 0, "out": 0,
                     "cache_read": 0, "cache_write": 0, "est_cost_usd": null},
  "cloud_overhead": {"in_est": 0, "out_est": 0, "est_cost_usd": null},
  "est_savings_usd": null,
  "est_savings_tokens": 0,
  "flags": 0, "files": 0
}
```

- `local_cache` is always `null`: Ollama doesn't report KV-cache hits. Local tokens cost nothing, so it doesn't affect savings.
- **Counterfactual** (what a cloud subagent would have spent) — first successful draft round only (cloud wouldn't repeat the local model's mistakes):
  - `in = draft_in × tokenizer_factor × agent_turns`
  - `out = draft_out × tokenizer_factor`
  - `cache_read = cached_prefix_tokens × agent_turns` (subagent system prompt + tool defs, assumed warm)
  - `cache_write = cache_write_tokens` per job
- **cloud_overhead** — orchestrator's cost to call the tool and read the result, estimated as `len(args)/4` in and `len(result)/4` out. For real numbers, join on `job_id` with Claude Code OpenTelemetry (`CLAUDE_CODE_ENABLE_TELEMETRY=1`, token usage by type: input/output/cacheRead/cacheCreation).
- **Costs** use `config/prices.yaml` (USD per million tokens per model and token type). Prices ship empty — fill from the official pricing page; any missing price makes the dollar fields `null`, token fields still populate. On a Pro/Max plan the real currency is usage limits; dollars are a proxy.
- Busy and failed jobs are recorded too (`route`), so fallback rate is measurable.

## 7. Orchestrator integration (summary — full brief in HANDOFF.md)

- Main session on Sonnet; Opus only for hard design/debug.
- At a docs (or simple code) phase: write a self-contained brief → call `offload_edit` with **paths, never contents**.
- `done` → review flagged hunks → commit. `busy`/`failed` → spawn Haiku/Sonnet subagent with the same brief.
- Batch docs per feature merge, not per change. Keep CLAUDE.md and the brief template stable (prompt caching).

## 8. Rollout

| Phase | Do | Exit when |
|---|---|---|
| 0 Nodes | Apply `ollama.env` on dgx1–3, pull models, `ollama ps` shows all three resident | all nodes answer `/api/ps` |
| 1 Gateway | LiteLLM + Open WebUI on VM, point Open WebUI at LiteLLM | chat works through gateway; least-busy spreads load |
| 2 MCP, one node | `offload.yaml` with dgx1 only, register in Claude Code, run on a scratch repo | 5 docs jobs `done`, flags sensible |
| 3 Three nodes | add dgx2/3, tune `max_agent_slots`, `NUM_PARALLEL` | parallel jobs spread; busy fallback observed once |
| 4 Orchestrator | roll in per HANDOFF.md | docs phases route through offload |
| 5 Measure | 2 weeks of telemetry | savings and fallback/redo rate known; decide on code tasks |

Track the **redo rate** (jobs `done` locally that the orchestrator then had to redo in the cloud). If it's high for a task type, that task type isn't saving money — turn it off in config.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Plausible-but-wrong docs pass both local passes | deterministic checks + always-flag rules; cloud reads every flagged hunk |
| Human chat slowed by agents | `max_agent_slots` cap; lower if people notice |
| Gateway VM down | agents unaffected (direct to nodes); only Open WebUI down |
| Node down mid-job | one cross-node retry, then `failed retryable` → cloud fallback |
| Prompt injection via repo files | model output only touches `paths` inside `repo`; nothing executed except allow-listed `--help`, `py_compile`, `bash -n` |
| Endpoint exposure | Ollama ports firewalled to orchestrator machines + gateway VM; no internet exposure |
