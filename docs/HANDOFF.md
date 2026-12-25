# Handoff: roll LLM offload into the orchestrator

**From:** planning session · **To:** orchestrator agent · **Repo:** `CodyRWhite/LLM-Offload` (branch `integration`)
**Spec:** `docs/PLAN.md` in the repo. Read it before starting; this brief only covers what you need to do.

## Goal

Route documentation phases (and later simple code edits) through the `offload-mcp` server. It runs them on the internal Qwen models through the LiteLLM gateway, which sends each job to one of a pool of model servers of different sizes. Fall back to a cloud subagent when there's no local capacity or the job fails. Each night, work out what offloading saved, in your nightly dream/pulse.

## What exists

- **`offload-mcp`**: a stdio MCP server. It talks **only to LiteLLM**, never to the nodes directly. Tools:
  - `offload_status()`: cheap capacity check (gateway up, free slots, estimated wait).
  - `offload_edit(task, brief, paths, repo, fallback_model, context_paths?, mode?, job_id?, max_wait_s?)`: draft → deterministic validation → local critic → retry → flag.
    - It writes edits to the working tree **uncommitted** (`mode="write"`) or to a patch file (`mode="patch"`). It never commits or pushes.
    - `fallback_model` is **required**; it is the cost baseline (see "Cost accounting" below) and, with effort routing, the local tier picker (`router.effort` in the offload config; PLAN.md section 4).
  - `offload_report(job_id)`: full telemetry record, for debugging only.
- **Tagging:** every LiteLLM call offload-mcp makes carries:
  - `x-litellm-end-user-id: offload@<host>`
  - `x-litellm-spend-logs-metadata` with `job_id`, `task`, `stage`, `round` and `fallback_model`
  - `x-litellm-tags: offload,<task>,<stage>`

  So every offload token appears in LiteLLM's spend logs, alongside Open WebUI users, who are tracked per user through forwarded headers.
- **Telemetry:** one JSONL record per job: local tokens, node, LiteLLM call IDs, `fallback_model`, and the token-level counterfactual. Its dollar fields are a rough estimate only; **you** calculate the real costs (below).
- **`Dockerfile`** for running under Docker MCP Gateway or ToolHive. Mount repos at the same absolute path as on the host.
- **Config and deploy files:** `config/offload.example.yaml`, `deploy/litellm.config.yaml`, `deploy/open-webui.env`, `deploy/ollama.env`, `deploy/ollama-override.conf`, `deploy/README.md`.

## Rules (carry these into everything you do)

- Work on a `feature/<topic>` branch, one topic per branch. PRs go into `integration`; `main` only takes PRs from `integration`. Build or deploy only from `integration`. Push your branches.
- Commits are authored as **Cody White <56890437+CodyRWhite@users.noreply.github.com>**, with no Claude co-author and no "generated with" footer.
- Back up any file you replace and keep a rollback path. Before deploying, diff against what's currently running.
- **Stop and ask the owner** before anything on the model servers, the gateway host, LiteLLM, Postgres or Open WebUI: env changes, service restarts, model pulls, key creation, firewall rules. Those are deploys. Prepare the exact commands and wait for their approval.
- Never ask the owner to paste secrets (LiteLLM master or virtual keys, database passwords, webhook tokens). Give them a command that prompts for them (`read -rs VAR`) and writes them to a `chmod 600` env file.
- If the project has a workboard, keep it current as you go. Anything needing the owner's decision or a physical check goes to blocked.

## Steps

### 1. Review and install (orchestrator machine)

```bash
git clone https://github.com/CodyRWhite/LLM-Offload.git llm-offload && cd llm-offload && git checkout integration
python -m venv .venv && . .venv/bin/activate && pip install -e '.[test]' && python -m pytest -q
cp config/offload.example.yaml config/offload.yaml
```

