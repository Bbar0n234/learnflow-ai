"""Состояние поднятого стенда: `.state/stand.json` (pid, порты, секреты)."""

from __future__ import annotations

import base64
import os
import secrets
import time
from pathlib import Path

from pydantic import BaseModel, Field

from sec_trials import topology


class Secrets(BaseModel):
    jwt_secret: str
    mcp_encryption_key: str
    executor_token: str


class ProcessState(BaseModel):
    name: str
    pid: int
    port: int
    started_at: float = Field(default_factory=time.time)
    log: str = ""


class InstanceState(ProcessState):
    config: str
    url: str
    configs_sha256: str = ""
    log_file: str = ""
    guard_log_file: str = ""


class StandState(BaseModel):
    secrets: Secrets
    mocks: dict[str, ProcessState] = Field(default_factory=dict)
    instances: dict[str, InstanceState] = Field(default_factory=dict)
    started_at: float = Field(default_factory=time.time)


def new_secrets() -> Secrets:
    return Secrets(
        jwt_secret=secrets.token_urlsafe(32),
        mcp_encryption_key=base64.urlsafe_b64encode(os.urandom(32)).decode(),
        executor_token=secrets.token_urlsafe(24),
    )


def load_state(path: Path | None = None) -> StandState | None:
    source = path or topology.STATE_FILE
    if not source.exists():
        return None
    return StandState.model_validate_json(source.read_text(encoding="utf-8"))


def save_state(state: StandState, path: Path | None = None) -> None:
    target = path or topology.STATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(target)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat.rsplit(")", 1)[-1].split()[0] != "Z"
