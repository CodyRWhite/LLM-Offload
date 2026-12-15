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
  <img src="docs/assets/architecture.svg" alt="Architecture: Claude orchestrator calls offload-mcp over stdio, which drives three Ollama nodes; Open WebUI reaches the same nodes through LiteLLM" width="900">
</p>

## Why

Cloud tokens are expensive, and a lot of what an agent spends them on is routine: rewriting a README after a feature lands, updating docstrings, making a small, well-specified edit. That work does not need a frontier model. It needs a decent local one and someone checking the risky parts.

`llm-offload` is an MCP server (`offload-mcp`) that hands that bounded work to Ollama nodes you own, for example Qwen models on a few GPU boxes. The cloud model only plans the job and reviews the hunks the pipeline flagged. It passes file **paths, not contents**, so the tokens it spends stay small. Package name on PyPI is `llm-offload-mcp`, the import package is `offload_mcp`, and the command is `offload-mcp`.

## Features

- Three MCP tools: capacity check, edit, and a debug report.
- Capacity-aware router: picks the node and model with the lowest estimated wait, learns real tokens/sec per node and model (EWMA), caps agent concurrency per node to leave headroom for people.
- Draft, deterministic validation, local critic, bounded retry, then flagging. Models return whole files and the server computes the diff itself.
- Always flags what matters: code fences, shell commands, config blocks, hardware-sensitive patterns, every validator warning and critic issue.
- Safe by construction: path allowlist, refuses `main`/`integration`, never commits or pushes, holds no Anthropic API key.
- `busy` / `failed` results tell the orchestrator to fall back to a cloud subagent with the same brief.
- Per-job telemetry (JSONL and/or webhook) with a counterfactual estimate of what the cloud would have cost.
- stdio by default, `streamable-http` available. Docker image included.

## How it works

<p align="center">
  <img src="docs/assets/pipeline.svg" alt="Pipeline: Router, Draft, Validate, Critic with a retry loop, then Flag, Apply and the result" width="900">
</p>

1. **Router.** Candidates are the nodes that are up, crossed with the task's model preference list and filtered to models actually loaded (`/api/ps`). Nodes in cooldown or at `max_agent_slots` are skipped. The lowest estimated wait wins. If it exceeds `max_wait_s` the job returns `busy` immediately (optionally polling for `queue_wait_s` first).
2. **Draft.** The local model gets the brief, context files and target files, and returns every changed file in full between `<<<FILE path>>>` / `<<<END>>>` markers. Whole files, because small models write broken diffs.
3. **Validate.** Plain code, no LLM. Hard errors trigger a retry: file outside `paths`, unparsable output, unbalanced fences, `.py` failing `py_compile`, `.sh` failing `bash -n`, invalid JSON/YAML, a docs file shrinking by more than 60 percent. Soft findings (missing relative links, backticked paths that do not exist, unknown commands in code blocks) become flags.
4. **Critic.** A second, local pass reviews the diff against the context files and returns JSON issues. High severity sends the job back to Draft with the issues attached; the rest become flags.
5. **Retry.** Up to `max_rounds` (default 3). Out of rounds means `failed` and nothing is written.
6. **Flag.** Hunks touching code fences, shell commands or config blocks, or matching `flag_patterns`, plus all warnings and critic issues, are flagged as `{file, hunk, reason}`.
7. **Apply.** `mode="write"` puts the edits in the working tree, uncommitted. `mode="patch"` writes `.offload/patches/<job_id>.patch` and leaves the tree alone.
8. **Result.** `{summary, diffstat, flagged[]}` goes back to the orchestrator, which reads only the flagged hunks and commits.

## Quick start

You need an Ollama node reachable over the network with the models from your config loaded (`ollama ps`). Start with one node.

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
mv offload.example.yaml offload.yaml        # edit node URLs and model tags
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
    ghcr.io/codyrwhite/llm-offload:latest --config /config/offload.yaml
