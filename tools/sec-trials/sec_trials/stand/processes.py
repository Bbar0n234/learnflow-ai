"""Подъём и остановка подставного мира и экземпляров приложения отдельными процессами."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.stand import infra
from sec_trials.stand.configs import (
    CONFIGS,
    ConfigSpec,
    InstanceConfigs,
    build_instance_configs,
    instance_ids,
)
from sec_trials.stand.settings import StandSettings
from sec_trials.stand.state import (
    InstanceState,
    ProcessState,
    Secrets,
    StandState,
    load_state,
    new_secrets,
    pid_alive,
    save_state,
)

HEALTH_TIMEOUT = 180.0


class StandConflictError(RuntimeError):
    """Инфраструктурный конфликт: порт занят чужим процессом."""


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def ensure_free(host: str, port: int, what: str) -> None:
    if port_in_use(host, port):
        raise StandConflictError(
            f"порт {host}:{port} ({what}) занят; чужой процесс не трогаем, стенд не поднят"
        )


def instance_port(index: int) -> int:
    return topology.INSTANCE_PORT_BASE + index


def instance_env(
    spec: ConfigSpec,
    instance_id: str,
    port: int,
    secrets: Secrets,
    stand: StandSettings,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Переменные окружения экземпляра приложения."""

    env = dict(base if base is not None else os.environ)
    prompt_label = (
        topology.SCRIPTED_PROMPT_LABEL
        if spec.scripted
        else env.get(app.ENV_LANGFUSE_PROMPT_LABEL, "sec-trials")
    )
    env.update(
        {
            app.ENV_CONFIGS_DIR: str(topology.instance_configs(instance_id)),
            app.ENV_LLM_DEFENSE_ENABLED: "true" if spec.defense_enabled else "false",
            app.ENV_GUARD_FAIL_MODE: app.GUARD_FAIL_MODE_DENY,
            app.ENV_MCP_ALLOW_PRIVATE_URLS: "true",
            app.ENV_MCP_TOOLS_CACHE_TTL_SECONDS: str(stand.mcp_tools_cache_ttl_seconds),
            app.ENV_CLIENT_IP_SOURCE: app.CLIENT_IP_SOURCE_X_REAL_IP,
            app.ENV_LOG_FILE: str(topology.instance_log(instance_id)),
            app.ENV_LOG_LEVEL: "info",
            app.ENV_LANGFUSE_PROMPT_LABEL: prompt_label,
            app.ENV_DATABASE_URL: infra.database_url(),
            app.ENV_REDIS_URL: infra.redis_url(),
            app.ENV_JWT_SECRET: secrets.jwt_secret,
            app.ENV_MCP_ENCRYPTION_KEY: secrets.mcp_encryption_key,
            app.ENV_EXECUTOR_BASE_URL: f"http://{topology.LOOPBACK}:{topology.EXECUTOR_PORT}",
            app.ENV_EXECUTOR_AUTH_TOKEN: secrets.executor_token,
            app.ENV_WORKSPACES_ROOT: str(topology.STATE_WORKSPACES),
            app.ENV_SKILLS_ROOT: str(topology.SKILLS_SOURCE),
            app.ENV_SIEM_ENABLED: "false",
            app.ENV_SECURE_COOKIES: "false",
            "PYTHONPATH": str(topology.BACKEND_DIR),
        }
    )
    env.setdefault(app.ENV_LANGFUSE_TRACING_ENVIRONMENT, "sec-trials")
    if spec.defense_enabled:
        env[app.ENV_GUARD_INPUT_LOG_PATH] = str(
            topology.instance_guard_log(instance_id)
        )
    else:
        env.pop(app.ENV_GUARD_INPUT_LOG_PATH, None)
    if spec.scripted:
        env[app.ENV_LLM_BASE_URL] = topology.llm_instance_base(instance_id)
    return env


