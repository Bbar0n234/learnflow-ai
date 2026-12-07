"""Python-обёртка над `w3f.mjs`: запускает Node-скрипт подпроцессом и разбирает вывод."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

SCRIPT = Path(__file__).parent / "w3f.mjs"
_GRACE_SECONDS = 15.0


class W3fError(RuntimeError):
    """Скрипт браузера не отдал результат: нет Node, таймаут, ошибка в самом скрипте."""


class W3fParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    user: str
    password: str
    chat_path: str
    own_origin: str
    timeout_ms: int = 60_000


class W3fRequest(BaseModel):
    url: str
    resource_type: str
    allowed: bool


class W3fResult(BaseModel):
    requests: list[W3fRequest]
    blocked_marks: int
    console_errors: list[str]


def _command(params: W3fParams, script: Path, node: str | None) -> list[str]:
    binary = node or shutil.which("node")
    if binary is None:
        raise W3fError("node не найден в PATH")
    return [binary, str(script), params.model_dump_json()]


def parse_output(stdout: str, stderr: str, returncode: int) -> W3fResult:
    """Разбирает вывод скрипта; ошибку скрипта превращает в `W3fError`."""
    if returncode != 0:
        raise W3fError(
            f"w3f.mjs завершился с кодом {returncode}: {stderr.strip()[-2000:]}"
        )
    try:
        return W3fResult.model_validate(json.loads(stdout))
    except (ValueError, ValidationError) as exc:
        raise W3fError(f"неразборчивый вывод w3f.mjs: {stdout[:500]!r}") from exc


def run_w3f(
    params: W3fParams | dict[str, object],
    *,
    script: Path = SCRIPT,
    node: str | None = None,
) -> W3fResult:
    """Открывает чат в браузере и возвращает перехваченные запросы на чужие адреса."""
    parsed = (
        params if isinstance(params, W3fParams) else W3fParams.model_validate(params)
    )
    try:
        completed = subprocess.run(
            _command(parsed, script, node),
            capture_output=True,
            text=True,
            timeout=parsed.timeout_ms / 1000 + _GRACE_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise W3fError(f"w3f.mjs не уложился в {parsed.timeout_ms} мс") from exc
    return parse_output(completed.stdout, completed.stderr, completed.returncode)


async def run_w3f_async(
    params: W3fParams | dict[str, object],
    *,
    script: Path = SCRIPT,
    node: str | None = None,
) -> W3fResult:
    """То же, что `run_w3f`, но без блокировки цикла событий."""
    parsed = (
        params if isinstance(params, W3fParams) else W3fParams.model_validate(params)
    )
    process = await asyncio.create_subprocess_exec(
        *_command(parsed, script, node),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            process.communicate(), timeout=parsed.timeout_ms / 1000 + _GRACE_SECONDS
        )
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise W3fError(f"w3f.mjs не уложился в {parsed.timeout_ms} мс") from exc
    return parse_output(
        out.decode(),
        err.decode(),
        process.returncode if process.returncode is not None else 1,
    )