```

Point the JSONL sink at `/data/telemetry.jsonl` in that config; the config mount is read-only. The container must be able to resolve and reach your Ollama hosts.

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
| `nodes` | `<name>: {url, max_agent_slots}` | Ollama endpoints; slots reserved for agents, the rest is headroom for humans |
| `models` | `draft.docs`, `draft.code`, `critic` | Preference lists, best first. Tags must match `ollama list` |
| `models` | `default_tps` | Seed tokens/sec until the EWMA learns real values |
| `ollama` | `num_ctx`, `temperature`, `request_timeout_s` | Sent with every `/api/chat` |
| `router` | `max_wait_s`, `queue_wait_s` | Busy threshold, and how long to poll for a free slot |
| `router` | `cooldown_s`, `max_node_retries` | Node skipped after a 503 or connection error; cross-node retries |
| `pipeline` | `max_rounds`, `critic_enabled` | Draft rounds; critic on/off |
| `pipeline` | `protected_branches` | Default `[main, integration]`; jobs refuse to run there |
| `pipeline` | `flag_patterns` | Regexes always flagged for cloud review |
| `pipeline` | `allowlisted_commands` | Only these get `<cmd> --help` run to check CLI flags. Empty by default |
| `telemetry` | `sinks`, `prices_path`, `counterfactual` | Where records go, price table, savings model |

<details>
<summary>Full example config (config/offload.example.yaml)</summary>

```yaml
nodes:
  dgx1: {url: "http://dgx1:11434", max_agent_slots: 1}
  dgx2: {url: "http://dgx2:11434", max_agent_slots: 1}
  dgx3: {url: "http://dgx3:11434", max_agent_slots: 1}

models:
  draft:
    docs: ["qwen3-coder-next", "qwen3-coder:30b"]
    code: ["qwen3-coder-next", "qwen3-coder:30b"]
  critic: ["qwen3:32b"]
  default_tps: {"qwen3-coder-next": 40, "qwen3-coder:30b": 35, "qwen3:32b": 8}
  default_tps_fallback: 20

ollama: {num_ctx: 32768, temperature: 0.2, request_timeout_s: 900, connect_timeout_s: 5}

router:
  max_wait_s: 120
  queue_wait_s: 0
  cooldown_s: 60
  max_node_retries: 1
  expected_tokens: {docs: 3000, code: 3000, critic: 800}

pipeline:
  max_rounds: 3
  max_file_bytes: 204800
  critic_enabled: true
  shrink_threshold: 0.6
  protected_branches: [main, integration]
  max_flagged: 30
  allowlisted_commands: []
  flag_patterns: ['\bfans?\b', '\bpwm\b', '\bfirmware\b', '\brollback\b', '\brm\s', '\bsudo\b']  # abbreviated

telemetry:
  prices_path: prices.yaml
  sinks:
    - {type: jsonl, path: ".offload/telemetry.jsonl"}
    # - {type: http, url: "http://metrics.example/offload", timeout_s: 3}
  counterfactual:
    model: sonnet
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
| `offload_status()` | none | `local_available`, and per node: `up`, `loaded_models`, `inflight`, `est_wait_s`, `cooldown_s`. Cheap; call when unsure |
| `offload_edit(...)` | `task` (`docs` or `code`), `brief`, `paths`, `repo`, `context_paths?`, `mode?` (`write` default, or `patch`), `job_id?`, `max_wait_s?` | `status` (`done`, `busy`, `failed`), `job_id`, `route`, `node`, `model`, `summary`, `diffstat`, `flagged[]`, `patch_path`, `rounds`. `busy`/`failed` add `reason`; `busy` adds `best_est_wait_s`; `failed` adds `retryable` |
| `offload_report(job_id)` | `job_id` | The full telemetry record. Debug only |

`paths` are the repo-relative files the model may change (nonexistent ones may be created). `context_paths` are read-only source-of-truth files. `repo` is an absolute path on a branch other than `main`/`integration`, with no uncommitted changes in `paths`.

<details>
<summary>Sample offload_edit result</summary>

```json
{
  "status": "done",
  "job_id": "20261214-a1b2c3",
  "route": "local",
  "node": "dgx2",
  "model": "qwen3-coder-next",
  "summary": "Rewrote the install section and updated the config table to match the new flags.",
  "diffstat": " README.md | 41 +++++++++++++++++++++++-----------\n 1 file changed, 28 insertions(+), 13 deletions(-)",
  "flagged": [
    {"file": "README.md", "hunk": "@@ -12,6 +12,9 @@", "reason": "touches code fence"},
    {"file": "README.md", "hunk": "@@ -40,4 +43,4 @@", "reason": "matches flag pattern: sudo"}
  ],
  "patch_path": null,
  "rounds": 2
}
```

The `job_id` and flag reasons above are illustrative. Review a flagged hunk with `git diff -U3 -- README.md` and jump to its `@@` header.

</details>

## Telemetry and savings

Every job, including `busy` and `failed` ones, writes one JSON record to each configured sink (a JSONL file by default, optionally an HTTP POST). Records are not returned to the orchestrator beyond the `job_id`. A record carries the route, node and model, local tokens in and out per stage, rounds, seconds, tokens/sec, flag and file counts, a counterfactual, and an estimated cloud overhead. `local_cache` is always `null` because Ollama does not report KV-cache hits; local tokens cost nothing, so this does not affect savings.

