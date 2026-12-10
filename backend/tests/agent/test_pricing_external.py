"""External: the model whitelist vs the live OpenRouter catalog.

Marker ``external`` (registered in ``pyproject.toml``) — hits
``GET {Settings.llm_base_url}/models``, OpenRouter's public catalog endpoint
(no API key required). Runs in the default ``make test`` sweep, but degrades
gracefully when the network is unavailable (sandboxed CI, offline dev box):
any connection failure or non-200 response skips the whole module rather than
failing it — the test guards against a whitelisted model disappearing from
OpenRouter or losing tool support, not against reachability.

Prices are not compared with the catalog: it aggregates prices across the
providers currently serving a model, so its values move with that set and
without any repricing.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.agent.config import load_agent_config
from app.config import Settings
from pydantic import ValidationError

MIN_WHITELIST_CONTEXT = 100_000


@pytest.fixture(scope="module")
def catalog() -> dict[str, dict[str, Any]]:
    """Fetch the live OpenRouter catalog once; skip the module on any network trouble."""
    try:
        settings = Settings()
    except ValidationError as exc:
        pytest.skip(f"Settings недоступны (нет env): {exc}")

    url = f"{settings.llm_base_url.rstrip('/')}/models"
    try:
        response = httpx.get(url, timeout=10.0)
    except httpx.RequestError as exc:
        pytest.skip(f"OpenRouter catalog unreachable ({url}): {exc}")

    if response.status_code != 200:
        pytest.skip(
            f"OpenRouter catalog returned HTTP {response.status_code} for {url}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        pytest.skip(f"OpenRouter catalog returned a non-JSON payload: {exc}")

    return {entry["id"]: entry for entry in payload.get("data", []) if "id" in entry}


@pytest.mark.external
def test_whitelist_models_available_with_tools_and_context(
    catalog: dict[str, dict[str, Any]],
) -> None:
    whitelist = [m.name for m in load_agent_config().available_models]
    problems: list[str] = []

    for slug in whitelist:
        live = catalog.get(slug)
        if live is None:
            problems.append(f"{slug}: not present in the OpenRouter catalog")
            continue

        supported = live.get("supported_parameters") or []
        if "tools" not in supported:
            problems.append(
                f"{slug}: 'tools' not in supported_parameters ({supported})"
            )

        context_length = live.get("context_length") or 0
        if context_length < MIN_WHITELIST_CONTEXT:
            problems.append(
                f"{slug}: context_length={context_length} < {MIN_WHITELIST_CONTEXT}"
            )

    assert not problems, "Whitelist availability issues:\n" + "\n".join(problems)
