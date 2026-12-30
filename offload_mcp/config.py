"""Configuration models (pydantic) and YAML loading."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

log = logging.getLogger("offload.config")
ENV_CONFIG = "OFFLOAD_CONFIG"
ENV_GROUP_MEMORY = "OFFLOAD_GROUP_MEMORY"   # JSON {"<group>": {the fields of MemoryCfg}}, over groups.<name>.memory
DEFAULT_CONFIG_PATH = "config/offload.yaml"

DEFAULT_FLAG_PATTERNS = [
    r"\bfans?\b",
    r"\bpwm\b",
    r"\brpm\b",
    r"\bcurves?\b",
    r"\bvoltage\b",
    r"\bfirmware\b",
    r"\bflash(ed|ing)?\b",
    r"\beeprom\b",
    r"\bpersist(ent|ence)?\b",
    r"\brollback\b",
    r"\brm\s",
    r"\bdd\s",
    r"\bsudo\b",
]


# Files the server itself would otherwise read and send to a model. Claude's own read
# restrictions do not apply to this process, so it carries its own deny-list. Patterns are
# case-insensitive globs matched against every path component (a pattern containing "/" is
# matched against the whole relative path and each of its leading folders).
DEFAULT_DENY_PATHS = [
    ".env", ".env.*", "*.env",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "*.kdbx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".git-credentials", ".htpasswd",
    "credentials", "credentials.*", "service-account*.json", "service_account*.json",
    "*.tfstate", "*.tfstate.*", "*.tfvars",
    "secret", "secrets", ".secrets", "secret.*", "secrets.*", "*.secret", "*.secrets",
    ".ssh", ".aws", ".gnupg", ".kube", ".docker",
]
# Template files that carry no secrets, exempt from the patterns above.
DENY_EXEMPT_SUFFIXES = (".example", ".sample", ".template", ".dist")


class ModelsCfg(BaseModel):
    # Preference lists, best first. Entries are LiteLLM model group names (the `model_name`
    # values in the gateway's model_list), not Ollama tags.
    draft: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "docs": ["qwen3-coder-next", "qwen3-coder:30b"],
            "code": ["qwen3-coder-next", "qwen3-coder:30b"],
        }
    )
    critic: list[str] = Field(default_factory=lambda: ["qwen3:32b"])


class MemoryCfg(BaseModel):
    """What the PC of a group must have free before a call (see memory.py). The url is its own small server
    (ClaudeBox ships one), not the model server."""

    model_config = ConfigDict(extra="forbid")
    url: str = Field(pattern=r"^https?://[^\s\\@#]+$")
    min_available_mb: float = Field(ge=0)
    min_available_loaded_mb: float | None = Field(None, ge=0)   # counts instead while the model is loaded already
    min_swap_free_mb: float = Field(0, ge=0)
    required: bool = True                # no answer: true = the group is not used, false = it is


class GroupCfg(BaseModel):
    """One named LiteLLM model group, i.e. one pool member (or class of members) with its own size.

    Every field is optional; a group that is not listed, or a field left out, means "no limit" or
    "learn it", which is how older configs behaved."""

    context_tokens: int | None = None    # context window the server really runs with (prompt + output)
    max_file_bytes: int | None = None    # largest file this group is given (default: pipeline.max_file_bytes)
    concurrency: int | None = None       # concurrent calls this group's servers can take
    tps: float | None = None             # seed tokens/sec until real responses refine it
    memory: MemoryCfg | None = None      # ask its PC for free memory before every call; without room the next group is tried
    # Request fields for this group's calls, merged over gateway.extra_body (this group's value wins), e.g.
    # {num_ctx: 16384} or a server option that refuses a too-long prompt instead of cutting it.
    extra_body: dict[str, Any] = Field(default_factory=dict)


class GatewayCfg(BaseModel):
    """The LiteLLM proxy: the only thing offload-mcp talks to."""

    url: str = "http://litellm:4000"
    api_key_env: str = "LITELLM_API_KEY"   # NAME of the env var holding the virtual key; never the key
    end_user_id: str | None = None         # default: "offload@<hostname>"
    timeout_s: float = 900.0
    connect_timeout_s: float = 5.0
    temperature: float = 0.2
    extra_body: dict[str, Any] = Field(default_factory=dict)   # merged into the request JSON (max_tokens, ...)


class RouterCfg(BaseModel):
    max_agent_slots: int = 4           # concurrent gateway calls per offload-mcp process
    max_wait_s: float = 120.0          # default for offload_edit(max_wait_s=...)
    # Files come back whole, so a large one takes longer: from this many bytes of targets on, the limit is
    # max_wait_large_s if that is more (0: never). A max_wait_s in the call always wins.
    max_wait_large_s: float = 300.0
    large_bytes: int = 10 * 1024
    queue_wait_s: float = 0.0          # >0: poll for a free slot this long before returning busy
    poll_interval_s: float = 2.0
    cooldown_s: float = 30.0           # after a 429/503/connection error, new jobs return busy at once
    ewma_alpha: float = 0.3
    # A reply shorter than this says little about speed (most of its time is prompt reading or model
    # loading), so it does not change the learned tokens/sec.
    min_sample_tokens: int = 200
    # A learned speed that keeps a group out is forgotten this long after it was measured, so the
    # group gets another chance.
    relearn_after_s: float = 300.0
    # Expected output tokens per call type, used for est_wait_s. For the critic this is the most it
    # is expected to write; the estimate uses what its replies really were when they are shorter.
    expected_tokens: dict[str, float] = Field(
        default_factory=lambda: {"docs": 3000.0, "code": 3000.0, "critic": 800.0}
    )
    # Seed tokens/sec per model group until real responses refine the EWMA. A group with no seed
    # starts usable (estimated wait 0) and its speed is learned from the first response.
    default_tps: dict[str, float] = Field(default_factory=dict)
    default_tps_fallback: float | None = None   # optional seed for every group not listed above
    # Order in which the groups that fit a job are tried: "list" = as written in models.*,
    # "smallest_fit" = smallest context first, so small jobs leave the big servers free.
    route: Literal["list", "smallest_fit"] = "list"
    chars_per_token: float = 3.5       # to estimate prompt/output size from text (letters and spaces; digits, punctuation, non-ASCII and hash-like runs count more under dense_estimate)
    # true: an ASCII digit counts 1 token (Qwen-family tokenizers split numbers into single digits), ASCII
    # punctuation 0.7, a non-ASCII character 1, and a long space-free run with digits (hex, UUID, base64) 0.9 per
    # character, so numbers, JSON, dense code and non-English text are not under-estimated. false: plain length / chars_per_token as in older versions.
    dense_estimate: bool = True
    # After a reply: treat it as coming from a shortened prompt (discard it) when the usage block shows it.
    # A text of N characters (runs of one repeated character counted as two) must be counted as at least
    # N / cut_min_chars_per_token prompt tokens. Real text is 2-5 characters per token, so 6 leaves room.
    cut_check: bool = True
    cut_min_chars_per_token: float = Field(6.0, gt=0)
    context_reserve_tokens: int = 1500 # headroom for the system prompt and a model's thinking
    # Effort routing (optional, off when None): a job's fallback_model label (haiku, sonnet, opus, or a
    # full model ID with exactly one of them as a whole word part) picks the draft groups, best first.
    # The list replaces models.draft.<task> for that job and its order wins over `route`; an empty list
    # means "never local for this effort". A label with no entry uses the task's normal list.
    effort: dict[str, list[str]] | None = None

    @field_validator("effort")
    @classmethod
    def _effort_labels(cls, v: dict[str, list[str]] | None) -> dict[str, list[str]] | None:
        if v is None:
            return None
        out: dict[str, list[str]] = {}
        for label, groups in v.items():
            key = str(label).strip().lower()
            if not key or key in out:
                raise ValueError(f"router.effort: empty or repeated label {label!r}")
            if any(not isinstance(g, str) or not g.strip() for g in groups):
                raise ValueError(f"router.effort.{label}: group names must be non-empty strings")
            out[key] = list(dict.fromkeys(g.strip() for g in groups))
        return out


class PipelineCfg(BaseModel):
    max_rounds: int = 3
    max_file_bytes: int = 200 * 1024
    critic_enabled: bool = True
    shrink_threshold: float = 0.6      # docs: hard error if a file shrinks by more than this fraction
    # Exact branch names or glob patterns such as "release/*".
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "integration"])
    # Sensitive-path deny-list, applied to `paths` and `context_paths`. deny_paths adds to the
    # built-in list; deny_defaults: false switches the built-in list off.
    deny_paths: list[str] = Field(default_factory=list)
    deny_defaults: bool = True
    # Files that git ignores are never targets. As context they are refused too, unless this is on.
    allow_ignored_context: bool = False
    flag_patterns: list[str] = Field(default_factory=lambda: list(DEFAULT_FLAG_PATTERNS))
    max_flagged: int = 30
    max_summary_chars: int = 300
    # Commands whose `--help` may be executed (5 s timeout) to check CLI flags in docs.
    allowlisted_commands: list[str] = Field(default_factory=list)
    help_timeout_s: float = 5.0

    def deny_list(self) -> list[str]:
        return ([*DEFAULT_DENY_PATHS] if self.deny_defaults else []) + list(self.deny_paths)


class LeaseCfg(BaseModel):
    """Optional shared capacity limit across sessions (see docs/LEASE-API.md). Off unless url is set."""

    url: str | None = None
    token_env: str | None = None       # NAME of the env var holding a bearer token (never the token)
    timeout_s: float = 3.0
    ttl_s: int = Field(600, ge=1)      # lease lifetime requested; renewed every third of it while a job runs
    required: bool = False             # true: no lease, no job (busy), also when the service cannot be used
    fallback_slots: int = 1            # local concurrent jobs per process when the service is unreachable
    unreachable_backoff_s: float = 30.0   # after a failed call, skip the service this long


class SinkCfg(BaseModel):
    type: str                          # "jsonl" | "http"
    path: str | None = None            # jsonl
    url: str | None = None             # http
    timeout_s: float = 3.0
    token_env: str | None = None       # http: NAME of the env var holding a bearer token (never the token)


class CounterfactualCfg(BaseModel):
    orchestrator_model: str = "sonnet" # model that pays the call/result overhead
    tokenizer_factor: float = 1.0      # Qwen tokens -> Claude tokens
    agent_turns: int = 6               # turns a cloud subagent would take (input re-read each turn)
    cached_prefix_tokens: int = 8000   # subagent system prompt + tool defs, assumed warm
    cache_write_tokens: int = 8000     # cache write per job


class TelemetryCfg(BaseModel):
    sinks: list[SinkCfg] = Field(
        default_factory=lambda: [SinkCfg(type="jsonl", path=".offload/telemetry.jsonl")]
    )
    prices_path: str = "prices.yaml"   # relative to the config file
    # Optional labels: ordinary names, also with spaces and accents, up to 100 characters, no paths
    # (telemetry.clean_label). Without them the OFFLOAD_PROJECT / OFFLOAD_SESSION environment variables are used.
    project: str | None = None
    session: str | None = None
    counterfactual: CounterfactualCfg = Field(default_factory=CounterfactualCfg)


class Config(BaseModel):
    gateway: GatewayCfg = Field(default_factory=GatewayCfg)
    models: ModelsCfg = Field(default_factory=ModelsCfg)
    router: RouterCfg = Field(default_factory=RouterCfg)
    lease: LeaseCfg = Field(default_factory=LeaseCfg)
    groups: dict[str, GroupCfg] = Field(default_factory=dict)   # per model group: size, limits, speed seed
    pipeline: PipelineCfg = Field(default_factory=PipelineCfg)
    telemetry: TelemetryCfg = Field(default_factory=TelemetryCfg)
    # Filled by load_config: directory of the config file (for relative paths).
    base_dir: Path = Field(default_factory=Path.cwd, exclude=True)

    @model_validator(mode="after")
    def _effort_groups_exist(self) -> "Config":
        """With a `groups:` block the pool is described, so an effort entry naming another group is a typo
        (it would fail every job at the gateway). Without one, any name is accepted, as in models.*."""
        if self.router.effort and self.groups:
            for label, names in self.router.effort.items():
                unknown = [n for n in names if n not in self.groups]
                if unknown:
                    raise ValueError(f"router.effort.{label}: not in groups: {', '.join(unknown)}")
        return self

    def group(self, name: str) -> GroupCfg | None:
        return self.groups.get(name)

    def effort_label(self, fallback_model: str | None) -> str | None:
        """The router.effort key that a fallback_model names, else None. The plain label, or a full
        model ID such as claude-haiku-x-y that holds exactly one of the labels as a whole word part
        (split at anything that is not a letter or digit). Two labels, or none: None."""
        eff = self.router.effort
        if not eff or not fallback_model:
            return None
        v = fallback_model.strip().lower()
        if v in eff:
            return v
        hits = {w for w in re.split(r"[^a-z0-9]+", v) if w in eff}
        return hits.pop() if len(hits) == 1 else None

    def request_extra_body(self, name: str) -> dict[str, Any]:
        """gateway.extra_body with the group's own extra_body merged over it (top-level keys)."""
        g = self.groups.get(name)
        return {**self.gateway.extra_body, **(g.extra_body if g else {})}

    def groups_without_context(self) -> list[str]:
        """Groups named in models.* (draft, critic and effort lists) that have no context_tokens: no
        pre-send size check is possible for them."""
        used: list[str] = []
        for names in [*self.models.draft.values(), self.models.critic, *(self.router.effort or {}).values()]:
            used += names
        return [n for n in dict.fromkeys(used) if not ((g := self.groups.get(n)) and g.context_tokens)]

    def group_max_file_bytes(self, name: str) -> int:
        g = self.groups.get(name)
        return g.max_file_bytes if g and g.max_file_bytes else self.pipeline.max_file_bytes

    def resolve_path(self, p: str) -> Path:
        path = Path(p).expanduser()
        return path if path.is_absolute() else (self.base_dir / path)


