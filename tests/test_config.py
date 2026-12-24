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
