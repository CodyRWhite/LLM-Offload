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

> **Status: early software (0.x).** Parts were tried on a live LiteLLM with Ollama, in two small tests. Not tried yet: load
> on a full pool, the shared limit against a real service, and the HTTP transport.
> [What was tested and what was not](docs/limitations.md#what-was-tested)

## Install

You need Python 3.10 or newer, and a LiteLLM gateway that serves your model groups. No gateway yet? Follow the
[gateway checklist](https://github.com/CodyRWhite/LLM-Offload/wiki/Gateway-Setup) first.

> [!WARNING]
> LLM-Offload is **not on PyPI**. Install it from the
> [releases of this repository](https://github.com/CodyRWhite/llm-offload/releases). Do **not** install `llm-offload-mcp` by
> its name alone. A package with that name on PyPI would not be this one.

```bash
pip install https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl
curl -o offload.yaml https://raw.githubusercontent.com/CodyRWhite/llm-offload/v0.1.1/config/offload.example.yaml
```

Set `gateway.url`, the model group names and the `context_tokens` of each group in `offload.yaml`, and export this
machine's gateway key as `LITELLM_API_KEY`. The key does **not** go in the file. Then register the server with Claude Code:

```bash
claude mcp add offload --scope user -- offload-mcp --config /path/to/offload.yaml
claude mcp list
```

Curious what comes back? Here is [a real call and its answer](docs/usage.md#a-real-call).

## Guides

The guides are in the [wiki](https://github.com/CodyRWhite/LLM-Offload/wiki).

| Guide | What it is for |
|---|---|
| [Install](https://github.com/CodyRWhite/LLM-Offload/wiki/Install) | The full way, also with `uvx`, Docker or another MCP client, and a first job |
| [Using It](https://github.com/CodyRWhite/LLM-Offload/wiki/Using-It) | The three tools, their answers, and the text for your `CLAUDE.md` |
| [Gateway Setup](https://github.com/CodyRWhite/LLM-Offload/wiki/Gateway-Setup) | LiteLLM, its keys, Open WebUI and the firewall |
| [Model Servers](https://github.com/CodyRWhite/LLM-Offload/wiki/Model-Servers) | Servers of different sizes, free memory, and one limit for all sessions |
| [Settings](https://github.com/CodyRWhite/LLM-Offload/wiki/Settings) | Every setting, a full example, and effort routing |
| [How It Works](https://github.com/CodyRWhite/LLM-Offload/wiki/How-It-Works) | What happens to a job, step by step |
| [Troubleshooting](https://github.com/CodyRWhite/LLM-Offload/wiki/Troubleshooting) | Busy jobs, prompts that are too long, and replies that end badly |
| [Telemetry and Savings](https://github.com/CodyRWhite/LLM-Offload/wiki/Telemetry-and-Savings) | What is recorded, and how savings are estimated |

Two more pages are in the repository: [Security](docs/security.md) says what it reads, writes and runs, and what risk is left.
[Limitations](docs/limitations.md) says what it can't do. [Documentation](docs/INDEX.md) lists everything.

## Contributing

The tests need no network and no GPU. [CONTRIBUTING.md](CONTRIBUTING.md) has the setup, the branch rules and the release steps.
Found a security problem? Please [report it in private](SECURITY.md).

## Sponsor

LLM-Offload exists so that your own GPUs can do the boring work. If it saves you tokens and you'd like to see it kept
maintained, [sponsorship](https://github.com/sponsors/CodyRWhite) helps cover GPU hardware time for testing
against real models, and the ongoing maintenance. Thank you either way for using it and for the bug reports.

## License

[MIT](LICENSE)
