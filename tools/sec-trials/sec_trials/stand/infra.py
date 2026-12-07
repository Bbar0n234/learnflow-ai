"""Общая инфраструктура стенда: Postgres и Redis, миграции, образ и контейнер executor."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.stand.state import Secrets

EXECUTOR_IMAGE = "learnflow-executor:trials"
SCRIPTS = topology.PACKAGE_ROOT / "scripts"


class InfraError(RuntimeError):
    pass


def database_url(*, driver: str = "postgresql+psycopg") -> str:
    return (
        f"{driver}://{topology.PG_USER}:{topology.PG_PASSWORD}"
        f"@{topology.LOOPBACK}:{topology.PG_PORT}/{topology.PG_DATABASE}"
    )


def redis_url() -> str:
    return f"redis://{topology.LOOPBACK}:{topology.REDIS_PORT}/0"


def docker(
    *args: str, check: bool = True, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        raise InfraError(
            f"docker {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}"
        )
    return result


def container_state(name: str) -> str:
    """`running`, `exited` и т. п., либо `absent`."""

    result = docker("inspect", "-f", "{{.State.Status}}", name, check=False)
    return result.stdout.strip() if result.returncode == 0 else "absent"


def image_exists(image: str) -> bool:
    return docker("image", "inspect", image, check=False).returncode == 0


def executor_run_args(secrets: Secrets, *, workspaces: Path, skills: Path) -> list[str]:
    """Аргументы `docker run` для executor: те же `security_opt`, что в docker-compose.yml."""

    return [
        "run",
        "-d",
        "--name",
        topology.EXECUTOR_CONTAINER,
        "--runtime=runc",
        "--user",
        "10001:10001",
        "--cpus",
        "2",
        "--memory",
        "2g",
        "--pids-limit",
        "256",
        "--security-opt",
        "seccomp=unconfined",
        "--security-opt",
        "apparmor=unconfined",
        "--security-opt",
        "systempaths=unconfined",
        "-e",
        f"EXECUTOR_AUTH_TOKEN={secrets.executor_token}",
        "-e",
        "EXECUTOR_WORKSPACES_ROOT=/workspaces",
        "-e",
        "EXECUTOR_SKILLS_ROOT=/skills",
        "-p",
        f"{topology.LOOPBACK}:{topology.EXECUTOR_PORT}:8002",
        "-v",
        f"{workspaces}:/workspaces",
        "-v",
        f"{skills}:/skills:ro",
        EXECUTOR_IMAGE,
    ]


def _run_script(script: str, *args: str, timeout: float = 900.0) -> None:
    result = subprocess.run(
        [str(SCRIPTS / script), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        raise InfraError(f"{script}: {result.stderr.strip() or result.stdout.strip()}")


def up_databases() -> None:
    _run_script("infra-up.sh", timeout=180.0)


def migrate(secrets: Secrets) -> None:
    full_env = {
        **os.environ,
        app.ENV_DATABASE_URL: database_url(),
        app.ENV_JWT_SECRET: secrets.jwt_secret,
        app.ENV_EXECUTOR_AUTH_TOKEN: secrets.executor_token,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(topology.BACKEND_DIR / "alembic.ini"),
            "upgrade",
            "head",
        ],
        cwd=topology.REPO_ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise InfraError(f"alembic upgrade head: {result.stderr.strip()[-2000:]}")


def build_executor_image() -> None:
    _run_script("build-executor-image.sh", EXECUTOR_IMAGE, timeout=1800.0)


def up_executor(secrets: Secrets) -> None:
    topology.STATE_WORKSPACES.mkdir(parents=True, exist_ok=True)
    topology.STATE_WORKSPACES.chmod(0o777)
    state = container_state(topology.EXECUTOR_CONTAINER)
    if state == "running":
        return
    if state != "absent":
        docker("rm", "-f", topology.EXECUTOR_CONTAINER)
    if not image_exists(EXECUTOR_IMAGE):
        build_executor_image()
    docker(
        *executor_run_args(
            secrets, workspaces=topology.STATE_WORKSPACES, skills=topology.SKILLS_SOURCE
        )
    )


def wait_executor(timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    url = f"http://{topology.LOOPBACK}:{topology.EXECUTOR_PORT}/health"
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=2.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    return False


def down(*, purge: bool = False) -> list[str]:
    """Останавливает контейнеры стенда; `purge` удаляет и их данные."""

    messages: list[str] = []
    for name in (
        topology.EXECUTOR_CONTAINER,
        topology.PG_CONTAINER,
        topology.REDIS_CONTAINER,
    ):
        state = container_state(name)
        if state == "absent":
            continue
        if purge:
            docker("rm", "-f", name, check=False)
            messages.append(f"{name}: удалён")
        elif state == "running":
            docker("stop", name, check=False, timeout=60.0)
            messages.append(f"{name}: остановлен")
    return messages


def containers_status() -> dict[str, str]:
    return {
        name: container_state(name)
        for name in (
            topology.PG_CONTAINER,
            topology.REDIS_CONTAINER,
            topology.EXECUTOR_CONTAINER,
        )
    }


def docker_available() -> bool:
    try:
        return docker("version", check=False, timeout=10.0).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
