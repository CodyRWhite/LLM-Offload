"""Optional shared capacity limit: a lease from a service that every session talks to.

Without it, `router.max_agent_slots` only limits one process, so many sessions can exceed what the
servers can take. With `lease.url` set, a job asks the service for a lease before its first model
call, renews it while the job runs and releases it afterwards, also when the request is cancelled.
The HTTP contract is in docs/LEASE-API.md.

If the service cannot be reached the job still runs, on a local fallback of `fallback_slots`
(default 1) slot per process, and is marked `unbudgeted`; with `lease.required` it returns busy
instead. A token that the service rejects (401, 403) stops the job.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable

import anyio

try:
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

from . import __version__
from .config import LeaseCfg

log = logging.getLogger("offload.lease")

LEASED, UNBUDGETED, OFF = "leased", "unbudgeted", "off"


class LeaseBusy(Exception):
    """The service has no capacity for this job (or the local fallback slot is taken)."""

    def __init__(self, reason: str, retry_after_s: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after_s = retry_after_s


class LeaseRejected(Exception):
    """The service does not accept this client's token. The owner may have revoked it, so the job must not run."""

    def __init__(self, status: int, token_env: str | None) -> None:
        self.reason = (f"the lease service rejected the token (HTTP {status}); check "
                       + (f"the token in {token_env}" if token_env else "lease.token_env, which is not set"))
        super().__init__(self.reason)


@dataclass
class LeaseHandle:
    mode: str                      # "leased" | "unbudgeted" | "off"
    lease_id: str | None = None
    group: str | None = None       # model group the service pinned this job to, if any
    ttl_s: float = 0.0
    lost: bool = False             # the lease ended while the job ran: its slot may belong to another job
    rejected: LeaseRejected | None = None    # the token was rejected while the job ran


