# Model Servers

Your GPUs don't have to match. This page shows how to set up a pool of model servers, describe it to LLM-Offload and share
it with people. The gateway in front of them has [its own checklist](../deploy/README.md).

## Servers of Different Sizes

The reference setup is two or three Ollama servers of **different sizes**: for example a small older GPU, a mid-size one
and a large one.

1. **Give each size its own LiteLLM model group:** `small`, `medium` and `large` in the examples.
2. **Describe each one** under [`groups:`](configuration.md#groups): the context window that the server really runs with,
   the largest file it should get, how many calls it takes at once, and optionally a first guess of its speed.

LLM-Offload then sends a job only to groups that it fits, tries them in your order (or the smallest first), and never
gives a group more calls at once than its `concurrency`.

> [!IMPORTANT]
> Don't mix servers of different sizes in one least-busy group. Servers of equal size with the same model do go in **one**
> LiteLLM group, with `routing_strategy: least-busy`.

With only two servers of nearly the same size, or no large one, leave `opus` empty in
[`router.effort`](configuration.md#effort-routing), so that such jobs stay in the cloud.

## Set Up Ollama

Put [`deploy/ollama.env`](../deploy/ollama.env), or the systemd override
[`deploy/ollama-override.conf`](../deploy/ollama-override.conf), on each server and tune it for that server:

| Variable | Example | Why |
|---|---|---|
| `OLLAMA_HOST` | `0.0.0.0:11434` | Reachable on the network. Let the firewall admit only the gateway |
| `OLLAMA_MAX_LOADED_MODELS` | `3` (small GPU: `1`) | How many models stay in memory |
| `OLLAMA_KEEP_ALIVE` | `-1` | Never unload |
| `OLLAMA_NUM_PARALLEL` | `2` (small GPU: `1`) | Keep equal to the group's `concurrency` |
| `OLLAMA_MAX_QUEUE` | `4` | Fail fast with 503 instead of a long queue |
| `OLLAMA_CONTEXT_LENGTH` | `16384` | Keep equal to the group's `context_tokens` |

Models return whole files, so the prompt plus a full copy of the file must fit in the context. Ollama does **not** reject
a prompt that is too long, it [cuts it silently](troubleshooting.md#prompts-that-are-too-long).

Which model a group serves is set in the gateway, not in code.

## Free Memory: One PC Per Group

This one is for desktop PCs that also play games or encode video. With `memory` set, the PC of a group is asked for its free memory
right before each call, and only a PC with room gets it:

```yaml
groups:
  medium:
    context_tokens: 16384
    concurrency: 1
    memory:
      url: "http://192.0.2.10:8765/"     # a small server on that PC, not the model server
      min_available_mb: 16500            # to load the model
      min_available_loaded_mb: 3500      # while it is loaded already
      min_swap_free_mb: 0
      required: true                     # no answer: do not use this group
```

You run that small server yourself. LLM-Offload does **not** ship one. It answers a `GET` with:

```json
{"mem_available_mb": 20480, "swap_free_mb": 4096, "swap_total_mb": 8192, "model_loaded": 1}
```

`model_loaded` is `1` or `0`, and may be left out if the PC doesn't know it.

- **Order.** The groups keep the order of `models.*` or `router.effort`, and the first one with room gets the job. A 429
  or 5xx from the gateway means that its PC isn't free, and the next one is tried.
- **Later rounds and the review** stay with the PC that has the model loaded.
- **A PC that is off** costs 2 seconds, once per job.
- **If none is free**, the job is `busy` with "no model PC is free" and what each one said.
- **From outside:** `OFFLOAD_GROUP_MEMORY` sets the same as JSON, for whoever starts the process:
  `{"medium": {"url": ..., "min_available_mb": ...}}`. It wins over the file.

Loading a model can need much more memory than running it. Without `memory`, keep other heavy work off a server while a
model loads, or load models ahead of time.

## One Limit for All Sessions

`max_agent_slots` counts per process, and every Claude session starts its own process. Want one total across all sessions?
Run a service that follows the [Lease Service Contract](LEASE-API.md) and set `lease.url`. A job then asks for a lease before its
first model call and gives it back afterwards.

| What happens | Result |
|---|---|
| The service has no capacity | `busy` |
| It cannot be reached | The job runs under a local limit of one slot per process and is marked `unbudgeted`. With `lease.required` it is `busy` |
| It rejects the token (401, 403) | The job fails. So revoking a token stops that machine |
| It names a group | The job uses only that one |

The lease is renewed while the job runs, and given back when it ends or is cancelled. Critic calls aren't covered by it.

A limit in the gateway works without any of this: LiteLLM can limit parallel requests per virtual key and per deployment.

## Share the Gateway with People

Run LiteLLM and Open WebUI on a machine that isn't one of the model servers.

- [`deploy/litellm.config.yaml`](../deploy/litellm.config.yaml) lists one model group per class of server, keeps spend
  logs and keys in Postgres (`DATABASE_URL`), and maps the `X-OpenWebUI-User-Email` header to a LiteLLM customer.
- [`deploy/open-webui.env`](../deploy/open-webui.env) turns on `ENABLE_FORWARD_USER_INFO_HEADERS`, so that each person's
  chats get their own row on the Logs page of LiteLLM.
- **Keys:** create one virtual key for Open WebUI and one per LLM-Offload host. **Never** hand out the master key.

The steps, with a `curl` to check them, are in the [gateway checklist](../deploy/README.md).

### Telling Agents and People Apart

Each call of LLM-Offload sends these headers, so its traffic can be separated in the spend logs:

| Header | Value |
|---|---|
| `x-litellm-end-user-id` | `offload@<hostname>` by default |
| `x-litellm-spend-logs-metadata` | `job_id`, `task`, `stage`, `round`, `fallback_model`, and `effort` for draft calls if a label matched |
| `x-litellm-tags` | `offload,<task>,<stage>` |

LLM-Offload can't see how busy people keep the servers. It infers that from the speed it observes, and limits itself to
`max_agent_slots` per process. If the gateway is down, jobs are `busy` and the orchestrator uses the cloud.
