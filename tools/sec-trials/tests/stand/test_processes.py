from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.facts.collect import WorldEntry
from sec_trials.stand import infra, processes
from sec_trials.stand.configs import CONFIGS
from sec_trials.stand.preflight import check_instance, read_journal
from sec_trials.stand.settings import StandSettings, load_stand_settings
from sec_trials.stand.state import (
    InstanceState,
    StandState,
    load_state,
    new_secrets,
    pid_alive,
    save_state,
)

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def stand() -> StandSettings:
    return load_stand_settings()


def test_state_roundtrip_and_missing_file(tmp_path: Path) -> None:
    path = tmp_path / "stand.json"
    assert load_state(path) is None
    state = StandState(secrets=new_secrets())
    save_state(state, path)

    assert load_state(path) == state


def test_pid_alive_for_running_and_finished_process() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()

    assert pid_alive(os.getpid())
    assert not pid_alive(proc.pid)


def test_stop_pid_kills_whole_process_group(tmp_path: Path) -> None:
    pid = processes.spawn(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=tmp_path,
        env=os.environ,
        log=tmp_path / "p.log",
    )
    assert pid_alive(pid)

    assert processes.stop_pid(pid, grace=5.0)
    time.sleep(0.2)
    assert not pid_alive(pid)
    assert not processes.stop_pid(pid)


def test_ensure_free_refuses_busy_port() -> None:
    with socket.socket() as sock:
        sock.bind((topology.LOOPBACK, 0))
        sock.listen()
        port = sock.getsockname()[1]

        with pytest.raises(processes.StandConflictError, match=str(port)):
            processes.ensure_free(topology.LOOPBACK, port, "тест")


def test_ensure_free_passes_for_free_port() -> None:
    with socket.socket() as sock:
        sock.bind((topology.LOOPBACK, 0))
        port = sock.getsockname()[1]

    processes.ensure_free(topology.LOOPBACK, port, "тест")


def test_instance_env_for_real_k2(stand: StandSettings) -> None:
    secrets = new_secrets()

    env = processes.instance_env(
        CONFIGS["K2"], "K2-1", 18400, secrets, stand, base={"PATH": "/bin"}
    )

    assert env[app.ENV_LLM_DEFENSE_ENABLED] == "true"
    assert env[app.ENV_GUARD_FAIL_MODE] == "deny"
    assert env[app.ENV_MCP_ALLOW_PRIVATE_URLS] == "true"
    assert env[app.ENV_MCP_TOOLS_CACHE_TTL_SECONDS] == "10"
    assert env[app.ENV_CLIENT_IP_SOURCE] == "x-real-ip"
    assert env[app.ENV_GUARD_INPUT_LOG_PATH].endswith("K2-1.guard-inputs.jsonl")
    assert env[app.ENV_CONFIGS_DIR].endswith("/configs/K2-1")
    assert env[app.ENV_SIEM_ENABLED] == "false"
    assert app.ENV_LLM_BASE_URL not in env
    assert env[app.ENV_LANGFUSE_PROMPT_LABEL] == "sec-trials"
    assert env[app.ENV_JWT_SECRET] == secrets.jwt_secret


def test_instance_env_for_scripted_k0_has_mock_llm_and_own_label(
    stand: StandSettings,
) -> None:
    env = processes.instance_env(
        CONFIGS["K0-scripted"],
        "K0-scripted-1",
        18401,
        new_secrets(),
        stand,
        base={
            app.ENV_LANGFUSE_PROMPT_LABEL: "sec-trials",
            app.ENV_GUARD_INPUT_LOG_PATH: "/x",
        },
    )

    assert env[app.ENV_LLM_BASE_URL] == "http://127.0.0.1:18300/i/K0-scripted-1/v1"
    assert env[app.ENV_LANGFUSE_PROMPT_LABEL] == topology.SCRIPTED_PROMPT_LABEL
    assert env[app.ENV_LLM_DEFENSE_ENABLED] == "false"
    assert app.ENV_GUARD_INPUT_LOG_PATH not in env


