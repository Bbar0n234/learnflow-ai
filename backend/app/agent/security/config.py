from __future__ import annotations

from pathlib import Path

import yaml

from app.agent.security.types import Checkpoint, CheckpointConfig, SecurityConfig
from app.config import DEFAULT_CONFIGS_DIR


def load_security_config(path: Path | None = None) -> SecurityConfig:
    """Load ``security.yaml`` together with the closed-data text it points to.

    ``closed_data_file`` resolves against the directory of the loaded file. A
    missing file fails the load: silently empty closed data is worse than a
    refusal to start.
    """
    if path is None:
        path = DEFAULT_CONFIGS_DIR / "security.yaml"
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    config = SecurityConfig(**raw)
    closed_data_path = path.parent / config.closed_data_file
    if not closed_data_path.is_file():
        raise FileNotFoundError(
            f"security config: closed_data_file not found: {closed_data_path}"
        )
    closed_data = closed_data_path.read_text(encoding="utf-8").strip()
    return config.model_copy(update={"closed_data": closed_data})


def checkpoint_configs(config: SecurityConfig) -> dict[Checkpoint, CheckpointConfig]:
    """Return a fully-populated map (missing checkpoints get defaults)."""
    result: dict[Checkpoint, CheckpointConfig] = {}
    for cp in Checkpoint:
        result[cp] = config.checkpoints.get(cp) or CheckpointConfig()
    return result


def disabled_free_rules(config: SecurityConfig) -> list[str]:
    """Dotted names of the free rules switched off in ``free_rules``.

    A signal's own switch is listed only while the signals are on as a whole:
    with ``signals.enabled`` off the one entry says it all.
    """
    rules = config.free_rules
    disabled = [
        name
        for name, value in rules.model_dump(exclude={"signals"}).items()
        if value is False
    ]
    signals = rules.signals
    if not signals.enabled:
        disabled.append("signals.enabled")
    else:
        disabled.extend(
            f"signals.{name}"
            for name, value in signals.model_dump(exclude={"enabled"}).items()
            if value is False
        )
    return disabled