def resolve_config_path(explicit: str | None = None) -> Path:
    candidate = explicit or os.environ.get(ENV_CONFIG) or DEFAULT_CONFIG_PATH
    return Path(candidate).expanduser()


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    p = resolve_config_path(str(path) if path else None)
    if not p.is_file():
        raise FileNotFoundError(
            f"offload config not found: {p} (set --config or ${ENV_CONFIG})"
        )
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = Config.model_validate(data)
    raw = os.environ.get(ENV_GROUP_MEMORY, "").strip()
    if raw:      # from whoever starts this process and keeps these settings elsewhere
        checks = json.loads(raw)
        if not isinstance(checks, dict):
            raise ValueError(f"${ENV_GROUP_MEMORY}: expected an object")
        for name, fields in checks.items():
            if name in cfg.groups:
                cfg.groups[name].memory = MemoryCfg.model_validate(fields)
            else:
                log.warning("$%s names a group that is not in groups: %s", ENV_GROUP_MEMORY, str(name)[:80])
    cfg.base_dir = p.resolve().parent
    return cfg


def load_prices(cfg: Config) -> dict[str, dict[str, float | None]]:
    """model -> {input, output, cache_read, cache_write}; missing file -> {}."""
    p = cfg.resolve_path(cfg.telemetry.prices_path)
    if not p.is_file():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    out: dict[str, dict[str, float | None]] = {}
    for model, row in data.items():
        if isinstance(row, dict):
            out[str(model)] = {
                k: (float(v) if isinstance(v, (int, float)) else None) for k, v in row.items()
            }
    return out
