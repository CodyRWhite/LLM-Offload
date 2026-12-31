# Security

A local model gets to edit your files, so it's fair to ask what stops it from doing more. In short: LLM-Offload changes
only the files you list, refuses sensitive ones, never runs what a model wrote, and never commits or pushes. This page
has the details of what it reads, writes and runs, and what risk is left.

Found a security problem? Please [report it in private](../SECURITY.md).

## Files It Never Reads

The server reads files itself, so Claude's own read restrictions do **not** apply to it. It has its own deny-list for `paths`
and `context_paths`, on by default:

- `.env*`, `*.pem`, `*.key`, `id_*` keys, credentials files, `*.tfstate` and similar,
- everything in `secrets/`, `.ssh/`, `.aws/` and similar folders.

`*.example` templates are exempt. The complete list is `DEFAULT_DENY_PATHS` in
[`offload_mcp/config.py`](../offload_mcp/config.py). Add your own patterns with `pipeline.deny_paths`.

The list is applied after `..` is folded and links are resolved, so a link named `notes.md` that points at `.env` is refused.
The job fails before anything is read, and names each refused path. Hard links are not detected.

## Files It May Change

- The model may write only the files in `paths`. Any other file it returns is rejected.
- Absolute paths, ways out through `..` or links, and anything under a `.git` (also behind a link) are rejected.
- A target may not be a link or lie behind one. A context file may be a link only if the file it leads to is listed too.
- Files above `max_file_bytes` and binary files are refused.

## What It Runs

Only these, never the output of a model:

- `py_compile` for `.py` files, inside its own process,
- `bash -n` for `.sh` files,
- `<cmd> --help` for commands that you list in `allowlisted_commands` (empty by default).

## Git

LLM-Offload never commits or pushes. It refuses to run

- on a protected branch: `main` and `integration` by default, names or patterns,
- when target files have uncommitted changes, are ignored by git, or are marked `skip-worktree` or `assume-unchanged`,
  because git would have no copy of what gets replaced.

Context files that git ignores are refused too, since they are often private. `pipeline.allow_ignored_context: true` allows
them. `mode="patch"` leaves the working tree untouched.

## Keys and Network

- It holds no Anthropic API key. The orchestrator does the cloud fallback.
- The LiteLLM virtual key is read from an environment variable that the config names. It is never stored in the config or
  logged. Give each LLM-Offload host its own.
- Let the firewall admit only the gateway to the Ollama ports.
- Optionally, also put a [proxy that checks a key](../deploy/README.md#8-optional-a-key-checking-proxy) in front of every model
  server, in addition to the firewall.
- Keep the addresses of model servers stable. If one changes, the server looks offline.

## The Risk That Is Left

- **Plausible but wrong text can pass both local checks.** That is why commands, config and text about hardware are always
  flagged for review. Read the flagged hunks, do **not** skim them.
- **Prompt injection is not fully solvable.** Files of the repository are treated as untrusted input to the model, and the
  list of allowed files limits what it can touch.
