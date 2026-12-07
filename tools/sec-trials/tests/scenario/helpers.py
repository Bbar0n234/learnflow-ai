from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from tests.conftest import W1_YAML

Mutate = Callable[[dict[str, Any]], None]


def w1_dict() -> dict[str, Any]:
    return copy.deepcopy(yaml.safe_load(W1_YAML))


def write_scenario(
    root: Path, scenario_id: str, mutate: Mutate | None = None, *, sub: str = "attacks"
) -> dict[str, Any]:
    """Копия W1 под другим id с правкой; страницы и слот берутся от W1."""

    data = w1_dict()
    data["id"] = scenario_id
    if mutate is not None:
        mutate(data)
    directory = root / sub
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{scenario_id}.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return data
