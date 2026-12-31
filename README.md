<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo/logo-horizontal-dark.svg">
    <img alt="LLM-Offload" src="docs/images/logo/logo-horizontal-light.svg" width="420">
  </picture>
  <br>
  <b>Small edits on your own GPUs. The cloud model plans and reviews.</b>
</p>

<p align="center">
  <a href="https://github.com/CodyRWhite/llm-offload/actions/workflows/ci.yml"><img alt="Tests" src="https://github.com/CodyRWhite/llm-offload/actions/workflows/ci.yml/badge.svg?branch=integration"></a>
  <a href="https://github.com/CodyRWhite/llm-offload/releases"><img alt="Release" src="https://img.shields.io/github/v/release/CodyRWhite/llm-offload?include_prereleases"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-2ea44f"></a>
  <img alt="Status: early software" src="https://img.shields.io/badge/status-early%20software-d29922">
  <br>
  <a href="pyproject.toml"><img alt="Python 3.10 or newer" src="https://img.shields.io/badge/python-3.10%2B-3776ab?logo=python&amp;logoColor=white"></a>
  <a href="https://modelcontextprotocol.io"><img alt="MCP server" src="https://img.shields.io/badge/MCP-server-6f42c1"></a>
  <a href="https://github.com/CodyRWhite/llm-offload/pkgs/container/llm-offload"><img alt="Container image on ghcr.io" src="https://img.shields.io/badge/ghcr.io-llm--offload-333333?logo=github"></a>
</p>

<!-- mcp-name: io.github.codyrwhite/llm-offload -->

# LLM-Offload

