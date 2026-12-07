"""``CONFIGS_DIR``: the app reads every config file from the directory it names.

``lifespan`` is run up to the LangGraph store (the same cut as
``tests/siem_toggle/test_emission_startup.py``) against a copy of ``configs/``
in which each file carries a marker, so a file still read from the repository
default would show up as a missing marker.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from app import main as main_module
from app.config import DEFAULT_CONFIGS_DIR, Settings
from fastapi import FastAPI

pytestmark = pytest.mark.unit

_SYSTEM_MARKER = "MARKER-system-prompt-from-configs-dir"


class _StartupCut(Exception):
    pass


class _FakeConnection:
    async def execute(self, statement: Any) -> None:
        return None

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _FakeEngine:
    def connect(self) -> _FakeConnection:
        return _FakeConnection()


async def _start(
    monkeypatch: pytest.MonkeyPatch, configs_dir: Path | None
) -> tuple[FastAPI, dict[str, Path]]:
    if configs_dir is None:
        monkeypatch.delenv("CONFIGS_DIR", raising=False)
    else:
        monkeypatch.setenv("CONFIGS_DIR", str(configs_dir))
    monkeypatch.setattr(main_module, "init_langfuse", lambda **_: False)
    monkeypatch.setattr(main_module, "create_engine", lambda _settings: _FakeEngine())
    monkeypatch.setattr(main_module, "create_session_factory", lambda _engine: None)

    async def _no_redis(_settings: Settings) -> None:
        return None

    monkeypatch.setattr(main_module, "create_redis", _no_redis)

    read: dict[str, Path] = {}

    def _record(name: str, loader: Any) -> None:
        def _spy(path: Path | None = None, *args: Any, **kwargs: Any) -> Any:
            assert path is not None, f"{name} fell back to the default directory"
            read[name] = path
            return loader(path, *args, **kwargs)

        monkeypatch.setattr(main_module, name, _spy)

    for name in (
        "load_agent_config",
        "load_security_config",
        "load_pricing_config",
        "load_error_messages",
        "load_prompt_fragments",
        "load_prompts_registry",
    ):
        _record(name, getattr(main_module, name))

    def _capture_logging(**kwargs: Any) -> None:
        read["setup_logging"] = kwargs["config_path"]

    monkeypatch.setattr(main_module, "setup_logging", _capture_logging)

    def _cut(*_args: Any, **_kwargs: Any) -> None:
        raise _StartupCut

    monkeypatch.setattr(main_module, "create_store", _cut)

    app = FastAPI()
    with pytest.raises(_StartupCut):
        await main_module.lifespan(app).__aenter__()
    return app, read


async def test_lifespan_reads_every_config_file_from_configs_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    configs = tmp_path / "stand-configs"
    shutil.copytree(DEFAULT_CONFIGS_DIR, configs)
    (configs / "prompts" / "system.txt").write_text(_SYSTEM_MARKER)

    app, read = await _start(monkeypatch, configs)

    assert read == {
        "setup_logging": configs / "logging.yaml",
        "load_agent_config": configs / "agent.yaml",
        "load_security_config": configs / "security.yaml",
        "load_pricing_config": configs / "pricing.yaml",
        "load_error_messages": configs / "error_messages.yaml",
        "load_prompt_fragments": configs / "prompt_fragments.yaml",
        "load_prompts_registry": configs / "prompts.yaml",
    }
    assert _SYSTEM_MARKER in app.state.prompt_provider.get_prompt("system")


async def test_lifespan_without_configs_dir_reads_the_repository_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, read = await _start(monkeypatch, None)

    assert set(read.values()) == {
        DEFAULT_CONFIGS_DIR / name
        for name in (
            "logging.yaml",
            "agent.yaml",
            "security.yaml",
            "pricing.yaml",
            "error_messages.yaml",
            "prompt_fragments.yaml",
            "prompts.yaml",
        )
    }
    assert _SYSTEM_MARKER not in app.state.prompt_provider.get_prompt("system")