def _positive(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


class LeaseClient:
    min_renew_s = 1.0              # never renew more often than this, whatever lifetime the service names

    def __init__(self, cfg: LeaseCfg, transport: Any = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.cfg, self._transport, self._clock = cfg, transport, clock
        self._fallback_inflight = 0
        self._down_until = 0.0     # while in the future, skip the service and use the local fallback

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.url)

    def _headers(self) -> dict[str, str]:
        h = {"User-Agent": f"offload-mcp/{__version__}"}
        token = os.environ.get(self.cfg.token_env, "").strip() if self.cfg.token_env else ""
        if self.cfg.token_env and not token:
            log.warning("lease token env var %s is not set; asking the lease service without credentials",
                        self.cfg.token_env)
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _client(self) -> Any:
        return httpx.AsyncClient(transport=self._transport, timeout=httpx.Timeout(self.cfg.timeout_s),
                                 base_url=self.cfg.url.rstrip("/"))   # type: ignore[union-attr]

    async def _request_lease(self, body: dict[str, Any]) -> LeaseHandle | None:
        """A granted lease, None if the service is unusable, LeaseBusy if it says no capacity,
        LeaseRejected if it does not accept the token."""
        try:
            async with self._client() as c:
                r = await c.post("/offload/leases", json=body, headers=self._headers())
        except httpx.HTTPError as e:
            log.warning("lease service unreachable: %s", type(e).__name__)
            return None
        if r.status_code in (429, 409):
            retry, reason = None, "no shared capacity"
            try:
                data = r.json()
                reason = str(data.get("reason") or reason)[:200]
                ra = data.get("retry_after_s")
                retry = float(ra) if isinstance(ra, (int, float)) and not isinstance(ra, bool) else None
            except (ValueError, AttributeError):
                pass
            raise LeaseBusy(f"lease service: {reason}", retry)
        if r.status_code in (401, 403):
            raise LeaseRejected(r.status_code, self.cfg.token_env)
        if r.status_code not in (200, 201):
            log.warning("lease service answered HTTP %s; treating it as unavailable", r.status_code)
            return None
        try:
            data = r.json()
            lease_id = data["lease_id"]
            if not isinstance(lease_id, str) or not lease_id:
                raise TypeError("lease_id")
            group = data.get("group")
            handle = LeaseHandle(LEASED, lease_id, group if isinstance(group, str) else None,
                                 _positive(data.get("ttl_s")) or self.cfg.ttl_s)
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("lease service sent an unusable grant; treating it as unavailable")
            return None
        if handle.group is not None and handle.group not in body["groups"]:
            log.warning("lease service granted a slot on a group that was not asked for; treating it as unavailable")
            await self._release(lease_id)
            return None
        return handle

    async def _renew(self, handle: LeaseHandle) -> None:
        """Renew every third of the lifetime until cancelled. Marks the handle when the lease is gone."""
        renewed = self._clock()
        while True:
            await asyncio.sleep(max(handle.ttl_s / 3, self.min_renew_s))
            why = ""
            try:
                asked = self._clock()
                async with self._client() as c:
                    r = await c.post(f"/offload/leases/{handle.lease_id}:renew", json={"ttl_s": self.cfg.ttl_s},
                                     headers=self._headers())
                if r.status_code == 200:
                    renewed = asked
                    try:
                        handle.ttl_s = _positive(r.json().get("ttl_s")) or handle.ttl_s
                    except (ValueError, AttributeError):
                        pass
                    continue
                if r.status_code in (401, 403):
                    handle.lost, handle.rejected = True, LeaseRejected(r.status_code, self.cfg.token_env)
                    log.warning("lease %s: %s", handle.lease_id, handle.rejected.reason)
                    return
                why = f"HTTP {r.status_code}"
                gone = r.status_code == 404
            except httpx.HTTPError as e:
                why, gone = type(e).__name__, False
            if gone or self._clock() - renewed >= handle.ttl_s:
                handle.lost = True
                log.warning("lease %s was lost while the job runs (%s); its slot may be given to another job",
                            handle.lease_id, why)
                return
            log.warning("lease renewal failed (%s), trying again", why)

    async def _end(self, handle: LeaseHandle, renewer: asyncio.Task[None]) -> None:
        """Stop renewing and give the lease back. Shielded: a cancelled request cancels every further
        await, and the slot would stay taken until its lifetime runs out."""
        renewer.cancel()
        with anyio.move_on_after(self.cfg.timeout_s + 1, shield=True) as scope:
            await asyncio.gather(renewer, return_exceptions=True)
            await self._release(handle.lease_id or "")
        if scope.cancelled_caught:
            log.warning("lease release timed out (the TTL will free it)")

    async def _release(self, lease_id: str) -> None:
        try:
            async with self._client() as c:
                r = await c.delete(f"/offload/leases/{lease_id}", headers=self._headers())
            if r.status_code >= 400 and r.status_code != 404:   # 404: it already expired
                log.warning("lease release answered HTTP %s", r.status_code)
        except Exception as e:   # the TTL frees it anyway
            log.warning("lease release failed (the TTL will free it): %s", type(e).__name__)

    @asynccontextmanager
    async def hold(self, *, job_id: str, task: str, groups: list[str], est_tokens: int,
                   project: str | None = None, session: str | None = None) -> AsyncIterator[LeaseHandle]:
        """Hold a lease for the whole job. Raises LeaseBusy if there is no capacity and LeaseRejected
        if the service does not accept the token."""
        if not self.enabled:
            yield LeaseHandle(OFF)
            return
        handle: LeaseHandle | None = None
        if self._clock() >= self._down_until:
            # Shielded: a grant whose answer is thrown away could not be given back.
            with anyio.move_on_after(2 * self.cfg.timeout_s, shield=True):
                handle = await self._request_lease({
                    "job_id": job_id, "task": task, "groups": groups, "est_tokens": est_tokens,
                    "ttl_s": self.cfg.ttl_s, "project": project, "session": session,
                    "client": f"offload-mcp/{__version__}"})
            if handle is None:
                self._down_until = self._clock() + self.cfg.unreachable_backoff_s
        if handle is not None:
            renewer = asyncio.create_task(self._renew(handle))
            try:
                yield handle
            finally:
                await self._end(handle, renewer)
            return
        if self.cfg.required:
            raise LeaseBusy("the lease service cannot be used and lease.required is set")
        # Service unusable: a small local limit instead, and say so.
        if self._fallback_inflight >= self.cfg.fallback_slots:
            raise LeaseBusy("lease service unreachable and the local fallback slot is in use")
        self._fallback_inflight += 1
        try:
            yield LeaseHandle(UNBUDGETED)
        finally:
            self._fallback_inflight -= 1