- Edit `config/offload.yaml`: the gateway URL, the LiteLLM model group names per task (they must match `model_name` in `deploy/litellm.config.yaml`), and the telemetry sink path or webhook.
- Keep the offload-mcp virtual key out of Claude's config. Use a small wrapper that loads it from a `chmod 600` env file:

  ```bash
  install -m 700 /dev/null ~/.local/bin/offload-mcp-run
  cat > ~/.local/bin/offload-mcp-run <<'EOF'
  #!/usr/bin/env bash
  set -a; . "$HOME/.config/offload/env"; set +a     # contains LITELLM_API_KEY=...
  exec "$HOME/llm-offload/.venv/bin/offload-mcp" --config "$HOME/llm-offload/config/offload.yaml" "$@"
  EOF
  # the owner creates the env file themselves:
  #   mkdir -p ~/.config/offload && read -rs K && printf 'LITELLM_API_KEY=%s\n' "$K" > ~/.config/offload/env && chmod 600 ~/.config/offload/env
  ```
- Review the code before running it against real repos. Pay most attention to `gitops.py` (path safety) and `validate.py`. The only things it executes are `bash -n`, in-process `py_compile`, and allow-listed `--help`.

### 2. Phased bring-up (follow PLAN.md §8)

**Gateway first (the owner approves; you prepare).** Follow `deploy/README.md`:
1. LiteLLM with Postgres, one model group per server size (see `deploy/litellm.config.yaml`).
2. Open WebUI pointed at LiteLLM with `ENABLE_FORWARD_USER_INFO_HEADERS=True`.
3. Virtual keys: one for Open WebUI, one per offload-mcp host.

Then verify:
- One Open WebUI chat shows up on LiteLLM's Logs page **with the user** on it.
- The verification curl returns a `usage` block and an `x-litellm-model-api-base` header.

**Register offload-mcp and test it on a scratch repo:**

```bash
claude mcp add offload --scope user -- ~/.local/bin/offload-mcp-run
claude mcp list
```

- **Five sequential docs jobs.** Pass if:
  - all 5 return `done`;
  - every edited command or config block is flagged;
  - the JSONL has 5 records, each with a `node`;
  - LiteLLM's spend logs show the calls under `offload@<host>` with the right `job_id` in their metadata;
  - `git status` shows only the intended files changed.
- **Three or more jobs in parallel.** Confirm jobs land on the groups that fit their size and that a full group sends the next job to another group or returns `busy`, using the `node` and `model` in the telemetry.
- **Force `busy` once** (`max_wait_s=1`) and confirm the fallback path works end to end, including the dispatch log entry.

### 3. Orchestrator changes

Add this to the orchestrator's CLAUDE.md (or equivalent) and keep it stable afterwards. Edits break prompt caching.

```markdown
## Offloading to the internal cluster
- Docs phases (README, guides, changelogs, code comments/docstrings) go to `offload_edit` with task="docs".
  Simple, well-specified code edits may use task="code" once enabled in config.
- **Before calling, pick the agent model exactly as you would for a cloud subagent doing
  this job** (by workload: Haiku for mechanical docs, Sonnet when the docs need judgement,
  Opus only for hard work). Pass it as `fallback_model`. That model is the cost baseline
  for this job, and it's the model you'll use if the offload doesn't complete. **It also
  picks the local tier** when `router.effort` is set (by default haiku to the small group,
  sonnet to medium, opus to large), so choose it by the effort the job needs, not by habit:
  a harder job than the label says gets a weaker local model. If the reply is `busy` with
  a reason saying the effort is not offloaded, just do the job yourself.
- Log a dispatch line to session data before the call (see "Cost accounting").
- Pass **paths, never file contents**. Put source-of-truth files in context_paths.
- The brief must be self-contained: goal, audience, what to change, what not to touch,
  facts to use. The local model can't explore or ask questions.
- Batch: one docs job per feature merge, not per change.
- On `done`: read `summary` + `diffstat`, then `git diff` **only the flagged hunks**.
  Fix or reject anything wrong, then commit (the repo's configured git identity, no co-author).
- On `busy`: spawn a subagent on **`fallback_model`** with the **same brief** and the same
  job_id in its first message. Don't wait or poll.
- On `failed` with retryable=true: retry `offload_edit` **once**; if it fails again,
  use the `fallback_model` subagent. Never loop.
- On `failed` with retryable=false: read `reason`; fix the precondition (branch,
  dirty paths, file too big) or send the job to the `fallback_model` subagent.
- If you reject or rewrite a `done` job's output in the cloud, log a redo line.
- Main session runs on Sonnet; switch to Opus only for hard design or debugging.
```