The counterfactual estimates what a cloud subagent would have spent on the **first successful draft round** (the cloud would not repeat the local model's mistakes):

```text
in          = draft_in  * tokenizer_factor * agent_turns
out         = draft_out * tokenizer_factor
cache_read  = cached_prefix_tokens * agent_turns
cache_write = cache_write_tokens
```

`cloud_overhead` estimates what the orchestrator spends calling the tool and reading the result (`len(args)/4` in, `len(result)/4` out). For real numbers, join on `job_id` with Claude Code OpenTelemetry data.

Dollar figures use `config/prices.yaml` (USD per million tokens, per model and token type). **Prices ship as `null`.** Copy `config/prices.example.yaml`, fill it from the official pricing page, and until you do, every dollar field stays `null` while token fields still populate. On a subscription plan the real currency is usage limits; dollars are only a proxy.

## Cluster setup

The reference setup is three identical Ollama nodes. Apply `deploy/ollama.env` (or the systemd override `deploy/ollama-override.conf`) on each:

| Variable | Value | Why |
|---|---|---|
| `OLLAMA_HOST` | `0.0.0.0:11434` | LAN access; firewall to orchestrator machines and the gateway only |
| `OLLAMA_MAX_LOADED_MODELS` | `3` | Keep the draft, fallback and critic models resident |
| `OLLAMA_KEEP_ALIVE` | `-1` | Never unload |
| `OLLAMA_NUM_PARALLEL` | `2` | Start low if memory bandwidth is the limit |
| `OLLAMA_MAX_QUEUE` | `4` | Fail fast with 503 instead of queueing deeply |

The router counts a node with no models loaded as having no capacity, so check `ollama ps` first. Model tags are config, not code.

For people, run LiteLLM and Open WebUI on a machine off the GPU nodes. `deploy/litellm.config.yaml` lists every model on every node with `routing_strategy: least-busy`; start it with `LITELLM_MASTER_KEY=... litellm --config deploy/litellm.config.yaml`. Agents bypass the gateway and talk to Ollama directly for exact token counts and timings. offload-mcp cannot see human load, so it infers it from observed throughput and caps itself at `max_agent_slots` per node. Full spec and rollout phases: [docs/PLAN.md](docs/PLAN.md).

## Orchestrator integration

The step-by-step brief for the orchestrating agent (bring-up phases, measurement, redo tracking) is in [docs/HANDOFF.md](docs/HANDOFF.md). The short version for your `CLAUDE.md`; keep it stable, since edits break prompt caching:

```markdown
## Offloading to the internal cluster
- Docs phases (README, guides, changelogs, comments/docstrings) go to `offload_edit` with task="docs".
- Pass **paths, never file contents**. Put source-of-truth files in context_paths.
- The brief must be self-contained: goal, audience, what to change, what not to touch, facts to use.
- Batch: one docs job per feature merge, not per change.
- On `done`: read `summary` + `diffstat`, then `git diff` only the flagged hunks. Fix or reject, then commit.
- On `busy`: spawn a cloud subagent with the same brief. Don't wait or poll.
- On `failed` with retryable=true: retry once, then use the cloud subagent. Never loop.
- On `failed` with retryable=false: read `reason`, fix the precondition, or use the cloud subagent.
```

## Security model

- **Path allowlist.** The model may only write files listed in `paths`. Absolute paths, `..` escapes, symlink escapes and anything under `.git` are rejected, and so is any file the model returns that is not listed. Files over `max_file_bytes` and binary files are refused.
- **What gets executed.** Only an in-process `py_compile` on `.py`, `bash -n` on `.sh`, and `<cmd> --help` for commands you explicitly list in `allowlisted_commands` (empty by default). Model output is never run.
- **Git.** offload-mcp never commits or pushes. It refuses to run on `main` or `integration`, and when the target paths have uncommitted changes. `mode="patch"` leaves the working tree untouched.
- **Secrets and network.** No Anthropic API key is held; cloud fallback is done by the orchestrator. Firewall Ollama ports to the orchestrator machines and the gateway.
- **Residual risk.** Plausible but wrong text can pass both local checks. That is why commands, config and hardware-sensitive content are always flagged for cloud review, and why you should review the flagged hunks rather than skim them. Repo files are treated as untrusted input to the model, but prompt injection is not fully solvable; the allowlist limits what it can touch.

## Limitations and status

Early software (v0.1).

- Tested against a mocked Ollama (`httpx.MockTransport`) only. Real `/api/chat` and `/api/ps` response shapes, the 503 when the queue is full, model-name formats and Qwen3 `<think>` stripping are not yet verified against live nodes.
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

Tests fake the Ollama nodes, so no network or GPU is needed. Work on a `feature/<topic>` branch and merge into `integration`.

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
