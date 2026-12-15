"""draft -> validate -> critic -> retry -> flag -> apply (PLAN section 5)."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import gitops
from .backend import BackendError, BusyError, ChatResult, NodeDownError, OllamaBackend
from .config import Config
from .flags import compute_flags, file_patch
from .parse import parse_draft, parse_issues
from .prompts import build_critic_messages, build_draft_messages, issues_to_errors
from .router import NoCapacityError, Router, Slot
from .telemetry import CallStat, Telemetry, build_record
from .validate import norm_path, validate

log = logging.getLogger("offload.pipeline")


class _Stop(Exception):
    def __init__(self, status: str, reason: str, retryable: bool | None = None,
                 best_est_wait_s: float | None = None) -> None:
        super().__init__(reason)
        self.status, self.reason, self.retryable, self.best_est_wait_s = status, reason, retryable, best_est_wait_s


@dataclass
class _Job:
    calls: list[CallStat] = field(default_factory=list)
    rounds: int = 0
    node: str | None = None
    model: str | None = None
    successful_draft: CallStat | None = None
    flags: int = 0
    files: int = 0
    node_failures: int = 0


def default_job_id(task: str) -> str:
    return f"{task}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{secrets.token_hex(2)}"


class Pipeline:
    def __init__(self, cfg: Config, backend: OllamaBackend, router: Router, telemetry: Telemetry) -> None:
        self.cfg, self.backend, self.router, self.telemetry = cfg, backend, router, telemetry

    # ------------------------------------------------------------------ public
    async def run(self, *, task: str, brief: str, paths: list[str], repo: str,
                  context_paths: list[str] | None = None, mode: str = "write",
                  job_id: str | None = None, max_wait_s: float | None = None) -> dict[str, Any]:
        job_id = job_id or default_job_id(task if task in ("docs", "code") else "job")
        args_chars = len(json.dumps({"task": task, "brief": brief, "paths": paths, "repo": repo,
                                     "context_paths": context_paths, "mode": mode, "job_id": job_id,
                                     "max_wait_s": max_wait_s}))
        job = _Job()
        try:
            result = await self._execute(job, job_id, task, brief, paths, repo, context_paths or [],
                                         mode, max_wait_s)
        except _Stop as s:
            result = self._stopped(job, job_id, s)
        except gitops.GitOpsError as e:
            result = self._stopped(job, job_id, _Stop("failed", e.reason, False))
        except Exception as e:   # never let one job take the server down
            log.exception("job %s crashed", job_id)
            result = self._stopped(job, job_id, _Stop("failed", f"internal error: {type(e).__name__}: {e}", False))
        route = result["route"]
        record = build_record(
            job_id=job_id, task=task, route=route, node=result.get("node"), model=result.get("model"),
            calls=job.calls, rounds=job.rounds, successful_draft=job.successful_draft,
            cf=self.cfg.telemetry.counterfactual, prices=self.telemetry.prices, flags=job.flags,
            files=job.files, args_chars=args_chars, result_chars=len(json.dumps(result)))
        await self.telemetry.emit(record)
        return result

    # ------------------------------------------------------------------ results
    def _stopped(self, job: _Job, job_id: str, s: _Stop) -> dict[str, Any]:
        res: dict[str, Any] = {
            "status": s.status, "job_id": job_id, "route": s.status, "node": None, "model": None,
            "summary": "", "diffstat": None, "flagged": [], "patch_path": None,
            "rounds": job.rounds, "reason": s.reason[:400],
        }
        if s.retryable is not None and s.status == "failed":
            res["retryable"] = s.retryable
        if s.best_est_wait_s is not None:
            res["best_est_wait_s"] = round(s.best_est_wait_s, 1)
        return res

    # ------------------------------------------------------------------ LLM call with cross-node retry
    async def _llm(self, job: _Job, stage: str, kind: str, models: list[str],
                   messages: list[dict[str, str]], max_wait_s: float | None) -> tuple[Slot, ChatResult]:
        exclude: list[str] = []
        failures = 0
        while True:
            err: Exception
            try:
                async with self.router.acquire(kind, models, max_wait_s, None, exclude) as slot:
                    try:
                        res = await self.backend.chat(slot.url, slot.model, messages)
                    except (NodeDownError, BusyError) as e:
                        self.router.cooldown(slot.node)
                        err = e
                    except BackendError as e:
                        err = e
                    else:
                        self.router.record_result(slot.node, slot.model, res.eval_count, res.eval_duration)
                        return slot, res
                    exclude.append(slot.node)
            except NoCapacityError as nc:
                if job.node_failures == 0 and not job.calls:
                    raise _Stop("busy", nc.reason, best_est_wait_s=nc.best_est_wait_s) from None
                raise _Stop("failed", f"local capacity lost: {nc.reason}", True) from None
            failures += 1
            job.node_failures += 1
            log.warning("%s call failed on %s (%s)", stage, exclude[-1], err)
            if failures > self.cfg.router.max_node_retries:
                raise _Stop("failed", f"node error on {exclude[-1]}: {err}", True)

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
        allowed = list(dict.fromkeys(norm_path(p) for p in paths))
        ctx_paths = [p for p in dict.fromkeys(norm_path(p) for p in context_paths) if p not in allowed]
        await asyncio.to_thread(gitops.check_preconditions, root, allowed, pc.protected_branches)

        def load() -> tuple[dict[str, str | None], dict[str, str]]:
            origs = {p: gitops.read_text(root, p, pc.max_file_bytes) for p in allowed}
            ctx: dict[str, str] = {}
            for p in ctx_paths:
                t = gitops.read_text(root, p, pc.max_file_bytes)
                if t is None:
                    raise gitops.GitOpsError(f"context file not found: {p}")
                ctx[p] = t
            return origs, ctx

        originals, context = await asyncio.to_thread(load)
        draft_models = self.cfg.models.draft.get(task) or []
        if not draft_models:
            raise _Stop("failed", f"no draft models configured for task '{task}'", False)

        errors: list[str] | None = None
        for rnd in range(1, pc.max_rounds + 1):
            job.rounds = rnd
            msgs = build_draft_messages(task=task, brief=brief, allowed_paths=allowed, context=context,
                                        targets=originals, errors=errors)
            slot, res = await self._llm(job, "draft", task, draft_models, msgs, max_wait_s)
            stat = CallStat("draft", slot.node, slot.model, res.prompt_eval_count, res.eval_count,
                            res.eval_duration, res.total_duration, rnd)
            job.calls.append(stat)
            draft = parse_draft(res.text)
            errs = list(draft.errors)
            files: dict[str, str] = {}
            warnings = []
            if draft.files:
                vr = await asyncio.to_thread(validate, files=draft.files, originals=originals,
                                             allowed=allowed, task=task, cfg=pc, repo_root=root)
                errs += vr.errors
                files, warnings = vr.files, vr.warnings
            if errs:
                errors = errs
                log.info("job %s round %d rejected: %s", job_id, rnd, errs[:3])
                continue
            changes = {p: (originals[p], t) for p, t in files.items() if originals[p] != t}
            issues: list[dict] = []
            extra: list[tuple[str, str]] = []
            if changes and pc.critic_enabled:
                issues_or_note = await self._critic(job, task, brief, context, changes, max_wait_s)
                if isinstance(issues_or_note, str):
                    extra.append((next(iter(changes)), issues_or_note))
                else:
                    issues = issues_or_note
                    high = [i for i in issues if i["severity"] == "high"]
                    if high:
                        if rnd == pc.max_rounds:
                            raise _Stop("failed", "critic reported high-severity issues in the final round: "
                                        + "; ".join(i["issue"] for i in high)[:300], False)
                        errors = issues_to_errors(high)
                        continue
            job.successful_draft = stat
            job.node, job.model = slot.node, slot.model
            return await self._finish(job, root, job_id, mode, allowed, draft.summary, changes,
                                      warnings, issues, extra)
        raise _Stop("failed", f"no valid draft after {pc.max_rounds} rounds: " + "; ".join((errors or [])[:3]), False)

    async def _critic(self, job: _Job, task: str, brief: str, context: dict[str, str],
                      changes: dict[str, tuple[str | None, str]], max_wait_s: float | None) -> list[dict] | str:
        """Returns the issues list, or a string note if the critic could not run / be parsed."""
        models = self.cfg.models.critic
        if not models:
            return "critic skipped: no critic model configured"
        diffs = {p: file_patch(p, o, n) for p, (o, n) in changes.items()}
        msgs = build_critic_messages(brief=brief, context=context, diffs=diffs)
        try:
            slot, res = await self._llm(job, "critic", "critic", models, msgs, max_wait_s)
        except _Stop as s:
            return f"critic skipped: {s.reason}"[:300]
        job.calls.append(CallStat("critic", slot.node, slot.model, res.prompt_eval_count, res.eval_count,
                                  res.eval_duration, res.total_duration, job.rounds))
        issues = parse_issues(res.text)
        if issues is None:
            return "critic output was not valid JSON; hunk not machine-reviewed"
        return issues

    async def _finish(self, job: _Job, root: Path, job_id: str, mode: str, allowed: list[str], summary: str,
                      changes: dict[str, tuple[str | None, str]], warnings: list, issues: list[dict],
                      extra: list[tuple[str, str]]) -> dict[str, Any]:
        pc = self.cfg.pipeline
        flags = compute_flags(changes, warnings, issues, pc, extra)
        job.flags, job.files = len(flags), len(changes)
        patch_path = None
        if changes:
            if mode == "patch":
                text = "".join(file_patch(p, o, n) for p, (o, n) in changes.items())
                patch_path = await asyncio.to_thread(gitops.write_patch, root, job_id, text)
            else:
                await asyncio.to_thread(gitops.apply_write, root, {p: n for p, (_o, n) in changes.items()}, allowed)
            diffstat = await asyncio.to_thread(gitops.diffstat, root, changes, mode)
        else:
            diffstat = "no changes"
        summary = (summary or f"Updated {len(changes)} file(s)").strip()[:pc.max_summary_chars]
        result: dict[str, Any] = {
            "status": "done", "job_id": job_id, "route": "local", "node": job.node, "model": job.model,
            "summary": summary, "diffstat": diffstat, "flagged": flags[:pc.max_flagged],
            "patch_path": patch_path, "rounds": job.rounds,
        }
        if len(flags) > pc.max_flagged:
            result["flagged_truncated"] = len(flags) - pc.max_flagged
        return result