### 4. Cost accounting (nightly dream/pulse)

**The orchestrator owns the cost calculation.** offload-mcp only reports tokens. The dollar fields in its records are a rough estimate; don't use them for reporting.

**At dispatch time**, write one line to session data for every offload job:

```json
{"type":"offload_dispatch","job_id":"docs-...","ts":"...","task":"docs",
 "fallback_model":"haiku","why":"mechanical README update","session_id":"..."}
```

Then write one outcome line: `offload_done`, `offload_fallback` (busy or failed, run on the cloud agent) or `offload_redo` (done but redone in the cloud). Each carries the `job_id` and the cloud tokens the orchestrator itself spent on it: the tool call, reading the result, reviewing flagged hunks, and any fallback or redo subagent. Take those token counts from session data or Claude Code OpenTelemetry (`CLAUDE_CODE_ENABLE_TELEMETRY=1`), split by input, output, cache read and cache write.

**Nightly pulse:** for the previous day,
1. **Load:**
   - dispatch and outcome lines from session data;
   - offload-mcp's JSONL records;
   - LiteLLM spend-log rows where the end user is `offload@*`.

   Join them all on `job_id`. LiteLLM is the source of truth for local tokens and the node; the JSONL is the source for rounds, flags and the counterfactual token estimate.
2. **Price each job at its `fallback_model`'s rates:**
   - **Avoided cost:** what the `fallback_model` subagent would have spent. Use the counterfactual tokens (input, output, cache read and write) from the JSONL. If your own session data has a better per-workload estimate (actual token use of similar past cloud docs jobs on that model), use that and record which method you used.
   - **Overhead:** the orchestrator's own cloud tokens for the job, priced at the model the orchestrator ran on.
   - **Net saving:**

     | Outcome | Net saving |
     |---|---|
     | `done` | avoided − overhead |
     | `fallback` | −overhead (you paid the cloud anyway, plus the attempt) |
     | `redo` | −(overhead + redo cost) |
3. **Prices:** keep one table in your config, in USD per million tokens per model and token type, taken from https://www.anthropic.com/pricing. Record the price-table version or date with every nightly result. If a price is missing, report tokens only for that model; don't guess.
4. **Write a daily summary to the owner's analytics,** grouped by task and by `fallback_model`:
   - jobs, with % done / fallback / redo;
   - local tokens (in/out) and the node split;
   - avoided cost, overhead and net saving, in tokens and $;
   - median local seconds;
   - the price-table version.
5. **Flag:**
   - Any task type or `fallback_model` bucket with a redo rate above about 25 % or a net saving ≤ 0 over 7 days: recommend disabling it.
   - Any day where more than half the jobs fell back: possible cluster capacity issue.

### 5. Merge and first release

