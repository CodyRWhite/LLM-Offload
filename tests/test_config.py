"""The shipped examples load and agree with each other."""
from pathlib import Path

import yaml

from offload_mcp.config import load_config

ROOT = Path(__file__).resolve().parent.parent


def test_example_config_loads_and_every_group_is_described():
    cfg = load_config(ROOT / "config" / "offload.example.yaml")
    used = {m for names in cfg.models.draft.values() for m in names} | set(cfg.models.critic)
    assert used <= set(cfg.groups)
    assert {"small", "medium", "large"} <= set(cfg.groups)
    assert cfg.groups["small"].context_tokens < cfg.groups["large"].context_tokens
    assert cfg.lease.url is None and cfg.pipeline.deny_defaults is True
    assert cfg.router.default_tps == {}


def test_litellm_example_defines_the_same_groups_as_the_offload_example():
    gw = yaml.safe_load((ROOT / "deploy" / "litellm.config.yaml").read_text())
    names = {m["model_name"] for m in gw["model_list"]}
    cfg = load_config(ROOT / "config" / "offload.example.yaml")
    assert names == set(cfg.groups) == {"small", "medium", "large"}
    hosts = {m["litellm_params"]["api_base"] for m in gw["model_list"]}
    assert len(hosts) == 3                                  # three different servers, not three copies


def test_commented_effort_block_in_the_example_is_valid():
    text = (ROOT / "config" / "offload.example.yaml").read_text()
    lines = [ln[3:] if ln.startswith("  # ") else ln for ln in text.splitlines()]
    start = next(i for i, ln in enumerate(lines) if ln.startswith("effort:"))
    block = "\n".join(["router:", *("  " + ln for ln in lines[start:start + 4])])
    cfg = load_config_from_text(block, text)
    assert cfg.router.effort == {"haiku": ["small", "medium"], "sonnet": ["medium", "large"], "opus": ["large"]}


def load_config_from_text(block, full_text):
    from offload_mcp.config import Config
    data = yaml.safe_load(full_text)
    data["router"].update(yaml.safe_load(block)["router"])
    return Config.model_validate(data)
