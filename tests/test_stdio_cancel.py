"""The real server over real stdio, with the real mcp package: a cancelled request and a client that
goes away both give the lease back and leave a usage record."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_pipeline import repo  # noqa: F401

pytest.importorskip("mcp")
ROOT = Path(__file__).resolve().parent.parent


class Services:
    """A gateway that never answers and a lease service with one slot, on one local port."""

    def __init__(self):
        self.leases, self.released, self.asked = set(), [], threading.Event()
        self.stop = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path == "/offload/leases":
                    if outer.leases:
                        return self.reply(429, {"status": "busy", "reason": "pool is full"})
                    outer.leases.add("l1")
                    return self.reply(201, {"lease_id": "l1", "ttl_s": 600})
                outer.asked.set()
                outer.stop.wait(30)
                self.reply(503)

            def do_DELETE(self):
                time.sleep(0.05)
                outer.leases.discard(self.path.rsplit("/", 1)[1])
                outer.released.append(self.path)
                self.reply(204)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.stop.set()
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def services():
    s = Services()
    yield s
    s.close()


def until(check, seconds=10):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    return check()


@pytest.mark.parametrize("how", ["cancel", "client exits"])
def test_lease_and_record_after_the_caller_is_gone(repo, tmp_path, services, how):  # noqa: F811
    cfg = tmp_path / "offload.yaml"
    cfg.write_text(json.dumps({"gateway": {"url": services.url}, "lease": {"url": services.url},
                               "telemetry": {"sinks": [{"type": "jsonl", "path": "tel.jsonl"}]}}))
    p = subprocess.Popen([sys.executable, "-m", "offload_mcp.server", "--config", str(cfg)], cwd=ROOT, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env={**os.environ, "LITELLM_API_KEY": "sk-test", "NO_PROXY": "*", "PYTHONDONTWRITEBYTECODE": "1"})
    lines: queue.Queue = queue.Queue()
    err: list[str] = []
    threading.Thread(target=lambda: [lines.put(json.loads(x)) for x in p.stdout], daemon=True).start()
    threading.Thread(target=lambda: err.extend(p.stderr), daemon=True).start()

    def send(**msg):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        p.stdin.flush()

    def call(rid, **args):
        send(id=rid, method="tools/call", params={"name": "offload_edit", "arguments": {
            "task": "docs", "brief": "b", "paths": ["docs/a.md"], "repo": str(repo), "fallback_model": "haiku", **args}})

    tel = tmp_path / "tel.jsonl"
    try:
        send(id=1, method="initialize", params={"protocolVersion": "2025-06-18", "capabilities": {},
                                                "clientInfo": {"name": "t", "version": "0"}})
        assert lines.get(timeout=30)["id"] == 1
        send(method="notifications/initialized")
        call(2, job_id="gone")
        assert services.asked.wait(20) and services.leases == {"l1"}, "".join(err)
        if how == "cancel":
            send(method="notifications/cancelled", params={"requestId": 2, "reason": "Esc"})
        else:
            p.stdin.close()
        assert until(lambda: not services.leases), "the lease is still held: " + "".join(err)
        assert until(lambda: tel.exists() and tel.read_text().endswith("\n")), "".join(err)
        rec = json.loads(tel.read_text().splitlines()[0])
        assert rec["job_id"] == "gone" and rec["route"] == "cancelled"
        if how == "cancel":                                # and the server goes on: the slot is free for the next job
            services.asked.clear()
            call(3)
            assert services.asked.wait(20) and services.leases == {"l1"}
        else:
            assert p.wait(timeout=20) == 0, "".join(err)
    finally:
        p.kill()
        p.wait()