**Decisions already made by the owner (don't reopen):**
- License stays MIT.
- **No release until bring-up passes.** Tag `v0.1.0` only after the gateway checks, the 5 sequential jobs, the parallel jobs, a forced fallback and one nightly pulse have all succeeded on real data. Report the results to the owner before tagging.
- **Local models stay at $0 in LiteLLM.** Don't set `input_cost_per_token`/`output_cost_per_token` on them. The nightly pulse is the only source of savings figures.


When the bring-up and step 4 work (one nightly pulse ran with real data): PR your orchestrator feature branch into `integration`, push it, and update the workboard.

## Known gaps (verify these first)

- Everything in this repository, including the mixed-pool routing (named groups, size routing, per-group concurrency), the sensitive-path deny-list, line-ending preservation, `Retry-After` handling, the lease client and the `<think>` handling, has only been tested against a fake gateway and hand-written, LiteLLM-shaped responses (`tests/test_realistic.py`). Nothing has been run against real model servers or a real LiteLLM.

- offload-mcp was tested against a mocked LiteLLM. Confirm these against the real gateway, starting with the curl in `deploy/README.md`:
  - the `usage` block, and the `x-litellm-*` response headers (does the node header hold a full URL?);
  - whether the gateway returns 429/503 under load;
  - whether `/health/liveliness` answers 200 without auth;
  - the `general_settings` key spellings in `deploy/litellm.config.yaml`;
  - whether the spend-logs metadata and tags headers actually land in the spend logs.
- **Ollama cuts a too-long prompt silently** (HTTP 200, part of the prompt dropped, prompt count taken after the cut; measured on Ollama 0.40.25). Earlier text here assumed the server rejects it. The protection is the pre-send check against each group's `context_tokens` (every call, the critic and retries included) and the check of the usage block after the reply (README, "Prompts that are too long"). Verify on the real pool: set every group's `context_tokens` (the start-up warning and `no_context_limit` in `offload_status` list groups without it), send one job whose prompt is longer than a small group's context and check it is refused or discarded and not written, and look at what the real `usage` block holds on a cached retry (`prompt_eval_cached_count`). With `extra_body: {truncate: false}` on the LiteLLM deployment, Ollama refuses with HTTP 400 instead (seen on a live LiteLLM; README); do not add `shift: false` (it crashed an Ollama server on a request with an image); the checks here stay for servers without it. Decided by the owner: a group without `context_tokens` stays a warning, not a config error.
- First live test (one small thinking model behind the gateway): see README, "Replies that end badly". Thinking comes back in `reasoning_content` and counts in `completion_tokens`; `usage` has three keys only; a 429 from the gateway's parallel limit has no `retry-after` (the default cooldown applies); the pre-send estimate was 1.15 to 1.4 times the real prompt tokens (always high). A run that hits the token limit while thinking (`finish_reason: length`) is discarded and the next group tried. Set `groups.<name>.extra_body.max_tokens` per group if a model thinks too long; no default is set. A group that keeps returning badly formatted drafts burns all rounds before the job fails (open design question in PLAN).
- Second live test (text only, one 35B model on two groups): `extra_body: {think: false}` per group works through `ollama_chat/` and made drafts 2 to 5 times faster, no worse in 9 jobs. With thinking off the critic found nothing, also on a prose edit that had lost a sentence; read the whole diff of prose edits. The size estimate was 1.15 to 1.3 times high for text and code but up to 4% low for numeric CSV and diffs of numbers (the reserve covered it). Loading a model can need much more system memory than running it; offload-mcp does not check a server's free memory (known gap).
- Effort routing (`router.effort`) is new and off until set. Check with the owner which groups each label maps to; with only two similar servers, or no large one, `opus` stays empty. Records and spend-log metadata gain an optional `effort` key only when a label matched (additive; the schema stays 2, so ignore unknown keys).
- The telemetry schema is version 2: it adds `fallback_model`, `nodes`, `litellm_call_ids` and `call_log`. Token fields are `null` when LiteLLM returns no `usage`; treat those jobs as unpriced in the nightly pulse.
- Per-user rows from Open WebUI: one upstream LiteLLM issue reported the forwarded user missing from the spend logs. Confirm with one test chat before relying on it.
- The prompts haven't been tuned on real Qwen output. Check the first 5 drafts carefully.
- The `--help` flag-check allowlist is empty by default. Only add tools whose top-level `--help` lists all their flags.

## Report back to the main session

1. Test results (pytest summary) and anything you changed in the code, with the reasons.
2. Bring-up results: job IDs, statuses, nodes used, spend-log rows found, and anything odd in the flags.
3. The exact gateway, node and Open WebUI commands you prepared for the owner, and whether he approved them.
4. The CLAUDE.md diff you applied, and where the dispatch and outcome lines are written.
5. The first nightly pulse output, with the price-table version.
6. Open questions or blockers.
