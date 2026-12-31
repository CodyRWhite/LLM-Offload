# Install

From the GitHub release to a server that Claude Code can call. Most of it is copy and paste. The one part that needs some thought is your config.

## What You Need

- **Python 3.10 or newer.** Docker works too, if you'd rather not install Python.
- **`git`.** Jobs only run in git repositories.
- **A LiteLLM gateway that this machine can reach.** It has to serve the model group names in your config. No gateway yet? Go through the [gateway checklist](../deploy/README.md) first, then come back here.
- **A virtual key of that gateway for this machine.** Export it as `LITELLM_API_KEY`.

> [!WARNING]
> LLM-Offload is **not on PyPI**. It comes from the [releases of this repository](https://github.com/CodyRWhite/llm-offload/releases). Do **not** install `llm-offload-mcp` by its name alone. A package with that name on PyPI would not be this one.

## Install the Package

There are 3 ways to do this. Pick the one that fits, you only need one.

The package is called `llm-offload-mcp`, the import package is `offload_mcp`, and the command is `offload-mcp`.

### pip

```bash
pip install https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl
offload-mcp --help
```

If the help text shows up, it's installed.

### uvx

There's nothing to install first. `uvx` fetches the package when it starts the server:

```bash
uvx --from https://github.com/CodyRWhite/llm-offload/releases/download/v0.1.1/llm_offload_mcp-0.1.1-py3-none-any.whl \
  offload-mcp --config /path/to/offload.yaml
```

### Docker

```bash
docker pull ghcr.io/codyrwhite/llm-offload:latest     # or a pinned tag, e.g. :0.1.1
```

The image runs `offload-mcp` over stdio and reads `$OFFLOAD_CONFIG` (default `/config/offload.yaml`). It's built for amd64 and arm64.

## Create a Config

Start from the example, so you only have to change what's different for you:

```bash
curl -o offload.yaml https://raw.githubusercontent.com/CodyRWhite/llm-offload/v0.1.1/config/offload.example.yaml
```

Open it and set these:

- **`gateway.url`:** the address of your gateway.
- **The model group names:** they have to match the ones your gateway serves.
- **`context_tokens` for every group:** don't skip this one. Without it, a prompt that's too long [can't be checked](troubleshooting.md#prompts-that-are-too-long).

Everything else is in [Settings](configuration.md).

The server looks for its config in this order: `--config`, then `$OFFLOAD_CONFIG`, then `config/offload.yaml`.

## Register with Claude Code

Now tell Claude Code that the server exists:

```bash
claude mcp add offload --scope user -- offload-mcp --config /path/to/offload.yaml
claude mcp list
```

### With Docker

Mount your repositories at the **same absolute path** as on the host. Claude Code passes host paths as `repo`, so a different path inside the container won't be found:

```bash
claude mcp add offload --scope user -- \
  docker run -i --rm \
    -v /home/me/src:/home/me/src \
    -v /path/to/config:/config:ro \
    -v offload-telemetry:/data \
    -e LITELLM_API_KEY \
    ghcr.io/codyrwhite/llm-offload:latest --config /config/offload.yaml
```

- **The config mount is read-only.** Point the JSONL sink at `/data/telemetry.jsonl` in that config.
- **The container needs to reach the gateway**, not just the host.
- **The key has to be passed in.** That's the `-e LITELLM_API_KEY` line.

### With Another MCP Client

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

The server speaks stdio. `--transport streamable-http` starts it over HTTP instead, however that way [has not been tried yet](limitations.md#not-tried-yet).

## Try a First Job

Start small. A one line fix in a README is perfect.

1. **Check the connection.** Ask Claude Code to call `offload_status`. `gateway_reachable` should be `true`. Any group listed under `no_context_limit` still needs its `context_tokens`.
2. **Get on a branch.** In a repository, switch to a branch other than `main` or `integration`. The file you want to edit can't have uncommitted changes.
3. **Hand over one small edit.** Ask for a documentation edit with `offload_edit`, then read the whole diff. The prompts haven't been tuned for every model, so check the first drafts carefully.
4. **Make it a habit.** Add the [text for your `CLAUDE.md`](usage.md#text-for-your-claudemd), so your sessions know when to use it without being told.

Did it work? Before you rely on it, check these on a scratch repository too:

- **Repeat jobs:** 5 docs jobs in a row come back `done`, every edited command is flagged, and `git status` shows only the files you meant.
- **Several at once:** 3 or more jobs at the same time go to the groups that fit them, or come back `busy`.
- **No waiting around:** a call with `max_wait_s` set to 1 on a slow group comes back `busy`, and your session does the job in the cloud.
- **Tracking:** LiteLLM's spend logs show the calls under `offload@<hostname>`.

If a job comes back `busy` or `failed`, its `reason` says why. [Troubleshooting](troubleshooting.md) covers the common ones.

## Update or Remove

To update, install the newer release the same way and start a new session.

To remove it:

```bash
claude mcp remove offload --scope user
pip uninstall llm-offload-mcp
```
