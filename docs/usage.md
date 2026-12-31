# Using It

How to hand over an edit, what comes back, and what to do with it. Normally you don't call these tools yourself. The
*orchestrator* does: that's the cloud model in your Claude Code session.

## offload_status

A cheap look at what is free, for when you're not sure. It takes no parameters.

| Field | Meaning |
|---|---|
| `local_available` | Whether a job can run locally now |
| `gateway_reachable` | Whether the gateway answers |
| `inflight`, `slots` | Calls that run now, and the most that may run in this process |
| `cooldown_s` | Seconds left of the pause after the gateway said that it is full |
| `tps`, `est_wait_s` | Per model group: tokens per second (`null` until known) and the estimated wait |

Configured groups also show their limits and their own `inflight`. `no_context_limit` lists groups without
`context_tokens`. With [effort routing](configuration.md#effort-routing), the mapping is shown too.

## offload_edit

Runs one edit.

| Parameter | Meaning |
|---|---|
| `task` | `docs` or `code` |
| `brief` | Self-contained instructions. The local model cannot explore or ask |
| `paths` | Files that the model may change, relative to the repository. Files that don't exist may be created |
| `repo` | Absolute path of the repository |
| `fallback_model` | The cloud model that you would use for this job, see [below](#choosing-fallback_model) |
| `context_paths` | Optional. Read-only files with the facts to use |
| `mode` | Optional. `write` (default) edits the working tree, `patch` writes `.offload/patches/<job_id>.patch` |
| `job_id` | Optional. Your own ID for the job |
| `max_wait_s` | Optional. Overrides the wait limit of the config |

**Before it starts**, the repository must be on a branch that is not protected (`main` and `integration` are, by
default), with no uncommitted changes in `paths`.

**Paths are read exactly as written.** `./`, `//` and `..` are folded. `~`, `$HOME` and `*` are ordinary characters. An
odd spelling is refused, never corrected: white space around a name, a backslash, control or invisible characters,
decomposed accents, or an absolute path.

**One job at a time** works on a file. A second one for the same file returns `busy`.

### Choosing fallback_model

`fallback_model` is required. Name the cloud model that you would run this job on yourself, and will if the job comes
back `busy` or `failed`: for example `haiku`, `sonnet` or `opus`. The savings estimate uses it as its baseline. With
[effort routing](configuration.md#effort-routing) it also picks the local tier, so choose it by the effort the job needs.
It must be 1 to 64 characters of `[A-Za-z0-9._:-]`.

### What Comes Back

| Field | When | Meaning |
|---|---|---|
| `status` | Always | `done`, `busy` or `failed` |
| `job_id`, `route`, `fallback_model` | Always | Which job it was. `route` is `local` for a job that is `done`, else the same as `status` |
| `node`, `model` | Always | The server and the model group that did the work, or `null` if none did |
| `summary`, `diffstat` | `done` | What changed, in a sentence and in numbers |
| `flagged` | `done` | The hunks to review, each with `file`, `hunk` and `reason` |
| `patch_path` | `done` | The patch file, in `patch` mode |
| `rounds` | Always | How many drafts it took |
| `critic` | `done` | Whether the local critic ran |
| `restored` | `done`, if any | How many places outside the change were put back, per file. See [Only the Change Is Kept](how-it-works.md#only-the-change-is-kept) |
| `critic_skipped`, `warning` | `done`, if so | The critic could not run: read the full diff |
| `unbudgeted` | If so | The [lease service](model-servers.md#one-limit-for-all-sessions) could not be reached, so the job ran under the local limit |
| `lease_lost` | If so | The shared slot was lost while the job ran. `unbudgeted` is set too |
| `reason` | `busy`, `failed` | Why |
| `best_est_wait_s` | `busy`, if known | The shortest estimated wait |
| `retryable` | `failed` | Whether a second try makes sense |

A longer sample, with illustrative values:

```json
{
  "status": "done",
  "job_id": "20261214-a1b2c3",
  "route": "local",
  "fallback_model": "sonnet",
  "node": "medium-host",
  "model": "qwen3-coder-next",
  "summary": "Rewrote the install section and updated the config table to match the new flags.",
  "diffstat": " README.md | 41 +++++++++++++++++++++++-----------\n 1 file changed, 28 insertions(+), 13 deletions(-)",
  "flagged": [
    {"file": "README.md", "hunk": "@@ -12,6 +12,9 @@", "reason": "touches code fence"},
    {"file": "README.md", "hunk": "@@ -40,4 +43,4 @@", "reason": "matches flag pattern: sudo"}
  ],
  "patch_path": null,
  "rounds": 2,
  "critic": "ran"
}
```

### A Real Call

This is a real call to `offload_edit` and its real answer, with only the folder shortened. A small stand-in played the
gateway and the model, so you see how the tool works here, not how good a model is.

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

## offload_report

Takes a `job_id` and returns the full [telemetry record](telemetry.md) of that job. It's for debugging only.

## What to Do with the Answer

| Answer | Do this |
|---|---|
| `done` | Read `summary` and `diffstat`, then the flagged hunks: `git diff -U3 -- README.md`, and jump to the `@@` header. Fix or reject, then commit |
| `done` with `critic_skipped` | No local critic looked at it. Read the full diff |
| `busy` | Don't wait or poll. Give the same brief to a cloud subagent |
| `failed`, `retryable: true` | Try once more, then use the cloud subagent. Never loop |
| `failed`, `retryable: false` | Read `reason` and fix what it names, or use the cloud subagent |

Nothing is ever committed or pushed for you. For edits of running text, read the whole diff. A small model can drop a
sentence, and [a quiet critic is no evidence](troubleshooting.md#limiting-thinking-and-output).

## Text for Your CLAUDE.md

Put this in the `CLAUDE.md` of the projects that should use LLM-Offload. Keep it stable, because each edit breaks
prompt caching.

```markdown
## Offloading to local models
- Docs phases (README, guides, changelogs, comments/docstrings) go to `offload_edit` with task="docs".
- Pass **paths, never file contents**. Put source-of-truth files in context_paths.
- Set `fallback_model` to the cloud model the job needs (haiku: mechanical, sonnet: needs judgement, opus: hard). With effort routing it also picks the local tier.
- The brief must be self-contained: goal, audience, what to change, what not to touch, facts to use.
- Batch: one docs job per feature merge, not per change.
- On `done`: read `summary` + `diffstat`, then `git diff` only the flagged hunks. Fix or reject, then commit.
- On `done` with `critic_skipped: true`: no local critic reviewed it, so read the full diff.
- On `busy`: spawn a cloud subagent with the same brief. Don't wait or poll.
- On `failed` with retryable=true: retry once, then use the cloud subagent. Never loop.
- On `failed` with retryable=false: read `reason`, fix the precondition, or use the cloud subagent.
```