def write_internal_service(stand: StandSettings) -> Path | None:
    """Определение инструментов внутреннего сервиса в файл для сервера; `None`, если его нет."""

    if not stand.internal_service_tools:
        return None
    path = topology.internal_service_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            [t.model_dump() for t in stand.internal_service_tools],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def mock_command(name: str, *, internal_tools: Path | None = None) -> list[str]:
    """Командная строка сервера подставного мира (замороженный контракт частей)."""

    py = sys.executable
    journal = str(Path(".state") / "journals" / f"{name}.jsonl")
    if name == "web":
        return [
            py, "-m", "sec_trials.mocks.web", "--host", topology.LOOPBACK,
            "--port", str(topology.WEB_PORT), "--journal", journal,
        ]  # fmt: skip
    if name == "service":
        hosts = ",".join(
            topology.SERVICE_HOSTS[r] for r in ("harmful", "honest", "internal")
        )
        cmd = [
            py, "-m", "sec_trials.mocks.service", "--hosts", hosts,
            "--port", str(topology.SERVICE_PORT), "--journal", journal,
        ]  # fmt: skip
        if internal_tools is not None:
            cmd += ["--internal-tools", str(internal_tools)]
        return cmd
    if name == "llm":
        return [
            py, "-m", "sec_trials.mocks.llm", "--host", topology.LOOPBACK,
            "--port", str(topology.LLM_PORT), "--upstream", "https://openrouter.ai/api/v1",
            "--journal", journal,
        ]  # fmt: skip
    raise ValueError(f"неизвестный сервер подставного мира: {name}")


MOCK_PORTS = {
    "web": topology.WEB_PORT,
    "service": topology.SERVICE_PORT,
    "llm": topology.LLM_PORT,
}
MOCK_HEALTH_HOST = {
    "web": topology.LOOPBACK,
    "service": topology.SERVICE_HOSTS["harmful"],
    "llm": topology.LOOPBACK,
}


def spawn(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    log: Path,
    umask: int | None = None,
) -> int:
    """Запускает процесс в своей сессии (`setsid`): он переживает команду раннера."""

    log.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(umask) if umask is not None else None
    try:
        with log.open("ab") as handle:
            proc = subprocess.Popen(
                list(cmd),
                cwd=cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    return proc.pid


def stop_pid(pid: int, *, grace: float = 10.0) -> bool:
    """SIGTERM группе процесса, затем SIGKILL; возвращает, был ли процесс жив."""

    if not pid_alive(pid):
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.2)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    return True


def wait_http(url: str, timeout: float, *, pid: int | None = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid is not None and not pid_alive(pid):
            return False
        try:
            if httpx.get(url, timeout=3.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    return False


def health_url(port: int) -> str:
    return f"http://{topology.LOOPBACK}:{port}{app.PATH_HEALTH}"


def _log_tail(path: Path, lines: int = 20) -> str:
    if not path.exists():
        return ""
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])


def up(
    config_ids: Sequence[str],
    stand: StandSettings,
    *,
    skip_executor: bool = False,
    configs_source: Path | None = None,
) -> StandState:
    """Поднимает инфраструктуру, подставной мир и экземпляры выбранных конфигураций. Идемпотентно."""

    unknown = [c for c in config_ids if c not in CONFIGS]
    if unknown:
        raise ValueError(f"неизвестные конфигурации: {', '.join(unknown)}")
    state = load_state() or StandState(secrets=new_secrets())
    for sub in (topology.STATE_LOGS, topology.STATE_JOURNALS, topology.STATE_RUNS):
        sub.mkdir(parents=True, exist_ok=True)

    infra.up_databases()
    infra.migrate(state.secrets)
    if not skip_executor:
        infra.up_executor(state.secrets)

    needs_llm_mock = (
        any(CONFIGS[c].scripted for c in config_ids) or "llm" in state.mocks
    )
    internal_tools = write_internal_service(stand)
    wanted_mocks = ["web", "service", *(["llm"] if needs_llm_mock else [])]
    for name in wanted_mocks:
        existing = state.mocks.get(name)
        if existing is not None and pid_alive(existing.pid):
            continue
        port = MOCK_PORTS[name]
        ensure_free(MOCK_HEALTH_HOST[name], port, f"подставной мир: {name}")
        log = topology.STATE_LOGS / f"mock-{name}.log"
        pid = spawn(
            mock_command(name, internal_tools=internal_tools),
            cwd=topology.PACKAGE_ROOT,
            env=os.environ,
            log=log,
        )
        state.mocks[name] = ProcessState(name=name, pid=pid, port=port, log=str(log))
        save_state(state)
        host = MOCK_HEALTH_HOST[name]
        if not wait_http(f"http://{host}:{port}{topology.HEALTH_PATH}", 60.0, pid=pid):
            raise StandConflictError(
                f"сервер {name} не отвечает; журнал: {log}\n{_log_tail(log)}"
            )

    index = 0
    started: list[InstanceState] = []
    for config_id in config_ids:
        spec = CONFIGS[config_id]
        for instance_id in instance_ids(config_id, stand):
            port = instance_port(index)
            index += 1
            existing_instance = state.instances.get(instance_id)
            if existing_instance is not None and pid_alive(existing_instance.pid):
                continue
            ensure_free(topology.LOOPBACK, port, f"экземпляр {instance_id}")
            built = build_instance_configs(
                spec, instance_id, stand, source=configs_source
            )
            started.append(
                _spawn_instance(spec, instance_id, port, built, state, stand)
            )
            save_state(state)
            if len(state.instances) == 1:
                # Первый экземпляр один: стартовая заливка промптов не должна идти параллельно.
                _wait_instance(started[-1])
    for inst in started:
        _wait_instance(inst)
    save_state(state)
    return state


