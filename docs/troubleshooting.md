# Troubleshooting

A job came back `busy` or `failed`? The answer has a reason, and this page tells you what it means and what to do. Further
down it covers how LLM-Offload protects itself against prompts that were cut and replies that end badly.

## Quick Answers

| What you see | What to do |
|---|---|
| `busy` | Your servers are full, slow or in a cooldown. Use a cloud subagent. Don't wait. `offload_status` shows each group |
| `busy` for one effort, always | The list for that label is empty or its groups are too slow. See [Effort Routing](configuration.md#effort-routing) |
| `busy`, "no model PC is free" | The [memory check](model-servers.md#free-memory-one-pc-per-group) found no PC with room. The reason says what each one answered |
| `failed`, protected branch or uncommitted changes | Switch to a topic branch, and commit or stash the target files |
| `failed`, a path is refused | It is on the [deny-list](security.md#files-it-never-reads), a link, ignored by git, or oddly spelled |
| `failed`, too long for every group | Split the job, or raise the context window on the server **and** `context_tokens` |
| "ran out of room", thinking included | The model thinks too long. See [Limiting Thinking and Output](#limiting-thinking-and-output) |
| A 401 or 403 of the gateway | Check that the virtual key is set in the environment that starts LLM-Offload |
| A model server that looks offline | Its address may have changed. See [stable addresses](../deploy/README.md#9-stable-server-addresses) |
| `no_context_limit` in `offload_status` | Give those groups their `context_tokens` |

## Prompts That Are Too Long

**Ollama does not refuse a prompt that is longer than the context window.** It answers HTTP 200 with a normal-looking
answer and no warning, and part of the prompt is missing.

This was measured on Ollama 0.40.25 with a model set to 16384 tokens of context, on `/api/chat` and on
`/v1/chat/completions` alike:

| Sent | What was left |
|---|---|
| One message of 24,669 tokens | 8,194 tokens. Its start was lost |
| Many messages | 15,653 tokens. The oldest were dropped until the rest fitted |

The prompt token count in the reply is taken after the cut. A draft written from half a file is bad. A critic that never
saw the text and answers `[]` is worse. LiteLLM adds no check by default, so LLM-Offload checks twice.

### Before the Call: Does It Fit?

Every call is checked against the group's `context_tokens`: the first draft, each retry (whose prompt grows by the list of
errors) and the critic. The estimated prompt, plus the expected answer, plus `context_reserve_tokens` for the system
prompt and the model's thinking must fit. Otherwise the group isn't used.

Groups without `context_tokens` have no such check. A warning is logged once at the start, and `offload_status` lists them
under `no_context_limit`. Give every group its `context_tokens`.

**The estimate is on the high side on purpose** (`router.dense_estimate`, on by default):

| Text | Counted as |
|---|---|
| Letters and spaces | 1 token per `chars_per_token` (3.5) characters |
| An ASCII digit | 1 token. Qwen tokenizers split numbers into single digits, confirmed with the published Qwen3 `tokenizer.json` |
| ASCII punctuation | 0.7 token |
| Any other character | 1 token |
| Long runs without spaces and at least 10 % digits (hex, UUIDs, base64, hashes) | 0.9 token per character that is not a digit |

<details>
<summary>How good the estimate is</summary>

Compared with the true count of the Qwen3 tokenizer. The dense kinds were random samples of 35 to 40 KB. "Old" is the
plain length divided by `chars_per_token`, which `dense_estimate: false` brings back.

| Text | Now | Old |
|---|---|---|
| Digits | 1.00x | 0.29x |
| CSV of decimals | 0.99x | 0.29x |
| Hex | 1.09x | 0.32x |
| Base64 | 1.24x | 0.39x |
| UUID lines | 1.07x | 0.32x |
| Log lines | 1.05x | 0.37x |
| Minified JSON | 1.18x | 0.47x |
| Japanese | 1.77x | 0.51x |
| Python of this repository | 1.40x | 1.15x |
| YAML of this repository | 1.31x | 1.12x |
| Markdown of this repository | 1.31x | 1.11x |
| German | 1.55x | 1.24x |

Ordinary text and code come out 1.3 to 1.4 times too high on purpose and lose a little capacity. That is the price of not
counting the dense kinds too low.

It isn't always high. In a second live test it was 1.15 to 1.3 times high for text and code, and up to 4 % **low** for
numeric CSV data and for a diff of numbers. The reserve covered that. Only a small window with little spare room
wouldn't be covered.

The check can't know the tokenizer of your model. A model that groups digits (some Llama tokenizers take three at a time)
is counted too high. A model with a poorer tokenizer for some text may still be counted too low.

</details>

### After the Reply: Was It Cut?

If the reply has a usage block, it is discarded when one of these is true. It is then never applied, and never counts as a
review.

1. **Fewer prompt tokens than the text can hold.** The limit is the number of characters, with runs of one repeated
   character counted as two, divided by `router.cut_min_chars_per_token` (6). Real text has 2 to 5 characters per token,
   and the template around the messages only adds tokens, so a short prompt doesn't trip it.
2. **Prompt plus answer reached `context_tokens`.** The start may have shifted out while the model was writing.
3. **The prompt leaves less room than the answer needs.** A server cuts down to just under the window, so a small cut
   shows up this way.

A discarded reply moves the call to the next allowed group. When none is left, the job is `failed` (`retryable: false`)
with the reason. A discarded review gives `critic: skipped` and the usual warning. No cooldown starts.

A false alarm costs one job, which the cloud then does. A miss costs correctness, so the limits lean to alarming.
`cut_check: false` switches the check off.

<details>
<summary>Prompt tokens that a gateway reports apart</summary>

Some gateways report cached prompt tokens apart from `prompt_tokens`. They are added first: the largest of
`prompt_tokens_details.cached_tokens`, `cache_read_input_tokens`, `prompt_eval_cached_count` and
`cache_creation_input_tokens`. They aren't summed, because the same number may appear under two names.

They are added only when that figure is larger than `prompt_tokens`. Otherwise it is taken to be inside it already, because
adding it again would hide a cut. If a gateway keeps a smaller cached figure apart, the count stays low and the result is a
false alarm (one job), never a hidden cut.

</details>

### What Stays Unprotected

- **Replies without a usage block.** They are recorded with null tokens, there is nothing to compare, and a warning is logged.
- **A group without `context_tokens`:** the check before the call, and points 2 and 3 after the reply. Point 1 still applies.
- **Text that is too long but estimated as fitting**, since the tokenizer of the model isn't known. Point 1 can't help
  with dense text: a cut to about half the window is only seen when the text has more than about 3 characters per token. For
  dense text the estimate before the call is the only protection.
- **A cut that stays above all three limits**, for example of a server that cuts the prompt and still reports the full count.
- **A `context_tokens` larger than the context the server really runs with.** Keep it equal to `OLLAMA_CONTEXT_LENGTH`, or
  the model's `num_ctx`.

A canary, a marker that the answer must repeat, wasn't added. It would change the answer format of both stages (the critic
must return only JSON), it notices only a lost start, and a small model that drops or rewrites it would raise false alarms
that can't be measured without real servers.

### Making the Server Refuse Instead

Ollama's own API has a `truncate` field on `/api/chat`, and `truncate: false` keeps every message. Set it in the gateway, so
that every client is covered: `extra_body: {truncate: false}` under the deployment's `litellm_params`, as in
[`deploy/litellm.config.yaml`](../deploy/litellm.config.yaml).

> [!WARNING]
> Use `truncate: false` alone. Don't add `shift: false` for now: on Ollama 0.40.25 a request with an image plus
> `shift: false` crashed the whole Ollama server. This was seen twice on a live server. Text requests were fine.

**What was seen** with `ollama_chat/` and Ollama 0.40.25:

- On a live LiteLLM, the field arrives at the top level of the `/api/chat` request. A prompt that is too long gets HTTP 400
  at once, with and without streaming, and the server takes the next request normally.
- `truncate: false` alone was tested through a separate test LiteLLM, with one long message and with many messages, each
  with and without streaming. All got HTTP 400 on two servers, and a short request right after worked.
- LLM-Offload recognises that 400 and tries the next group.

**What to know about it:**

- Without `shift: false`, Ollama may drop the older half of the context while a long answer is written, with HTTP 200 and no
  notice. LLM-Offload discards such a reply (point 2 above), whatever its `finish_reason`. A chat UI on the same gateway has
  no such check: there the model can lose track of the earlier conversation unnoticed. The text already written stays. How
  often this happens wasn't measured.
- A text-only model answers a request that contains an image with HTTP 400 when `truncate` is false. This was reported from a
  live deployment, not measured here.
- Ollama's `/v1/chat/completions` doesn't read `truncate`.
- One group can also get request fields from LLM-Offload, with `groups.<name>.extra_body` (merged over
  `gateway.extra_body`).
- LiteLLM's `enable_pre_call_checks` can refuse a prompt that is too long, but only for a deployment whose `model_info` sets
  `max_input_tokens`. It counts with LiteLLM's default tokenizer, not the model's, and doesn't count the answer. Treat it as
  an extra, not as a replacement.
- Not checked: other and later versions of Ollama (the crash may be fixed there), and `truncate` sent by a client through
  `groups.<name>.extra_body`.

## Replies That End Badly

This part is about thinking models, empty answers and answers that were cut off. In the first live test, with a small thinking model behind
LiteLLM and Ollama, the gateway returned the thinking in `message.reasoning_content`, apart from `message.content`, and
counted it in `completion_tokens`. The `usage` block had only `prompt_tokens`, `completion_tokens` and `total_tokens`, with
no cached field, also when the same prompt was sent again.

| Reply | What LLM-Offload does |
|---|---|
| **`finish_reason: "length"`**: the model ran out of room, usually while thinking (in one run 6,860 tokens for a 5 KB file) | Discards it and tries the next group. The reason says "ran out of room ... thinking included". If every group ends this way, the job is `failed`, not retryable |
| **Empty `content`**, with text only in `reasoning_content` | Its own reason ("empty answer ... reasoning_content, which is never used as an answer"), then the next group. Thinking is never read as an answer |
| **Chatter before the first file** ("Understood, here is the file:") | Ignored when the file blocks are complete and valid |
| **Text between or after the files** | Rejected: it can be the rest of a file that a line `<<<END>>>` closed early. The model is told to send only file blocks and one SUMMARY line |
| **HTTP 408**: the server is too slow | Tries the next group. `failed` and retryable when none is left |
| **HTTP 401 or 403** | Stops the job |
| **Mixed failures**: one group busy, another out of room, another with an error | One reason that names every group and what happened to it |
| **Damage outside the change** | Put back, see [Only the Change Is Kept](how-it-works.md#only-the-change-is-kept) |

Only a 429, a 503 or a lost connection starts a cooldown.

`length` is checked before points 2 and 3 of the [check after the reply](#after-the-reply-was-it-cut), so an intact prompt
isn't reported as a cut one. Point 1 still applies, so a prompt that really was cut is caught, also when the reply ends
with `length`.

## Limiting Thinking and Output

**There is no default `max_tokens`, and that's on purpose.** A limit such as 4096 would break larger files, and the right value depends on the
files and the model. If a model thinks too long, set one for its group:

```yaml
groups:
  small:
    extra_body: {max_tokens: 8192}
```

Thinking counts towards `max_tokens`, so leave room for the thinking plus the whole file. A run that reaches the limit ends
with `finish_reason: "length"` and is handled as above.

**Some servers can switch thinking off** with a request field. Look it up for your server and model. For Ollama models,
`extra_body: {think: false}` for a group worked through LiteLLM's `ollama_chat/`: `reasoning_content` stayed empty, and drafts
came 2 to 5 times faster with the thinking model that was tested. They were no worse in a small sample of 9 jobs, which is
not a proof.

> [!CAUTION]
> **A quiet critic is no evidence.** With thinking off, the critic found nothing, also on a documentation edit that had lost
> a sentence. With thinking on, it flagged that edit. So read the whole diff of edits to running text.

A critic group with thinking on, as a second group name for the same server, is an option that wasn't tested. With thinking
on, plan for a few hundred tokens of thinking even for a tiny edit or an empty review, and keep
`router.context_reserve_tokens` at 1500 or more.
