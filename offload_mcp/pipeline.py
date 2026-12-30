"""draft -> validate -> critic -> retry -> flag -> apply (PLAN section 5)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio

from . import gitops
from .backend import (BackendError, BusyError, CallMeta, ChatResult, ContextTooLargeError, GatewayBackend,
                      GatewayDownError, JobFailedError)
from .config import Config
from .flags import compute_flags, file_patch
from .keep import Unsure, has_frame_lines, keep_only_the_change, strip_frame
from .lease import LeaseBusy, LeaseClient, LeaseHandle, LeaseRejected
from .memory import no_room
from .parse import has_markers, parse_draft, parse_issues
from .paths import PathError, canonical_path
from .prompts import build_critic_messages, build_draft_messages, issues_to_errors
from .router import NoCapacityError, Router
from .telemetry import CallStat, Telemetry, build_record
from .tokens import cut_reason, estimate_messages, estimate_tokens, min_prompt_tokens
from .validate import validate

log = logging.getLogger("offload.pipeline")


class _Stop(Exception):
    def __init__(self, status: str, reason: str, retryable: bool | None = None,
                 best_est_wait_s: float | None = None) -> None:
        super().__init__(reason)
        self.status, self.reason, self.retryable, self.best_est_wait_s = status, reason, retryable, best_est_wait_s


@dataclass
class _Job:
    job_id: str
    task: str
    fallback_model: str | None
    effort: str | None = None     # router.effort label that picked the draft groups; None: normal list
    calls: list[CallStat] = field(default_factory=list)
    rounds: int = 0
    model: str | None = None
    successful_draft: CallStat | None = None
    flags: int = 0
    files: int = 0
    critic: str = "none"          # ran | skipped | off | none (no changes to review)
    critic_note: str = ""
    budget: str | None = None     # leased | lost | unbudgeted | None (no lease service configured)
    lease: LeaseHandle | None = None
    # Only with memory checks: groups that turned out not to be free during this job, and why. They are not
    # tried again, so a PC that is off or busy costs its delay once; and `last`, whose model is loaded now.
    out: dict[str, str] = field(default_factory=dict)
    last: str | None = None

    @property
    def node(self) -> str | None:
        """Node that served the first draft call (from the gateway's response header)."""
        return next((c.node for c in self.calls if c.stage == "draft"), None)


_FALLBACK_RE = re.compile(r"[A-Za-z0-9._:-]+")


def validate_fallback_model(value: object) -> str | None:
    """None if valid, else the reason."""
    if not isinstance(value, str) or not value:
        return "fallback_model is required (the cloud model you would otherwise use, e.g. 'sonnet')"
    if len(value) > 64:
        return "fallback_model is longer than 64 characters"
    if not _FALLBACK_RE.fullmatch(value):
        return "fallback_model may only contain letters, digits and . _ : -"
    return None


def default_job_id(task: str) -> str:
    return f"{task}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{secrets.token_hex(2)}"


class Pipeline:
    def __init__(self, cfg: Config, backend: GatewayBackend, router: Router, telemetry: Telemetry,
                 leases: LeaseClient | None = None, memory_transport: Any = None) -> None:
        self.cfg, self.backend, self.router, self.telemetry = cfg, backend, router, telemetry
        self.leases = leases or LeaseClient(cfg.lease)
        self.memory = {name: g.memory for name, g in cfg.groups.items() if g.memory}
        self._memory_transport = memory_transport
        self._targets: set[str] = set()    # files that a running job of this process may write
        no_ctx = cfg.groups_without_context()
        if no_ctx:    # once per process, at start
            log.warning("model group(s) without context_tokens: %s. A prompt too long for them cannot be checked "
                        "before the call, and Ollama cuts such a prompt without an error. Set groups.<name>."
                        "context_tokens to the context the server really runs with.", ", ".join(no_ctx))

    # ------------------------------------------------------------------ public
    async def run(self, *, task: str, brief: str, paths: list[str], repo: str,
                  context_paths: list[str] | None = None, mode: str = "write",
                  fallback_model: str, job_id: str | None = None,
                  max_wait_s: float | None = None) -> dict[str, Any]:
        job_id = job_id or default_job_id(task if task in ("docs", "code") else "job")
        args_chars = len(json.dumps({"task": task, "brief": brief, "paths": paths, "repo": repo,
                                     "context_paths": context_paths, "mode": mode, "job_id": job_id,
                                     "fallback_model": fallback_model, "max_wait_s": max_wait_s}))
        fb_ok = validate_fallback_model(fallback_model) is None
        job = _Job(job_id, task, fallback_model if fb_ok else None)
        try:
            why = validate_fallback_model(fallback_model)
            if why:
                raise _Stop("failed", why, False)
            result = await self._execute(job, job_id, task, brief, paths, repo, context_paths or [],
                                         mode, max_wait_s)
        except _Stop as s:
            result = self._stopped(job, job_id, s)
        except gitops.ChangedError as e:
            result = self._stopped(job, job_id, _Stop("failed", e.reason, True))
        except (gitops.GitOpsError, PathError) as e:
            result = self._stopped(job, job_id, _Stop("failed", e.reason, False))
        except asyncio.CancelledError:
            # The caller gave up, but what the job spent still counts.
            await self._record(job, task, self._stopped(job, job_id, _Stop("cancelled", "the request was cancelled")),
                               args_chars)
            raise
        except Exception as e:   # never let one job take the server down
            log.exception("job %s crashed", job_id)
            result = self._stopped(job, job_id, _Stop("failed", f"internal error: {type(e).__name__}: {e}", False))
        await self._record(job, task, result, args_chars)
        return result

    async def _record(self, job: _Job, task: str, result: dict[str, Any], args_chars: int) -> None:
        """Say in the result how the shared limit was kept, then write the usage record."""
        if job.lease and job.lease.lost:
            job.budget = "lost"
            result["lease_lost"] = True    # the slot may have gone to another job before this one ended
        if job.budget in ("unbudgeted", "lost"):
            result["unbudgeted"] = True    # not (or not all the time) under the shared limit
        record = build_record(
            job_id=job.job_id, task=task, route=result["route"], fallback_model=job.fallback_model, model=result.get("model"),
            calls=job.calls, rounds=job.rounds, successful_draft=job.successful_draft,
            cf=self.cfg.telemetry.counterfactual, prices=self.telemetry.prices, flags=job.flags,
            files=job.files, args_chars=args_chars, result_chars=len(json.dumps(result)),
            critic=result.get("critic"), budget=job.budget, effort=job.effort)
        with anyio.CancelScope(shield=True):    # a cancelled request would cancel this too; the sinks have time limits
            await self.telemetry.emit(record)

    # ------------------------------------------------------------------ results
    def _stopped(self, job: _Job, job_id: str, s: _Stop) -> dict[str, Any]:
        res: dict[str, Any] = {
            "status": s.status, "job_id": job_id, "route": s.status, "fallback_model": job.fallback_model,
            # the last group that worked on it: a record of what became of the jobs on each server needs that
            "node": job.calls[-1].node if job.calls else None, "model": job.calls[-1].model if job.calls else None,
            "summary": "", "diffstat": None, "flagged": [], "patch_path": None,
            "rounds": job.rounds, "reason": s.reason[:400],
        }
        if s.retryable is not None and s.status == "failed":
            res["retryable"] = s.retryable
        if s.best_est_wait_s is not None:
            res["best_est_wait_s"] = round(s.best_est_wait_s, 1)
        return res

    # ------------------------------------------------------------------ one gateway call
    def _unavailable(self, job: _Job, reason: str, best: float | None = None) -> _Stop:
        """busy if nothing has run yet for this job, else the job already spent local work: failed."""
        if not job.calls:
            return _Stop("busy", reason, best_est_wait_s=best)
        return _Stop("failed", f"local capacity lost: {reason}", True)

    async def _with_room(self, job: _Job, models: list[str]) -> list[str]:
        """Those of `models` whose PC has room now, in the same order, but first the one that this job used
        last (its model is loaded). Without memory settings: `models` as it is."""
        if not self.memory:
            return models
        ask = {m: self.memory[m] for m in models if m in self.memory and m not in job.out}
        job.out |= await no_room(ask, self._memory_transport)
        free = [m for m in models if m not in job.out]
        if not free:
            raise self._none_free(job, models)
        return sorted(free, key=lambda m: m != job.last)

    def _none_free(self, job: _Job, models: list[str]) -> _Stop:
        return self._unavailable(job, "no model PC is free: " + "; ".join(f"{m}: {job.out[m]}" for m in models if m in job.out))

    def _fit(self, models: list[str], messages: list[dict[str, str]], out_tokens: float,
             file_bytes: int, job: _Job | None = None, draft: bool = False) -> list[str]:
        """Narrow `models` to the groups whose context window and file limit can take this call."""
        rc = self.cfg.router
        need = estimate_messages(messages, rc) + out_tokens + rc.context_reserve_tokens
        eff = job.effort if job is not None and draft else None
        fits = self.router.fit(models, need, file_bytes, keep_order=bool(eff))
        if not fits:
            ctx = [g.context_tokens for m in models if (g := self.cfg.group(m)) and g.context_tokens]
            raise _Stop("failed", f"too large for every configured model group: needs about {need:.0f} tokens"
                        f" of context and files up to {file_bytes} bytes"
                        + (f" (largest group context: {max(ctx)} tokens)" if ctx else "")
                        + (f"; effort '{eff}' allows only {', '.join(models)}" if eff else ""), False)
        return fits

    async def _llm(self, job: _Job, stage: str, kind: str, models: list[str],
                   messages: list[dict[str, str]], max_wait_s: float | None, *,
                   out_tokens: float = 0.0, file_bytes: int = 0, bound: bool = False) -> tuple[str, ChatResult]:
        """One chat call through the gateway. Tries each admissible model group in order.

        429/503 (no capacity) and 5xx or malformed replies (that group's servers are failing) both
        move on to the next group: another group is served by other deployments and may be healthy.
        A 5xx is not a capacity signal, so it never starts the cooldown. When every group failed:
        any 429/503 among them -> cooldown and busy; only errors -> failed, retryable. A connection
        failure stops at once (all groups share the gateway), and so does a 4xx (the request itself
        is wrong). `bound`: a lease names the only group this job may use, so its 429 says nothing
        about the others and starts no cooldown."""
        meta = CallMeta(job.job_id, job.task, stage, job.rounds, job.fallback_model,
                        job.effort if stage == "draft" else None)
        models = await self._with_room(job, self._fit(models, messages, out_tokens, file_bytes, job, stage == "draft"))
        try:
            async with self.router.acquire(kind, models, max_wait_s, out_tokens=out_tokens) as slot:
                busy: list[str] = []
                broken: list[str] = []
                full: list[str] = []
                too_big: list[str] = []
                cut: list[str] = []
                ran_out: list[str] = []
                empty: list[str] = []
                what: dict[str, str] = {}       # what happened to each group tried, in order: the reason names all of them
                retry_after: float | None = None
                for model in slot.models:
                    if not self.router.begin_call(model):    # filled up since we were admitted
                        full.append(model)
                        what[model] = "at its concurrency limit"
                        continue
                    try:
                        res = await self.backend.chat(model, messages, meta, self.cfg.request_extra_body(model))
                    except BusyError as e:
                        log.warning("%s call: %s", stage, e)
                        busy.append(model)
                        what[model] = "gateway busy (HTTP 429/503)"
                        retry_after = max(retry_after or 0.0, e.retry_after_s or 0.0) or None
                        continue
                    except ContextTooLargeError as e:
                        log.warning("%s call on %s: %s", stage, model, e)
                        too_big.append(model)
                        what[model] = "the prompt does not fit its context window (HTTP 400/413)"
                        continue
                    except GatewayDownError as e:
                        self.router.cooldown()
                        raise self._unavailable(job, f"gateway unreachable: {e}"[:300]) from None
                    except JobFailedError as e:
                        raise _Stop("failed", e.reason, False) from None
                    except BackendError as e:
                        log.warning("%s call on %s failed, trying the next group: %s", stage, model, e)
                        broken.append(model)
                        what[model] = str(e)[:150]
                        continue
                    finally:
                        self.router.end_call(model)
                    why_cut = self._cut(model, messages, res, out_tokens)
                    if why_cut:
                        # Not a capacity signal: no cooldown, no speed sample. The reply is never used.
                        log.warning("%s reply from %s discarded: %s", stage, model, why_cut)
                        job.calls.append(self._stat(stage, model, res, job.rounds))   # it did cost compute
                        cut.append(model)
                        what[model] = why_cut
                        continue
                    if res.finish_reason == "length":
                        # The model ran out of room (token limit or the context window), often while thinking: the
                        # text is incomplete or empty. Not a cut prompt, not a capacity signal.
                        why = (f"ran out of room (finish_reason length) after {res.completion_tokens} tokens, thinking "
                               "included; reply discarded (see docs/troubleshooting.md: limiting thinking and output)")
                        log.warning("%s reply from %s discarded: %s", stage, model, why)
                        job.calls.append(self._stat(stage, model, res, job.rounds))
                        ran_out.append(model)
                        what[model] = why
                        continue
                    if not res.text.strip():
                        why = ("empty answer: message.content is empty"
                               + (f" and {res.reasoning_chars} characters sit only in reasoning_content, which is never used as an answer"
                                  if res.reasoning_chars else ""))
                        log.warning("%s reply from %s discarded: %s", stage, model, why)
                        job.calls.append(self._stat(stage, model, res, job.rounds))
                        empty.append(model)
                        what[model] = why
                        continue
                    ct = res.completion_tokens
                    if ct is None:     # no usage block: estimate from the text, only to learn the speed
                        ct = max(1, int(len(res.text) / self.cfg.router.chars_per_token))
                    self.router.record_result(model, ct, res.duration_ms, res.wall_s, kind)
                    job.last = model
                    if self.memory:
                        job.out |= {m: w for m, w in what.items() if m in busy or m in broken}
                    return model, res
                named = "; ".join(f"{m}: {w}" for m, w in what.items())[:600]
                if self.memory:       # one PC per group: an error of the server means that the PC is not free either
                    job.out |= {m: w for m, w in what.items() if m in busy or m in broken}
                if busy and not bound:
                    self.router.cooldown(retry_after)     # only a 429/503 is a capacity signal
                if self.memory and set(what) == {*busy, *broken}:
                    raise self._none_free(job, [*job.out])
                if busy:
                    others = "; ".join(f"{m}: {w}" for m, w in what.items() if m not in busy)
                    raise self._unavailable(job, "gateway busy (429/503) for " + ", ".join(busy)
                                            + (f"; also {others}"[:500] if others else ""))
                kinds = {k for k, v in (("cut", cut), ("too_big", too_big), ("full", full), ("broken", broken),
                                        ("ran_out", ran_out), ("empty", empty)) if v}
                if kinds == {"cut"}:
                    raise _Stop("failed", "the server cut the prompt (it did not refuse it); the reply was discarded: "
                                + named[:300], False)
                if kinds == {"too_big"}:
                    raise _Stop("failed", "the prompt does not fit the context window of any model group ("
                                + ", ".join(too_big) + ")", False)
                if full and not broken:      # our own concurrency limit, not a gateway signal: no cooldown. Waiting can help,
                    # so the mix is capacity (busy, or failed+retryable once work was spent), naming every group
                    raise self._unavailable(job, ("at the concurrency limit: " + ", ".join(full)) if kinds == {"full"}
                                            else "no model group free: " + named)
                if kinds == {"broken"}:
                    raise _Stop("failed", "gateway error from every model group: " + named[:300], True)
                # A mix: say what happened to every group. Retryable only if a group failed on an error.
                raise _Stop("failed", "no model group could take the job: " + named, bool(broken))
        except NoCapacityError as nc:
            raise self._unavailable(job, nc.reason, nc.best_est_wait_s) from None

    def _cut(self, model: str, messages: list[dict[str, str]], res: ChatResult, out_tokens: float) -> str | None:
        """Why the reply came from a shortened prompt (see tokens.cut_reason), or None. Without a usage
        block nothing can be compared: such a reply is not protected by this check."""
        rc = self.cfg.router
        if not rc.cut_check:
            return None
        g = self.cfg.group(model)
        return cut_reason(prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
                          cached_tokens=res.cached_tokens, context_tokens=g.context_tokens if g else None,
                          floor_tokens=min_prompt_tokens(messages, rc), out_tokens=out_tokens,
                          finish_reason=res.finish_reason)

    @staticmethod
    def _stat(stage: str, model: str, res: ChatResult, rnd: int) -> CallStat:
        return CallStat(stage, model, res.prompt_tokens, res.completion_tokens, res.node, res.model_id,
                        res.duration_ms, res.call_id, res.wall_s, rnd)

    # ------------------------------------------------------------------ main flow
    async def _execute(self, job: _Job, job_id: str, task: str, brief: str, paths: list[str], repo: str,
                       context_paths: list[str], mode: str, max_wait_s: float | None) -> dict[str, Any]:
        pc = self.cfg.pipeline
        if task not in ("docs", "code"):
            raise _Stop("failed", "task must be 'docs' or 'code'", False)
        if mode not in ("write", "patch"):
            raise _Stop("failed", "mode must be 'write' or 'patch'", False)
        if not brief.strip():
            raise _Stop("failed", "brief is empty", False)
        if not paths:
            raise _Stop("failed", "paths is empty", False)
        gitops.validate_job_id(job_id)
        root: Path = await asyncio.to_thread(gitops.resolve_repo, repo)
        allowed = list(dict.fromkeys(canonical_path(p) for p in paths))
        ctx_paths = [p for p in dict.fromkeys(canonical_path(p) for p in context_paths) if p not in allowed]
        # One job per file at a time: two results for one file would overwrite each other.
        claim = {str(root / p).casefold() for p in allowed}
        taken = [p for p in allowed if str(root / p).casefold() in self._targets]
        if taken:
            raise _Stop("busy", "another offload job in this session is working on " + ", ".join(taken[:5]))
        self._targets |= claim
        try:
            return await self._work(job, job_id, task, brief, root, allowed, ctx_paths, mode, max_wait_s)
        finally:
            self._targets -= claim

    async def _work(self, job: _Job, job_id: str, task: str, brief: str, root: Path, allowed: list[str],
                    ctx_paths: list[str], mode: str, max_wait_s: float | None) -> dict[str, Any]:
        pc = self.cfg.pipeline
        await asyncio.to_thread(gitops.check_denied, root, [*allowed, *ctx_paths], pc.deny_list())
        await asyncio.to_thread(gitops.check_links, root, allowed, ctx_paths)
        await asyncio.to_thread(gitops.check_preconditions, root, allowed, pc.protected_branches, mode == "write")
        if not pc.allow_ignored_context:
            await asyncio.to_thread(gitops.check_context_not_ignored, root, ctx_paths)

        draft_models = self.cfg.models.draft.get(task) or []
        if not draft_models:
            raise _Stop("failed", f"no draft models configured for task '{task}'", False)
        # Effort routing: the label of fallback_model may replace the task's list (order and choice).
        job.effort = self.cfg.effort_label(job.fallback_model)
        if job.effort:
            draft_models = list(self.cfg.router.effort[job.effort])
            if not draft_models:     # not a capacity problem: no cooldown, no call, no lease
                raise _Stop("busy", f"not offloaded for effort '{job.effort}' (router.effort.{job.effort} is empty): "
                            "do this job yourself", None)
        # largest file any candidate group accepts; each call is then narrowed to the groups that fit
        read_cap = max(self.cfg.group_max_file_bytes(m) for m in draft_models)

        before: dict[str, bytes | None] = {}    # the targets as read, compared again before writing

        def load() -> tuple[dict[str, str | None], dict[str, str], dict[str, gitops.TextFormat]]:
            origs: dict[str, str | None] = {}
            fmts: dict[str, gitops.TextFormat] = {}
            for p in allowed:
                before[p] = data = gitops.read_bytes(root, p, read_cap)
                origs[p] = None
                if data is not None:
                    origs[p], fmts[p] = gitops.decode_text(data, p)
            ctx: dict[str, str] = {}
            for p in ctx_paths:
                t = gitops.read_text(root, p, read_cap)
                if t is None:
                    raise gitops.GitOpsError(f"context file not found: {p}")
                ctx[p] = t
            return origs, ctx, fmts

        originals, context, formats = await asyncio.to_thread(load)
        marked = [p for p, t in originals.items() if t and has_markers(t)]
        if marked:
            raise _Stop("failed", "the file contains the markers (<<<FILE ...>>>, <<<END>>>) that separate files in a model's "
                        "answer, so it cannot be edited here; use a cloud subagent: " + ", ".join(marked[:5]), False)
        framed = [p for p, t in originals.items() if t and has_frame_lines(t)]
        if framed:
            raise _Stop("failed", "the file has lines like those that frame a file in the prompt (=== ... TARGET FILE ... ===), "
                        "so they could not be told apart in the answer; use a cloud subagent: " + ", ".join(framed[:5]), False)
        mixed = [p for p, f in formats.items() if f.mixed]
        if mixed:
            raise _Stop("failed", "the file has both kinds of line end (LF and CRLF), so unchanged lines could not be kept as "
                        "they are; use a cloud subagent: " + ", ".join(mixed[:5]), False)
        file_bytes = max((len(t.encode("utf-8")) for t in [*(o for o in originals.values() if o), *context.values()]),
                         default=0)
        rc = self.cfg.router
        if max_wait_s is None and sum(len(o.encode("utf-8")) for o in originals.values() if o) > rc.large_bytes:
            max_wait_s = max(rc.max_wait_s, rc.max_wait_large_s)
        target_tokens = sum(estimate_tokens(o, rc) for o in originals.values() if o)

        est_tokens = int(sum(estimate_tokens(t, rc) for t in [brief, *context.values(), *(o for o in originals.values() if o)])
                         + target_tokens * 1.15 + rc.context_reserve_tokens)
        # Ask only for groups that can take the job: the service may reserve a slot on any of them.
        first = build_draft_messages(task=task, brief=brief, allowed_paths=allowed, context=context, targets=originals)
        draft_models = self._fit(draft_models, first, target_tokens * 1.15, file_bytes, job, True)
        if self.leases.enabled:      # no slot on a PC that has no room
            draft_models = await self._with_room(job, draft_models)
        groups = self.router.ready(task, draft_models, max_wait_s, target_tokens * 1.15) or draft_models
        try:
            async with self.leases.hold(job_id=job_id, task=task, groups=groups, est_tokens=est_tokens,
                                        **self.telemetry.labels()) as lease:
                job.lease = lease
                job.budget = None if lease.mode == "off" else lease.mode
                if lease.mode == "leased":     # the job holds a slot there and nowhere else
                    draft_models = [lease.group] if lease.group else groups
                errors: list[str] | None = None
                for rnd in range(1, pc.max_rounds + 1):
                    job.rounds = rnd
                    self._check_lease(lease)
                    msgs = build_draft_messages(task=task, brief=brief, allowed_paths=allowed, context=context,
                                                targets=originals, errors=errors)
                    model, res = await self._llm(job, "draft", task, draft_models, msgs, max_wait_s,
                                                 out_tokens=target_tokens * 1.15, file_bytes=file_bytes,
                                                 bound=lease.group is not None)
                    stat = self._stat("draft", model, res, rnd)
                    job.calls.append(stat)
                    draft = parse_draft(res.text)
                    draft.files, put_back, unsure = await asyncio.to_thread(self._only_the_change, draft.files, originals)
                    errs = [*draft.errors, *unsure]
                    files: dict[str, str] = {}
                    warnings = []
                    if draft.files:
                        vr = await asyncio.to_thread(validate, files=draft.files, originals=originals,
                                                     allowed=allowed, task=task, cfg=pc, repo_root=root)
                        errs += vr.errors
                        files, warnings = vr.files, vr.warnings
                        files = {p: gitops.conform_final_newline(t, formats[p]) if p in formats else t
                                 for p, t in files.items()}
                        files = {p: gitops.restore_trailing_newlines(t, originals.get(p)) for p, t in files.items()}
                    if errs:
                        errors = errs
                        log.info("job %s round %d rejected: %s", job_id, rnd, errs[:3])
                        continue
                    changes = {p: (originals[p], t) for p, t in files.items() if originals[p] != t}
                    if put_back and not changes:
                        raise _Stop("failed", "the model changed nothing but white space (" + ", ".join(put_back)[:200]
                                    + "), and that is never written: it cannot be told from damage. Do this edit yourself.", False)
                    issues: list[dict] = []
                    extra: list[tuple[str, str]] = []
                    if changes and not pc.critic_enabled:
                        job.critic = "off"
                    if changes and pc.critic_enabled:
                        self._check_lease(lease)
                        issues_or_note = await self._critic(job, task, brief, context, changes, max_wait_s)
                        if isinstance(issues_or_note, str):
                            job.critic, job.critic_note = "skipped", issues_or_note
                            extra.append((next(iter(changes)), issues_or_note))
                        else:
                            job.critic = "ran"
                            issues = issues_or_note
                            high = [i for i in issues if i["severity"] == "high"]
                            if high:
                                if rnd == pc.max_rounds:
                                    raise _Stop("failed", "critic reported high-severity issues in the final round: "
                                                + "; ".join(i["issue"] for i in high)[:300], False)
                                errors = issues_to_errors(high)
                                continue
                    job.model = model
                    result = await self._finish(job, root, job_id, mode, allowed, draft.summary, changes,
                                                warnings, issues, extra, formats, before)
                    if put_back:
                        result["restored"] = put_back    # white space outside the change, put back to the original's
                    job.successful_draft = stat     # only now: a result that was not written saved nothing
                    return result
                raise _Stop("failed", f"no valid draft after {pc.max_rounds} rounds: " + "; ".join((errors or [])[:3]), False)

        except LeaseBusy as lb:
            raise _Stop("busy", lb.reason, best_est_wait_s=lb.retry_after_s) from None
        except LeaseRejected as lr:
            raise _Stop("failed", lr.reason, False) from None

    @staticmethod
    def _only_the_change(files: dict[str, str], originals: dict[str, str | None]
                         ) -> tuple[dict[str, str], dict[str, int], list[str]]:
        """What the model returned without the damage of copying a file (keep.py): the files, the number of
        places put back per file, and what is not certain enough to be written."""
        out: dict[str, str] = {}
        counts: dict[str, int] = {}
        unsure: list[str] = []
        for raw, text in files.items():
            try:
                p = canonical_path(raw)
            except PathError:
                p = raw                          # validate() names it
            old = originals.get(p)
            try:
                text = strip_frame(text)
                if old:
                    text, n = keep_only_the_change(p, old, text)
                    if n:
                        counts[p] = n
                elif text.strip():
                    text = text.rstrip("\n") + "\n"
            except Unsure as e:
                unsure.append(str(e) if str(e).startswith(p) else f"{p}: {e}")
            out[raw] = text
        return out, counts, unsure

    @staticmethod
    def _check_lease(lease: LeaseHandle) -> None:
        if lease.rejected:
            raise lease.rejected

    async def _critic(self, job: _Job, task: str, brief: str, context: dict[str, str],
                      changes: dict[str, tuple[str | None, str]], max_wait_s: float | None) -> list[dict] | str:
        """Returns the issues list, or a string note if the critic could not run / be parsed."""
        models = self.cfg.models.critic
        if not models:
            return "critic skipped: no critic model configured"
        diffs = {p: file_patch(p, o, n) for p, (o, n) in changes.items()}
        msgs = build_critic_messages(brief=brief, context=context, diffs=diffs)
        try:
            model, res = await self._llm(job, "critic", "critic", models, msgs, max_wait_s,
                                         out_tokens=self.cfg.router.expected_tokens.get("critic", 800.0))
        except _Stop as s:
            return f"critic skipped: {s.reason}"[:300]
        job.calls.append(self._stat("critic", model, res, job.rounds))
        issues = parse_issues(res.text)
        if issues is None:
            return "critic output was not valid JSON; hunk not machine-reviewed"
        return issues

    async def _finish(self, job: _Job, root: Path, job_id: str, mode: str, allowed: list[str], summary: str,
                      changes: dict[str, tuple[str | None, str]], warnings: list, issues: list[dict],
                      extra: list[tuple[str, str]],
                      formats: dict[str, gitops.TextFormat], before: dict[str, bytes | None]) -> dict[str, Any]:
        pc = self.cfg.pipeline
        flags = compute_flags(changes, warnings, issues, pc, extra)
        job.flags, job.files = len(flags), len(changes)
        patch_path = None
        if changes:
            await asyncio.to_thread(gitops.check_unchanged, root, before)
            # the branch or the state of the files in git may have changed too
            await asyncio.to_thread(gitops.check_preconditions, root, allowed, pc.protected_branches, mode == "write")
            if mode == "patch":
                # the patch must match the bytes on disk (CRLF, BOM), or `git apply` rejects it
                def raw(p: str, t: str | None) -> str | None:
                    return None if t is None else gitops.render_text(t, formats.get(p, gitops.TextFormat()))
                text = "".join(file_patch(p, raw(p, o), raw(p, n)) for p, (o, n) in changes.items())
                patch_path = await asyncio.to_thread(gitops.write_patch, root, job_id, text)
            else:
                # Shielded: a cancelled wait would leave the thread writing after the file is free again.
                with anyio.CancelScope(shield=True):
                    await asyncio.to_thread(gitops.apply_write, root, {p: n for p, (_o, n) in changes.items()}, allowed,
                                            formats, before)
            diffstat = gitops.diffstat(changes)
        else:
            diffstat = "no changes"
        summary = (summary or f"Updated {len(changes)} file(s)").strip()[:pc.max_summary_chars]
        result: dict[str, Any] = {
            "status": "done", "job_id": job_id, "route": "local", "fallback_model": job.fallback_model,
            "node": job.node, "model": job.model,
            "summary": summary, "diffstat": diffstat, "flagged": flags[:pc.max_flagged],
            "patch_path": patch_path, "rounds": job.rounds, "critic": job.critic,
        }
        if job.critic == "skipped":
            # The job did succeed, but nothing machine-reviewed the diff: say so loudly.
            result["critic_skipped"] = True
            result["warning"] = ("CRITIC SKIPPED: " + job.critic_note + ". The flagged list is incomplete; "
                                 "read the full diff, not only the flagged hunks.")[:400]
            result["summary"] = "[CRITIC SKIPPED - read the full diff] " + summary
        if len(flags) > pc.max_flagged:
            result["flagged_truncated"] = len(flags) - pc.max_flagged
        return result
