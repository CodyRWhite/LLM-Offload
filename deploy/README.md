# Gateway setup

A checklist for the gateway: LiteLLM with its keys, Open WebUI, and the firewall. LiteLLM runs on a host that is not one of the
model servers, and serves both people (through Open WebUI) and agents (through offload-mcp).

Do everything on the gateway host unless a step says otherwise. Replace `litellm:4000` with the address of your gateway. The
model servers themselves are covered in [Model servers](../docs/model-servers.md).

| File | What it is |
|---|---|
| [`litellm.config.yaml`](litellm.config.yaml) | Example settings of LiteLLM, with three model groups |
| [`open-webui.env`](open-webui.env) | Environment of Open WebUI |
| [`ollama.env`](ollama.env) | Environment of one model server |
| [`ollama-override.conf`](ollama-override.conf) | A systemd drop-in that loads `ollama.env` |

## 1. Postgres for LiteLLM

It holds spend logs, virtual keys and the rows per user. Create a database and a role, and export the connection string as
`DATABASE_URL` for the LiteLLM service: `postgresql://user:pass@host:5432/litellm`.

## 2. Master key

Use a key that starts with `sk-`. This asks for it without showing it, and writes a private file:

```bash
read -rs LITELLM_MASTER_KEY && echo
umask 077 && printf 'LITELLM_MASTER_KEY=%s\nDATABASE_URL=%s\n' "$LITELLM_MASTER_KEY" "$DATABASE_URL" > /etc/litellm.env
chmod 600 /etc/litellm.env
```

Start LiteLLM with that environment file and `--config deploy/litellm.config.yaml`.

## 3. Virtual keys

Make one for Open WebUI and one per offload-mcp host. Never hand out the master key.

```bash
curl -s http://litellm:4000/key/generate \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
  -d '{"key_alias": "open-webui"}'
curl -s http://litellm:4000/key/generate \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
  -d '{"key_alias": "offload-<hostname>"}'
```

- Put the Open WebUI key in `OPENAI_API_KEY` in `deploy/open-webui.env`, on that host only.
- Export the offload key as `LITELLM_API_KEY` on each offload-mcp host. It is read from the environment, never from
  `offload.yaml`.

## 4. Open WebUI

Load `deploy/open-webui.env`, restart Open WebUI, and have a user send one chat message.

## 5. Check the tracking per user

Open the Logs page of LiteLLM. The row of that chat should show the user's email as the end user, not just the key alias.
Check this before you rely on it: a LiteLLM issue reported that the forwarded user was missing from the spend logs.

## 6. Check the way of the agents

This checks the `usage` block and the header that names the server. Run it with `LITELLM_API_KEY` set:

```bash
curl -si http://litellm:4000/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_API_KEY" -H 'Content-Type: application/json' \
  -H 'x-litellm-end-user-id: offload@check' -H 'x-litellm-tags: offload,check' \
  -d '{"model": "small", "messages": [{"role": "user", "content": "say ok"}], "stream": false}' \
  | grep -iE '^(x-litellm-model-api-base|x-litellm-call-id|x-litellm-model-id|x-litellm-response-duration-ms):|"usage"'
```

Expect the `x-litellm-model-api-base` header with the server that answered, and a `"usage"` object with `prompt_tokens` and
`completion_tokens`. Without `usage`, offload-mcp records null tokens.

## 7. Firewall

- The Ollama ports: reachable from the gateway host only.
- The gateway: reachable from Open WebUI and the orchestrator machines.
- Neither of them: reachable from the internet.

## 8. Optional: a key-checking proxy

On top of the firewall, you can put a small reverse proxy that requires a key in front of each Ollama port. Give LiteLLM the
key of each server with `api_key: os.environ/<VAR>` in that deployment's `litellm_params`; `api_base` then names the proxy.

This is a deliberate choice of the owner, not a requirement. With `ollama_chat/` the key went out as
`Authorization: Bearer <key>`, as seen on a live gateway. Check it on your version.

## 9. Stable server addresses

Give each model server a fixed address (a DHCP reservation or a static address) and use that in `api_base`. If an address
changes, the server looks offline to the gateway: calls fail with a connection error or a 5xx until `api_base` is corrected.

## Next

[Install offload-mcp](../docs/install.md) on the machine where you run Claude Code.
