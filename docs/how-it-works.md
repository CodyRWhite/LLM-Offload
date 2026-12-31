# How It Works

This is what happens to a job between the call and the answer. You don't need any of it to use LLM-Offload. It does help
when you wonder why a job was `busy`, was retried or was refused.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="images/pipeline-dark.svg">
    <img alt="Pipeline: the router picks a model group or answers busy. The local model drafts whole files, plain code validates them, and a local critic reviews the diff. Errors go back to the draft, up to three rounds. What passes is flagged, applied to the working tree or a patch file, and returned to the orchestrator, which reviews the flagged hunks and commits." src="images/pipeline-light.svg" width="800">
  </picture>
</p>

LLM-Offload talks only to the gateway, over its OpenAI-compatible API, and never to the model servers. LiteLLM picks the
server inside a model group.

## 1. Router

The router decides at once whether the job can run, and where. A job is `busy` immediately

- during a cooldown,
- when all `max_agent_slots` are in use (with `queue_wait_s` it polls that long first), or
- when the estimated wait is more than `max_wait_s`.

Groups whose context window or file limit is too small for the job are skipped. The task's first fitting group is tried.
On a 408, a 429, a 503 or another 5xx from it, the next one is tried. If all are busy, the cooldown starts and the job is `busy`.
When the gateway itself can't be reached, the job is `busy` if it has made no call yet, and otherwise `failed` and
retryable. Both start the cooldown.

**Learning speeds.** The wait is estimated for the reply this job should give, about the size of its files.

- A group whose speed isn't known starts usable, and its speed is learned as a moving average (EWMA).
- Only replies of at least `min_sample_tokens` (200) count, because a short one mostly measures how fast the prompt is read.
- One measurement can make a group look faster than its first guess, but never slower. It takes two to take a group out.
- A learned speed that keeps a group out of `max_wait_s` with an empty queue is forgotten after `relearn_after_s`
  (5 minutes), so that a slow moment can't lock a group out for good. A smaller `max_wait_s` in a call, and
  `offload_status`, never delete it.

## 2. Draft

The local model gets the brief, the context files and the target files. It returns every changed file in full, between
`<<<FILE path>>>` and `<<<END>>>` markers. Why whole files? Small models write broken diffs, so the server computes the diff
itself.

## 3. Validate

This step is plain code, no model. An error sends the job back to the draft:

- a file that isn't in `paths`, output that can't be parsed, or a file marker inside a file,
- code fences that don't close,
- `.py` that doesn't compile (`py_compile`), `.sh` that fails `bash -n`, invalid JSON or YAML,
- a docs file that shrinks by more than 60 percent.

Softer findings become flags: relative links to nothing, paths in backticks that don't exist, and unknown commands in
code blocks.

## 4. Critic

A second local pass reviews the diff against the context files and returns a list of issues. A severe one sends the job
back to the draft with the issues attached. The others become flags. If the critic couldn't run, the answer says so with
`critic_skipped` and a `warning`.

## 5. Retry

A job gets up to `max_rounds` drafts (default 3). Each round starts again at the first group that can take the job, also
when that group wrote the bad draft. Moving on to the next group is for failed calls, not for bad drafts.
With [memory checks](model-servers.md#free-memory-one-pc-per-group), later rounds stay with the PC that has the model loaded.

After the last round the job is `failed` and nothing is written.

## 6. Flag

These are always listed in `flagged`, each with its file, hunk and reason:

- hunks that touch code fences, shell commands or config blocks,
- hunks that match one of the `flag_patterns`, for example text about firmware or `sudo`,
- every warning of the validation and every issue of the critic.

## 7. Apply

`mode="write"` puts the edits in the working tree, uncommitted. `mode="patch"` writes
`.offload/patches/<job_id>.patch` and leaves the tree alone.

Right before that, every target is compared with what was read at the start, and the git checks run again. If anything
changed meanwhile, the job is `failed` (retryable) and nothing is written.

Files are replaced, not written in place: each is written next to its target and renamed, all of them or none. So

- a target without write permission, or with other hard links, is refused in `write` mode (a patch is still made),
- extended attributes are copied to the new file where the platform allows it.

## 8. Result

The summary, the diffstat and the flagged hunks go back to the orchestrator. It reads only the flagged hunks and commits.

## Only the Change Is Kept

A model returns whole files, and copying is where it does damage. Non-breaking spaces become ordinary ones, a blank line
appears at the end, untouched lines are wrapped anew, or the line that frames the file in the prompt
(`=== END TARGET FILE ===`) ends up in it. So before a draft is validated, reviewed or written,
[`offload_mcp/keep.py`](../offload_mcp/keep.py) compares it with the original.

| Part | What happens |
|---|---|
| Lines whose words did not change | White space, special spaces, line wrapping and the end of the file are put back to the original |
| Changed lines | Special spaces are put back. Ordinary spaces, columns that moved with the edit and the wrapping of the changed paragraph stay as the model wrote them |
| Indentation | It stays when a run of lines moved right beside a change, such as a block put inside an `if`. Elsewhere it is put back |
| Line ends, byte order mark, missing final line break | They stay as they were. A file with both kinds of line end is refused before any call |
| Framing lines of the prompt | Removed from the start and the end of the answer. One in the middle, or a file that has such lines itself, is refused |

**What is not certain is not written.** These go back to the model with the reason, and fail the job if the next rounds
don't help:

- words put in exactly where a non-breaking space was,
- a lone change of indentation in Python or YAML,
- tabs swapped for spaces around the edit,
- a file indented anew.

An answer that changed nothing but white space fails at once, so edits of white space alone can't be offloaded.

`restored` in the answer says how many places were put back per file.
