# Install

This guide takes you from the GitHub release to a server that Claude Code can call.

## What you need

- Python 3.10 or newer, or Docker.
- `git`: jobs run in git repositories only.
- A LiteLLM gateway that this machine can reach, serving the model group names of your config. The
  [gateway checklist](../deploy/README.md) sets one up.
- A virtual key of that gateway for this machine, exported as `LITELLM_API_KEY`.

> [!WARNING]
> The package is **not on PyPI**. It comes from the
> [releases of this repository](https://github.com/CodyRWhite/llm-offload/releases). Don't install `llm-offload-mcp` by
> its name alone: a package of that name there would not be this one.

## Install the package

Choose one of the three ways.

### pip

```bash
pip install https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl
offload-mcp --help
```

### uvx

Nothing to install first. `uvx` fetches the package when it starts the server:

```bash
uvx --from https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl \
  offload-mcp --config /path/to/offload.yaml
```

### Docker

```bash
docker pull ghcr.io/codyrwhite/llm-offload:latest     # or a pinned tag, e.g. :0.1.1
```

The image runs `offload-mcp` over stdio and reads `$OFFLOAD_CONFIG` (default `/config/offload.yaml`). It is built for
amd64 and arm64.

## Create a config

```bash
curl -o offload.yaml https://raw.githubusercontent.com/CodyRWhite/llm-offload/v0.1.1/config/offload.example.yaml
```

Edit `gateway.url` and the model group names. Give every group its `context_tokens`: without it, a prompt that is too
long [cannot be checked](troubleshooting.md#prompts-that-are-too-long). All settings are in
[Settings](configuration.md).

The server looks for its config in this order: `--config`, then `$OFFLOAD_CONFIG`, then `config/offload.yaml`.

## Register with Claude Code

```bash
claude mcp add offload --scope user -- offload-mcp --config /path/to/offload.yaml
claude mcp list
```

### With Docker

Mount your repositories at the same absolute path as on the host, because the orchestrator passes host paths as `repo`:

```bash
claude mcp add offload --scope user -- \
  docker run -i --rm \
    -v /home/me/src:/home/me/src \
    -v /path/to/config:/config:ro \
    -v offload-telemetry:/data \
    -e LITELLM_API_KEY \
    ghcr.io/codyrwhite/llm-offload:latest --config /config/offload.yaml
```

- The config mount is read-only, so point the JSONL sink at `/data/telemetry.jsonl` in that config.
- The container must be able to reach the gateway.
- `LITELLM_API_KEY` must be passed in (`-e LITELLM_API_KEY`).

### With another MCP client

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

The server speaks stdio. `--transport streamable-http` starts it over HTTP instead; that way
[has not been tried yet](limitations.md#not-tried-yet).

## Try a first job

1. Ask Claude Code to call `offload_status`. `gateway_reachable` should be `true`. Groups listed under
   `no_context_limit` still need their `context_tokens`.
2. In a repository, switch to a branch other than `main` or `integration`, with no uncommitted changes in the file you
   want to edit.
3. Ask for one small documentation edit with `offload_edit`, and read the whole diff. The prompts have not been tuned
   for every model, so check the first drafts carefully.
4. Add the [text for your `CLAUDE.md`](usage.md#text-for-your-claudemd), so that sessions know when to use it.

Before you rely on it, also check these on a scratch repository:

- Five docs jobs in a row come back `done`, every edited command is flagged, and `git status` shows only the files you meant.
- Three or more jobs at once go to the groups that fit them, or come back `busy`.
- A call with `max_wait_s` set to 1 on a slow group comes back `busy`, and your session does the job in the cloud.
- LiteLLM's spend logs show the calls under `offload@<hostname>`.

If a job is `busy` or `failed`, its `reason` says why. [Troubleshooting](troubleshooting.md) has the common ones.

## Update or remove

To update, install the newer release the same way and start a new session. To remove it:

```bash
claude mcp remove offload --scope user
pip uninstall llm-offload-mcp
```
