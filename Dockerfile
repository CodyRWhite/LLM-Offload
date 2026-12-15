# offload-mcp container, for Docker MCP Gateway / ToolHive.
# Mount repos at the SAME absolute path as on the host, so the `repo` paths the
# orchestrator passes resolve inside the container:
#   docker run -i --rm -v /home/cody/src:/home/cody/src \
#     -v $PWD/config:/config:ro -v offload-telemetry:/data \
#     offload-mcp --config /config/offload.yaml
FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 # repos are mounted from the host and owned by a different uid
 && git config --system --add safe.directory '*'

WORKDIR /app
COPY pyproject.toml README.md ./
COPY offload_mcp ./offload_mcp
RUN pip install --no-cache-dir .

# Point the jsonl sink at /data in offload.yaml to keep telemetry across runs.
VOLUME ["/data"]
ENV OFFLOAD_CONFIG=/config/offload.yaml

# stdio by default (what gateways expect); pass --transport streamable-http to serve HTTP.
ENTRYPOINT ["offload-mcp"]
