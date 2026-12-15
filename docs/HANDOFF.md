# Handoff: roll LLM offload into the orchestrator

**From:** planning session · **To:** orchestrator agent · **Repo:** `llm-offload` (branch `feature/offload-mcp`)
**Spec:** `docs/PLAN.md` in the repo. Read it before starting; this brief only covers what you need to do.

## Goal

Route documentation phases (and later simple code edits) through the `offload-mcp` server, which runs them on the internal Qwen models on the 3 DGX nodes. Fall back to a cloud subagent when the cluster is busy or the job fails. Measure the savings.

## What exists

- `offload-mcp`: a stdio MCP server with 3 tools:
  - `offload_status()`: cheap capacity check.
  - `offload_edit(task, brief, paths, repo, context_paths?, mode?, job_id?, max_wait_s?)`: draft → deterministic validation → local critic → retry → flag. Writes edits to the working tree **uncommitted** (`mode="write"`) or to a patch file (`mode="patch"`). It never commits or pushes.
  - `offload_report(job_id)`: full telemetry record, for debugging only.
- `Dockerfile` for running it under Docker MCP Gateway or ToolHive. Mount repos at the same absolute path as on the host.
- Configs: `config/offload.example.yaml`, `config/prices.example.yaml`, `deploy/ollama.env`, `deploy/ollama-override.conf`, `deploy/litellm.config.yaml`.
- Telemetry: one JSONL record per job (optionally also POSTed to a webhook), including counterfactual cloud tokens and estimated savings.

## Rules (carry these into everything you do)

- Work on a `feature/<topic>` branch, one topic per branch. Merge finished work into `integration`, and build or deploy only from `integration`. Push both.
- Commits are authored as **Cody White <56890437+CodyRWhite@users.noreply.github.com>**, with no Claude co-author and no "generated with" footer.
- Back up any file you replace and keep a rollback path. Before deploying, diff against what's currently running.
- **Stop and ask Cody** before anything on the DGX nodes, the gateway VM or Open WebUI: env changes, service restarts, model pulls, firewall rules. Those are deploys. Prepare the exact commands and wait for his approval.
- Never ask Cody to paste secrets (LiteLLM master key, webhook tokens). Give him the command that prompts for them, such as `read -rs LITELLM_MASTER_KEY` into an env file with `chmod 600`.
- If the project has a workboard, keep it current as you go. Anything needing Cody's decision or a physical check goes to blocked.

## Steps

### 1. Review and install (orchestrator machine)

```bash
git clone <repo> llm-offload && cd llm-offload && git checkout feature/offload-mcp
python -m venv .venv && . .venv/bin/activate && pip install -e . && python -m pytest -q
cp config/offload.example.yaml config/offload.yaml
cp config/prices.example.yaml  config/prices.yaml
```

- Edit `config/offload.yaml`: node URLs and hostnames, model tags (match `ollama list` on the nodes), and telemetry sink path or webhook URL.
- Fill in `config/prices.yaml` from https://www.anthropic.com/pricing. Leave a price null if you can't confirm it; dollar fields then stay null but token savings still record.
- Review the code before running it against real repos. Pay most attention to `gitops.py` (path safety) and `validate.py` (the only things it executes: `bash -n`, `py_compile`, allow-listed `--help`).

### 2. Phased bring-up (follow PLAN.md §8)

Phases 0–1 (nodes, gateway) need Cody's approval. Hand him the commands; don't run them yourself.

Phase 2: register the server against **dgx1 only** and test it on a scratch repo:

```bash
claude mcp add offload --scope user \
  -e OFFLOAD_CONFIG=$PWD/config/offload.yaml \
  -- $PWD/.venv/bin/offload-mcp --config $PWD/config/offload.yaml
claude mcp list
```

Run 5 docs jobs. Pass if: all 5 return `done`, the flags make sense (every edited command or config block is flagged), the JSONL has 5 records, and `git status` shows only the intended files changed.

Phase 3: add dgx2 and dgx3, then run 3 or more jobs in parallel. Confirm they spread across nodes. Force a `busy` once (set `max_wait_s` to 1) and confirm the fallback path works.

### 3. Orchestrator changes

Add this to the orchestrator's CLAUDE.md (or equivalent) and keep it stable afterwards. Edits break prompt caching.

```markdown
## Offloading to the internal cluster
- Docs phases (README, guides, changelogs, code comments/docstrings) go to `offload_edit` with task="docs".
  Simple, well-specified code edits may use task="code" once enabled in config.
- Pass **paths, never file contents**. Put source-of-truth files in context_paths.
- The brief must be self-contained: goal, audience, what to change, what not to touch,
  facts to use. The local model can't explore or ask questions.
- Batch: one docs job per feature merge, not per change.
- On `done`: read `summary` + `diffstat`, then `git diff` **only the flagged hunks**.
  Fix or reject anything wrong, then commit (author Cody White, no co-author).
- On `busy`: spawn a Haiku subagent (Sonnet if the docs need judgement) with the
  **same brief**. Don't wait or poll.
- On `failed` with retryable=true: retry `offload_edit` **once**; if it fails again,
  use the cloud subagent. Never loop.
- On `failed` with retryable=false: read `reason`; fix the precondition (branch,
  dirty paths, file too big) or send the job to a cloud subagent.
- If you redo a `done` job's output in the cloud, log it as a redo (see step 4).
- Main session runs on Sonnet; switch to Opus only for hard design or debugging.
```

### 4. Measurement

- Record **redos**: whenever the orchestrator rejects or rewrites a `done` job, add a line to the same sink, e.g. `{"schema":1,"type":"redo","job_id":...,"reason":...}`. If the sink isn't easy to reach, propose a small `offload_redo(job_id, reason)` tool to Cody instead.
- Optional, for real cloud numbers: set `CLAUDE_CODE_ENABLE_TELEMETRY=1` with an OTLP exporter to Cody's analytics, and join on `job_id`. The orchestrator should put the `job_id` in its first message to a fallback subagent.
- After 2 weeks, report per task type: jobs, % done / busy / failed, redo rate, estimated tokens and $ saved, median local seconds. If a task type's redo rate is above ~25 %, recommend disabling it.

### 5. Merge

When phases 2–4 pass: merge `feature/offload-mcp` and your orchestrator feature branch into `integration`, push both, and update the workboard.

## Known gaps (from the build; verify these first)

- Tested only against a fake Ollama and `mcp` 2.3.0 / `httpx2`. Not yet verified: real `/api/chat` and `/api/ps` response shapes, 503 when the queue is full, model-name formats, Qwen3 `<think>` stripping, older `mcp` (the FastMCP shim) and real `httpx`. Run `pytest` on the install host, then one real job against dgx1.
- The prompts haven't been tuned on real Qwen output. Check the first 5 drafts carefully.
- The `--help` flag-check allowlist is empty by default. Only add tools whose top-level `--help` lists all their flags.
- `streamable-http` transport and `pip install -e .` were not exercised during the build.
- The router counts a node with no models loaded as having no capacity. Make sure the models are loaded (`ollama ps`) before testing.

## Report back to the main session

1. Test results (pytest summary) and anything you changed in the code, with the reasons.
2. Phase 2 and 3 results: job IDs, statuses, nodes used, and anything odd in the flags.
3. The exact node and gateway commands you prepared for Cody, and whether he approved them.
4. The CLAUDE.md diff you applied.
5. Open questions or blockers.
