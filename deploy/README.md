# Gateway deploy checklist

LiteLLM runs on a host that is not one of the model servers and serves both Open WebUI (humans) and offload-mcp (agents).
Everything below happens on the gateway VM unless noted. Replace `litellm:4000` with your gateway URL.

1. **Postgres for LiteLLM.** Create a database and role, then export the connection string as
   `DATABASE_URL` for the LiteLLM service (`postgresql://user:pass@host:5432/litellm`). It holds spend logs,
   virtual keys and per-user rows.
2. **Master key, without echoing it.** Prompt for it and write a private env file:
   ```bash
   read -rs LITELLM_MASTER_KEY && echo
   umask 077 && printf 'LITELLM_MASTER_KEY=%s\nDATABASE_URL=%s\n' "$LITELLM_MASTER_KEY" "$DATABASE_URL" > /etc/litellm.env
   chmod 600 /etc/litellm.env
   ```
   Use a key starting with `sk-`. Start LiteLLM with that env file and `--config deploy/litellm.config.yaml`.
3. **Virtual keys.** One for Open WebUI and one per offload-mcp host. Never hand out the master key.
   ```bash
   curl -s http://litellm:4000/key/generate \
     -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
     -d '{"key_alias": "open-webui"}'
   curl -s http://litellm:4000/key/generate \
     -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
     -d '{"key_alias": "offload-<hostname>"}'
   ```
   Put the Open WebUI key in `OPENAI_API_KEY` in `deploy/open-webui.env` (on that host only). Export the
   offload key as `LITELLM_API_KEY` for each offload-mcp host; it is read from the environment, never from
   `offload.yaml`.
4. **Open WebUI.** Load `deploy/open-webui.env`, restart it, and have a user send one chat message.
5. **Verify per-user tracking.** Open the LiteLLM UI, Logs page: the row for that chat should show the user's
   email as the end user, not just the key alias.
6. **Verify the agent path** (the `usage` block and the node header). Run with `LITELLM_API_KEY` set:
   ```bash
   curl -si http://litellm:4000/v1/chat/completions \
     -H "Authorization: Bearer $LITELLM_API_KEY" -H 'Content-Type: application/json' \
     -H 'x-litellm-end-user-id: offload@check' -H 'x-litellm-tags: offload,check' \
     -d '{"model": "small", "messages": [{"role": "user", "content": "say ok"}], "stream": false}' \
     | grep -iE '^(x-litellm-model-api-base|x-litellm-call-id|x-litellm-model-id|x-litellm-response-duration-ms):|"usage"'
   ```
   Expect the `x-litellm-model-api-base` header naming the server that answered and a `"usage"` object with
   `prompt_tokens` and `completion_tokens`. If `usage` is absent, offload-mcp records null tokens.
7. **Firewall.** Ollama ports reachable from the gateway VM only; the gateway reachable from Open WebUI and
   the orchestrator machines.
8. **Optional: a key-checking proxy in front of every model server.** On top of the firewall, put a small
   reverse proxy that requires a key in front of each Ollama port, and give LiteLLM the key per server
   (`api_key: os.environ/<VAR>` in that deployment's `litellm_params`; `api_base` then names the proxy). This
   is a deliberate choice of the owner, not a requirement. With `ollama_chat/` the key went out as
   `Authorization: Bearer <key>` (seen on a live gateway; check on your version).
9. **Stable server addresses.** Give each model server a fixed address (a DHCP reservation or a static address)
   and use that in `api_base`. If an address changes, the server looks offline to the gateway: calls fail with
   a connection error or a 5xx until `api_base` is corrected.
