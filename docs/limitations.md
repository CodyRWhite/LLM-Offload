# Limitations

What was tested, what wasn't, and what LLM-Offload can't do. Better to read it here than to find out halfway through a job.
It's early software (0.x), so settings can still change.

## What Was Tested

**Automated tests.** All of them use a fake gateway (`httpx.MockTransport`) and hand-written replies that follow the
documented shapes of LiteLLM and Ollama (`tests/test_realistic.py`). None were recorded from a live system.

**By hand, on a live LiteLLM and Ollama.** These were small tests, not a proof:

| Test | What it showed |
|---|---|
| Prompts longer than the context window, on Ollama 0.40.25 | Ollama cuts them silently. The limits of the [check after the reply](troubleshooting.md#after-the-reply-was-it-cut) come from these measured cuts |
| `truncate: false`, on two servers with Ollama 0.40.25 | Ollama refuses such prompts with HTTP 400 instead |
| Jobs with one small thinking model | The shape of the `usage` block, thinking in `reasoning_content`, and answers that run out of room. A 429 from the gateway's own parallel limit had no `Retry-After` |
| 9 jobs with one 35B model in two groups, text only | `think: false` makes drafts 2 to 5 times faster, but the critic misses more |
| The size estimate, in both tests with jobs | 1.15 to 1.4 times the real count for text and code, up to 4 % too low for numbers |

## Not Tried Yet

- The gateway under load: 429, 503 and `Retry-After` when a pool is really full.
- That the `x-litellm-*` response headers arrive as documented, and that `user_header_mappings` works.
- The check for a cut prompt, end to end against a live system.
- Prompts that are too long on servers other than Ollama. A refusal is recognised by the text of the error, matched by pattern.
- Qwen3 `<think>` output inside the answer, as the servers really send it.
- The learned speeds against real ones.
- Whether the tags and metadata of each call land in LiteLLM's spend logs, and whether `/health/liveliness`, which
  `offload_status` asks, answers without a key.
- The lease client against a real service. Only a fake one exists.
- The `streamable-http` transport.

The prompts have not been tuned on real Qwen output. Check the first drafts carefully.

## Known Limits

- **Files that contain the answer format** cannot be edited: a line `<<<FILE ...`, or one that ends in `<<<END>>>`, as in the
  sources of this project. The job fails and says so.
- **One job per file** holds inside one process. Two sessions that finish at the same moment are caught by the comparison
  before writing, except within the last few milliseconds.
- **A cancelled request** still leaves its edit in the working tree if it was cancelled in the instant the files were written.
- **Sizes are estimated** from the number of characters, not with a tokenizer, and can come out slightly low for numeric data.
  The check for a cut prompt is only as good as the usage block of the server. See
  [Prompts That Are Too Long](troubleshooting.md#prompts-that-are-too-long).
- **Free memory** on a model server is checked only with
  [`groups.<name>.memory`](model-servers.md#free-memory-one-pc-per-group). Without it, keep other heavy work off a server
  while a model loads, or load models ahead of time.
- **Options in the text** are checked against `--help` only for commands that you allow-list.
- **Edits of white space alone** cannot be offloaded. See [Only the Change Is Kept](how-it-works.md#only-the-change-is-kept).
- **Code edits** (`task="code"`) come second after docs. Track the [redo rate](telemetry.md#is-it-worth-it) before you rely on
  them.
