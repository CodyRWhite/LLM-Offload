# offload-mcp

MCP server that hands bounded, low-risk work (docs first, simple code edits second) to local
Ollama nodes (Qwen on the DGX cluster) with capacity-aware routing, deterministic validation, a
local critic pass, and per-job savings telemetry. The cloud orchestrator passes **paths, not
contents**, reviews only the flagged hunks, and commits. offload-mcp never commits or pushes and
never holds an Anthropic API key. Full spec: [docs/PLAN.md](docs/PLAN.md).

## Install

```bash
pip install -e .            # Python >= 3.10; deps: mcp, httpx, pyyaml, pydantic
```

## Configure

```bash
cp config/offload.example.yaml config/offload.yaml    # nodes, models, router, pipeline, telemetry
cp config/prices.example.yaml  config/prices.yaml     # fill from https://www.anthropic.com/pricing
```

Both are git-ignored. Config path resolution: `--config`, then `$OFFLOAD_CONFIG`, then
`config/offload.yaml`. Prices ship as `null`; with any price missing the dollar fields in telemetry
are `null` (token fields are still recorded). Node setup (`deploy/ollama.env`,
`deploy/ollama-override.conf`) and the human gateway (`deploy/litellm.config.yaml`) are described in
PLAN section 2.

## Register with Claude Code

```bash
claude mcp add offload -- offload-mcp --config /abs/path/config/offload.yaml
```

(stdio is the default; `--transport streamable-http` is also available. Logs go to stderr.)

Tools: `offload_status()`, `offload_edit(task, brief, paths, repo, context_paths?, mode?, job_id?,
max_wait_s?)`, `offload_report(job_id)` (debug). On `busy` or `failed`, fall back to a cloud
subagent with the same brief.

## Tests

```bash
python -m pytest -q
```

Tests fake the Ollama nodes with `httpx.MockTransport`; no network or GPU needed.
