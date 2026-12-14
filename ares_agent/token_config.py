"""Native token policy. Workspace configuration is never sent in a prompt."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml
from filelock import FileLock


@dataclass(frozen=True)
class TokenBudgets:
    trivial_turn_max: int = 800
    hot_context_max: int = 1500


@dataclass(frozen=True)
class TokenPolicy:
    optimization: str = "on"
    trim_level: bool = True
    epoch_compact: bool = True
    savings_profile: str = "full"
    voice: bool = False
    uptonow: bool = True
    budgets: TokenBudgets = TokenBudgets()
    resume_mode: str = "hot"
    routing: dict[str, str] = field(default_factory=dict)
    configured: bool = False


DEFAULT_YAML = """# Ares token configuration
optimization: auto
trim_level: on
epoch_compact: on
savings_profile: full
voice: off
uptonow: on
budgets:
  trivial_turn_max: 800
  hot_context_max: 1500
resume_mode: hot
# Per-workspace overrides: .ares/config.yaml
# routing accepts base_model and role names mapped to provider/model.
"""


def token_config_path():
    configured = os.environ.get("ARES_TOKEN_CONFIG")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".ares" / "ares.yaml"


def initialize_token_config():
    path = token_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8", newline="\n") as target:
            target.write(DEFAULT_YAML)
    except FileExistsError:
        pass
    return path


def _read(path):
    if not path.exists():
        return {}
    if path.stat().st_size > 256_000:
        raise ValueError(f"{path.name} exceeds the configuration size limit")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in {path.name}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a configuration mapping")
    return data


def _merge(policy, data):
    fields = {}
    optimization = data.get("optimization", policy.optimization)
    if type(optimization) is bool:
        optimization = "on" if optimization else "off"
    if optimization not in {"on", "off", "auto"}:
        raise ValueError("optimization must be on, off or auto")
    fields["optimization"] = optimization
    for key in ("trim_level", "epoch_compact", "voice", "uptonow"):
        value = data.get(key, getattr(policy, key))
        if isinstance(value, str) and value in {"on", "off"}:
            value = value == "on"
        if type(value) is not bool:
            raise ValueError(f"Set {key} to on or off")
        fields[key] = value
    for key, options in (
        ("savings_profile", ("full", "standard")),
        ("resume_mode", ("hot", "full")),
    ):
        value = data.get(key, getattr(policy, key))
        if value not in options:
            raise ValueError(f"Set {key} to {' or '.join(options)}")
        fields[key] = value
    budgets = data.get("budgets", {})
    if not isinstance(budgets, dict):
        raise ValueError("budgets must be a mapping")
    limits = {}
    for key in ("trivial_turn_max", "hot_context_max"):
        value = budgets.get(key, getattr(policy.budgets, key))
        if type(value) is not int or not 32 <= value <= 16000:
            raise ValueError(f"{key} must be an integer between 32 and 16000")
        limits[key] = value
    routing = data.get("routing", {})
    if not isinstance(routing, dict) or any(
        type(k) is not str or type(v) is not str for k, v in routing.items()
    ):
        raise ValueError("routing must map Ares roles to model references")
    return TokenPolicy(
        **fields, budgets=TokenBudgets(**limits), routing={**policy.routing, **routing}
    )


def load_token_policy(root):
    local = root.resolve() / ".ares" / "config.yaml"
    path = token_config_path()
    base = _merge(TokenPolicy(), _read(path))
    if local.resolve().is_relative_to(root.resolve()):
        return replace(_merge(base, _read(local)), configured=path.is_file() or local.is_file())
    return replace(base, configured=path.is_file())


def effective_policy(root, state=None, size="small"):
    policy = load_token_policy(root)
    mode = (state or {}).get("token_optimization", policy.optimization)
    if mode == "off" or mode == "auto" and size != "small":
        return replace(policy, optimization=mode, trim_level=False, epoch_compact=False,
                       savings_profile="standard", voice=False, resume_mode="full")
    return replace(policy, optimization=mode)


def save_optimization(root, mode):
    from .storage import atomic_text

    if mode not in {"on", "off", "auto"}:
        raise ValueError("Use /token optimize on, off or auto")
    path = root.resolve() / ".ares" / "config.yaml"
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Token configuration must stay in the workspace")
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=2):
        data = _read(path)
        data["optimization"] = mode
        atomic_text(path, yaml.safe_dump(data, sort_keys=False))


def apply_routing(config, policy):
    approved_models = {m.ref for m in config.models if m.connection in config.project_providers()}
    roles = {
        k: v
        for k, v in policy.routing.items()
        if k in {"ARCHITECT", "SPECIALIST", "BUILDER", "REVIEWER", "REPAIR", "ASSISTANT"}
        and v in approved_models
    }
    base = policy.routing.get("base_model")
    return replace(
        config,
        roles={**config.roles, **roles},
        base_model=base if base in approved_models else config.base_model,
    )


def save_project_stats(root, stats):
    from .storage import atomic_text

    path = token_config_path()
    if not path.exists():
        return
    ledger = path.with_name("stats.yaml")
    with FileLock(str(ledger) + ".lock", timeout=2):
        data = _read(ledger)
        data[str(root.resolve())] = stats
        atomic_text(ledger, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