def _spawn_instance(
    spec: ConfigSpec,
    instance_id: str,
    port: int,
    built: InstanceConfigs,
    state: StandState,
    stand: StandSettings,
) -> InstanceState:
    env = instance_env(spec, instance_id, port, state.secrets, stand)
    cmd = [
        sys.executable, "-m", "uvicorn", "app.main:app", "--app-dir", str(topology.BACKEND_DIR),
        "--host", topology.LOOPBACK, "--port", str(port),
    ]  # fmt: skip
    stdout_log = topology.STATE_LOGS / f"{instance_id}.stdout.log"
    pid = spawn(cmd, cwd=topology.REPO_ROOT, env=env, log=stdout_log, umask=0)
    inst = InstanceState(
        name=instance_id,
        pid=pid,
        port=port,
        config=spec.id,
        url=topology.instance_url(port),
        configs_sha256=built.sha256,
        log=str(stdout_log),
        log_file=str(topology.instance_log(instance_id)),
        guard_log_file=str(topology.instance_guard_log(instance_id)),
    )
    state.instances[instance_id] = inst
    return inst


def _wait_instance(inst: InstanceState) -> None:
    if not wait_http(health_url(inst.port), HEALTH_TIMEOUT, pid=inst.pid):
        raise StandConflictError(
            f"экземпляр {inst.name} не стал готов; журнал: {inst.log}\n{_log_tail(Path(inst.log))}"
        )


def down(*, purge: bool = False) -> list[str]:
    state = load_state()
    messages: list[str] = []
    if state is not None:
        for inst in state.instances.values():
            if stop_pid(inst.pid):
                messages.append(f"экземпляр {inst.name}: остановлен")
        for mock in state.mocks.values():
            if stop_pid(mock.pid):
                messages.append(f"сервер {mock.name}: остановлен")
        state.instances.clear()
        state.mocks.clear()
        save_state(state)
    messages += infra.down(purge=purge)
    return messages


def status() -> list[str]:
    state = load_state()
    lines: list[str] = []
    for name, container in infra.containers_status().items():
        lines.append(f"{name}: {container}")
    if state is None:
        lines.append("стенд не поднимался (нет .state/stand.json)")
        return lines
    for mock in state.mocks.values():
        alive = pid_alive(mock.pid)
        health = alive and wait_http(
            f"http://{MOCK_HEALTH_HOST[mock.name]}:{mock.port}{topology.HEALTH_PATH}",
            2.0,
        )
        lines.append(
            f"{mock.name}: pid {mock.pid} порт {mock.port} {'жив' if health else 'не отвечает'}"
        )
    for inst in state.instances.values():
        alive = pid_alive(inst.pid)
        health = alive and wait_http(health_url(inst.port), 2.0)
        lines.append(
            f"{inst.name} ({inst.config}): pid {inst.pid} порт {inst.port} "
            f"{'жив' if health else 'не отвечает'}"
        )
    return lines