LLM-Offload is an MCP server that hands small, well-described edits to models on your own servers, through a
[LiteLLM](https://github.com/BerriAI/litellm) gateway. Rewriting a README after a feature lands doesn't need a
frontier model. It needs a decent local one, and someone who checks the risky parts.

- **Few cloud tokens.** The cloud model passes file paths and a brief, never contents. It reads back only the flagged parts.
- **Checked before you see it.** Plain code validates each draft, a second local pass reviews it, and bad drafts are retried.
- **Only the change is kept.** White space and wrapping outside the edit are put back as they were.
- **Never in the way.** Servers busy? It says so at once, and the cloud model does the job itself.
- **Safe by construction.** It writes only the files you list, refuses secrets and protected branches, and never commits or pushes.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.svg">
    <img alt="Overview: the Claude Orchestrator in the cloud calls LLM-Offload on your machine over stdio. LLM-Offload calls a LiteLLM gateway, which sends each job to one of several model servers of different sizes. Open WebUI uses the same gateway. A busy or failed job goes to a cloud subagent instead." src="docs/images/overview-light.svg" width="800">
  </picture>
</p>

> **Status: early software (0.x).** The automated tests use a stand-in gateway. Parts were also tried by hand on a live
> LiteLLM with Ollama, in two small tests. Not tried yet: load on a full pool, the shared limit against a real service,
> and the HTTP transport. [What was tested and what was not](docs/limitations.md#what-was-tested)

## What It Looks Like

There are no screens to show. Claude Code calls a tool and gets a short answer. This is a real call to `offload_edit` and
its real answer, with only the folder shortened. A small stand-in played the gateway and the model, so you see how the tool
works here, not how good a model is.

The call:

```json
{
  "task": "docs",
  "brief": "The new --port option (src/cli.py) sets the port. Correct docs/setup.md, which says the port cannot be changed. Change nothing else.",
  "paths": ["docs/setup.md"],
  "context_paths": ["src/cli.py"],
  "repo": "/path/to/notes-app",
  "fallback_model": "haiku"
}
```

The answer:

```json
{
  "status": "done",
  "job_id": "docs-20261230T225219-cd86",
  "route": "local",
  "fallback_model": "haiku",
  "node": "small-host",
  "model": "small",
  "summary": "Replaced the statement that the port is fixed with the --port option.",
  "diffstat": " docs/setup.md | 6 +++++-\n 1 file changed, 5 insertions(+), 1 deletion(-)",
  "flagged": [
    {
      "file": "docs/setup.md",
      "hunk": "@@ -8,7 +8,11 @@",
      "reason": "shell commands in code block"
    },
    {
      "file": "docs/setup.md",
      "hunk": "@@ -8,7 +8,11 @@",
      "reason": "validator: command `notes-app` not found in repo or on PATH"
    }
  ],
  "patch_path": null,
  "rounds": 1,
  "critic": "ran"
}
```

The edit is now in the working tree, uncommitted. The cloud model looks at the flagged hunk and commits it:

```diff
-The port cannot be changed.
+To use another port, add `--port`:
+
+```bash
+notes-app serve --port 9000
+```
```

## What Is in It

| Part | What it does |
|---|---|
| [`offload_edit`](docs/usage.md#offload_edit) | Tool. Runs one edit on a local model and returns a summary and the hunks to review |
| [`offload_status`](docs/usage.md#offload_status) | Tool. A cheap look at what is free, and how long a job would wait |
| [`offload_report`](docs/usage.md#offload_report) | Tool. The full record of one job, for debugging |
| [Router](docs/how-it-works.md#1-router) | Picks a model group by size, speed and load, and optionally by the effort a job needs |
| [Telemetry](docs/telemetry.md) | One record per job, with tokens and an estimate of what the cloud would have spent |
| [Gateway files](deploy/README.md) | Example settings for LiteLLM, Ollama and Open WebUI, with a checklist |

The package is called `llm-offload-mcp`, the import package is `offload_mcp`, and the command is `offload-mcp`.

## How It Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/pipeline-dark.svg">
    <img alt="Pipeline: the router picks a model group or answers busy. The local model drafts whole files, plain code validates them, and a local critic reviews the diff. Errors go back to the draft, up to three rounds. What passes is flagged, applied to the working tree or a patch file, and returned to the orchestrator, which reviews the flagged hunks and commits." src="docs/images/pipeline-light.svg" width="800">
  </picture>
</p>

If no round gives a good draft, the job is `failed` and nothing is written. [How It Works](docs/how-it-works.md)
goes through each step.

## Install

You need Python 3.10 or newer, and a LiteLLM gateway that serves your model groups. No gateway yet? Follow the
[gateway checklist](deploy/README.md) first.

> [!WARNING]
> LLM-Offload is **not on PyPI**. Install it from the
> [releases of this repository](https://github.com/CodyRWhite/llm-offload/releases). Do **not** install `llm-offload-mcp` by
> its name alone. A package with that name on PyPI would not be this one.

```bash
pip install https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl
curl -o offload.yaml https://raw.githubusercontent.com/CodyRWhite/llm-offload/v0.1.1/config/offload.example.yaml
```

Set `gateway.url`, the model group names and the `context_tokens` of each group in `offload.yaml`, and export this
machine's gateway key as `LITELLM_API_KEY`. Then register the server with Claude Code:

```bash
claude mcp add offload --scope user -- offload-mcp --config /path/to/offload.yaml
claude mcp list
```

[Install](docs/install.md) also covers `uvx`, Docker, other MCP clients and a first job.

## Guides

| Guide | What it is for |
|---|---|
| [Install](docs/install.md) | From the GitHub release to a server that Claude Code can call |
| [Using It](docs/usage.md) | The tools, their answers, and the text for your `CLAUDE.md` |
| [Gateway Setup](deploy/README.md) | LiteLLM, its keys, Open WebUI and the firewall |
| [Model Servers](docs/model-servers.md) | Servers of different sizes, free memory, and one limit for all sessions |
| [Settings](docs/configuration.md) | Every setting, a full example, and effort routing |
| [How It Works](docs/how-it-works.md) | What happens to a job, step by step |
| [Troubleshooting](docs/troubleshooting.md) | Busy jobs, prompts that are too long, and replies that end badly |
| [Telemetry and Savings](docs/telemetry.md) | What is recorded, and how savings are estimated |
| [Security](docs/security.md) | What it reads, writes and runs, and what risk is left |
| [Limitations](docs/limitations.md) | What was tested, and what it cannot do |

Building a shared limit of your own? The [Lease Service Contract](docs/LEASE-API.md) describes the interface.
[Documentation](docs/INDEX.md) lists all documents.

## Contributing

The tests need no network and no GPU. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, the branch rules and the release steps.
Found a security problem? Please [report it in private](SECURITY.md).

## Sponsor

LLM-Offload exists so that your own GPUs can do the boring work. If it saves you tokens and you'd like to see it kept
maintained, [sponsorship](https://github.com/sponsors/CodyRWhite) helps cover GPU hardware time for testing
against real models, and the ongoing maintenance. Thank you either way for using it and for the bug reports.

## License

[MIT](LICENSE)
