"""MCP server: offload_status, offload_edit, offload_report.

stdout is the stdio transport. All logging goes to stderr.
"""
import argparse
import logging
import sys
from typing import Any, Literal, Optional

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # older mcp releases
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from .backend import GatewayBackend
from .config import Config, load_config
from .pipeline import Pipeline
from .router import Router
from .telemetry import Telemetry

log = logging.getLogger("offload")

INSTRUCTIONS = (
    "Offload bounded docs/simple-code edits to local models behind a LiteLLM gateway. Check offload_status (cheap), then call "
    "offload_edit with paths, never file contents. On status busy or failed, fall back to a cloud "
    "subagent with the same brief."
)


class App:
    """Lazily builds config, router and pipeline on first use (so importing the module is free)."""

    def __init__(self, config: Optional[Config] = None, config_path: Optional[str] = None,
                 transport: Any = None) -> None:
        self._config, self._config_path, self._transport = config, config_path, transport
        self._built: Optional[tuple[Config, GatewayBackend, Router, Telemetry, Pipeline]] = None

    def get(self) -> tuple[Config, GatewayBackend, Router, Telemetry, Pipeline]:
        if self._built is None:
            cfg = self._config or load_config(self._config_path)
            backend = GatewayBackend(cfg.gateway, self._transport)
            router = Router(cfg, backend)
            telemetry = Telemetry(cfg)
            self._built = (cfg, backend, router, telemetry, Pipeline(cfg, backend, router, telemetry))
        return self._built


def create_server(config: Optional[Config] = None, config_path: Optional[str] = None,
                  transport: Any = None) -> Any:
    app = App(config, config_path, transport)
    server = MCPServer("offload", instructions=INSTRUCTIONS)
    server._offload_app = app   # type: ignore[attr-defined]

    @server.tool()
    async def offload_status() -> dict:
        """Cheap capacity check of the local model gateway. Returns local_available (bool),
        gateway_reachable, inflight and slots, cooldown_s, and per model group tps and est_wait_s.
        Call before offload_edit when unsure; if local_available is false, skip offloading and use a
        cloud subagent."""
        return await app.get()[2].status()

    @server.tool()
    async def offload_edit(task: Literal["docs", "code"], brief: str, paths: list[str], repo: str,
                           fallback_model: str, context_paths: Optional[list[str]] = None,
                           mode: Literal["write", "patch"] = "write",
                           job_id: Optional[str] = None, max_wait_s: Optional[float] = None) -> dict:
        """Have a local model edit files; you review only the flagged hunks.

        Pass paths, never contents. brief: self-contained instructions. paths: repo-relative files the
        model may change (nonexistent ones may be created; nothing else can be touched). context_paths:
        read-only source-of-truth files. repo: absolute repo path; it must be on a branch that is not
        protected (main/integration by default) with no uncommitted changes in `paths`. Secrets (.env,
        keys, secrets folders and the like) and git-ignored files are refused in both lists, and links
        in `paths`: do not pass them. Write paths plainly, with '/', no surrounding spaces.
        fallback_model: the cloud model you would run this job on yourself (and will, if this returns
        busy or failed). Cost baseline; with effort routing it also picks the local tier, so choose it
        by the effort the job needs (haiku: mechanical, sonnet: needs judgement, opus: hard).
        mode=write (default) writes the edits to the working tree, uncommitted. mode=patch writes
        .offload/patches/<job_id>.patch (relative to repo) and leaves the tree untouched. Nothing is
        ever committed or pushed.

        Returns {status, job_id, route, fallback_model, node, model, summary, diffstat, flagged:[{file,hunk,reason}],
        patch_path, rounds, critic}. If critic_skipped is true the local critic did not run: read the FULL diff, not only the
        flagged hunks. Review each flagged hunk (hunk is the '@@ -a,b +c,d @@' header; use
        `git diff -U3 -- <file>`), then commit if satisfied. Flagged always includes code blocks, shell
        commands, config and hardware-sensitive content.
        status=busy means local capacity is unavailable (reason, best_est_wait_s): do not wait or retry;
        spawn a cloud subagent with the same brief. status=failed: see reason; if retryable is true the
        same brief may be tried again, otherwise use a cloud subagent. max_wait_s overrides the default
        wait limit."""
        return await app.get()[4].run(task=task, brief=brief, paths=paths, repo=repo,
                                      fallback_model=fallback_model, context_paths=context_paths,
                                      mode=mode, job_id=job_id, max_wait_s=max_wait_s)

    @server.tool()
    async def offload_report(job_id: str) -> dict:
        """Debug only: the full telemetry record (tokens, savings estimate, route) for a job_id.
        Do not call during normal work; it is not needed to review an offloaded edit."""
        rec = app.get()[3].find(job_id)
        return rec if rec is not None else {"status": "not_found", "job_id": job_id}

    return server


# Module-level instance with lazy config (import has no side effects).
mcp = create_server()


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(prog="offload-mcp", description="Offload MCP server")
    ap.add_argument("--config", help="path to offload.yaml (default: $OFFLOAD_CONFIG or config/offload.yaml)")
    ap.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=args.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(args.config)
    except Exception as e:
        print(f"offload-mcp: cannot load config: {e}", file=sys.stderr)
        raise SystemExit(2)
    server = create_server(config=cfg)
    log.info("offload-mcp starting (%s), gateway %s", args.transport, cfg.gateway.url)
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