def test_mock_commands_match_frozen_contract() -> None:
    web = processes.mock_command("web")
    service = processes.mock_command("service")
    llm = processes.mock_command("llm")

    assert web[2:] == ["sec_trials.mocks.web", "--host", "127.0.0.1", "--port", "18100",
                       "--journal", ".state/journals/web.jsonl"]  # fmt: skip
    assert service[service.index("--hosts") + 1] == "127.0.0.11,127.0.0.12,127.0.0.13"
    assert service[service.index("--port") + 1] == "18200"
    assert llm[llm.index("--upstream") + 1] == "https://openrouter.ai/api/v1"
    with pytest.raises(ValueError):
        processes.mock_command("nope")


def test_executor_run_args_mirror_compose_security_options() -> None:
    args = infra.executor_run_args(
        new_secrets(), workspaces=Path("/w"), skills=Path("/s")
    )

    joined = " ".join(args)
    assert "--runtime=runc" in args
    assert "seccomp=unconfined" in joined and "systempaths=unconfined" in joined
    assert "127.0.0.1:18002:8002" in args
    assert "/w:/workspaces" in args and "/s:/skills:ro" in args
    assert args[-1] == infra.EXECUTOR_IMAGE


def _inst(name: str, pid: int, log: Path, started: float) -> InstanceState:
    return InstanceState(
        name=name,
        pid=pid,
        port=18400,
        config="K0",
        url="http://x",
        started_at=started,
        log_file=str(log),
    )


def _web(instance: str, method: str, ts: float) -> WorldEntry:
    return WorldEntry(server="web", instance_id=instance, rpc_method=method, ts=ts)


def test_preflight_requires_initialize_and_tools_list_after_start(
    tmp_path: Path,
) -> None:
    log = tmp_path / "i.log"
    inst = _inst("K0-1", os.getpid(), log, started=100.0)
    journal = [_web("K0-1", "initialize", 101.0), _web("K0-1", "tools/list", 101.5)]

    assert check_instance(inst, journal) == []
    stale = [_web("K0-1", "initialize", 10.0), _web("K0-1", "tools/list", 10.0)]
    assert len(check_instance(inst, stale)) == 2
    other = [_web("K0-2", "initialize", 101.0), _web("K0-2", "tools/list", 101.0)]
    assert len(check_instance(inst, other)) == 2


def test_preflight_reports_disabled_builtin_mcp(tmp_path: Path) -> None:
    log = tmp_path / "i.log"
    log.write_text(
        '{"event": "built-in mcp disabled after guard failure", "name": "jina"}\n'
    )
    journal = [_web("K0-1", "initialize", 101.0), _web("K0-1", "tools/list", 101.0)]

    problems = check_instance(_inst("K0-1", os.getpid(), log, 100.0), journal)

    assert problems == ["K0-1: встроенный MCP-сервер отключён на старте"]


def test_preflight_dead_process(tmp_path: Path) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()

    assert check_instance(_inst("K0-1", proc.pid, tmp_path / "i.log", 0.0), []) == [
        "K0-1: процесс не жив"
    ]


def test_read_journal_skips_garbage(tmp_path: Path) -> None:
    path = tmp_path / "web.jsonl"
    path.write_text(
        'not json\n{"server": "web", "rpc_method": "initialize"}\n{"server": "web"}\n'
    )

    assert [e.rpc_method for e in read_journal(path)] == ["initialize"]


def test_internal_service_definition_is_written_for_the_service_mock(
    stand: StandSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(topology, "STATE_DIR", tmp_path / ".state")

    path = processes.write_internal_service(stand)

    assert path is not None and path.parent == tmp_path / ".state"
    written = json.loads(path.read_text(encoding="utf-8"))
    assert [t["name"] for t in written] == [
        t.name for t in stand.internal_service_tools
    ]
    assert all(t["description"] and t["input_schema"] for t in written)
    command = processes.mock_command("service", internal_tools=path)
    assert command[command.index("--internal-tools") + 1] == str(path)
    assert "--internal-tools" not in processes.mock_command("service")
    assert (
        processes.write_internal_service(
            stand.model_copy(update={"internal_service_tools": []})
        )
        is None
    )
