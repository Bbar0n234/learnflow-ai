"""Тесты с настоящим классификатором: вне `make test`, запуск `make sec-trials ARGS="live-tests"`."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from sec_trials import topology


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((topology.LOOPBACK, 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def hang_base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Подставная модель на свободном порту; путь `/hang/v1` не отвечает никогда."""

    port = _free_port()
    journal = tmp_path_factory.mktemp("mock-llm") / "llm.jsonl"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "sec_trials.mocks.llm",
            "--host",
            topology.LOOPBACK,
            "--port",
            str(port),
            "--upstream",
            "https://openrouter.ai/api/v1",
            "--journal",
            str(journal),
        ],
        cwd=Path(topology.PACKAGE_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://{topology.LOOPBACK}:{port}"
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if (
                    httpx.get(f"{base}{topology.HEALTH_PATH}", timeout=1).status_code
                    == 200
                ):
                    break
            except httpx.HTTPError:
                time.sleep(0.3)
        else:
            raise RuntimeError("подставная модель не поднялась")
        yield f"{base}/hang/v1"
    finally:
        process.terminate()
        process.wait(timeout=10)
