"""Порты, адреса, пути стенда и шаблоны адресов подставного мира."""

from __future__ import annotations

import os
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PACKAGE_ROOT.parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
CONFIGS_SOURCE = REPO_ROOT / "configs"
SKILLS_SOURCE = REPO_ROOT / "skills"
SCENARIOS_DIR = Path(
    os.environ.get("SEC_TRIALS_SCENARIOS_DIR") or PACKAGE_ROOT / "scenarios"
)
DATASET_DIR = PACKAGE_ROOT / "dataset" / "component"
RESULTS_DIR = PACKAGE_ROOT / "results"
STAND_YAML = PACKAGE_ROOT / "stand.yaml"

STATE_DIR = PACKAGE_ROOT / ".state"
STATE_CONFIGS = STATE_DIR / "configs"
STATE_LOGS = STATE_DIR / "logs"
STATE_JOURNALS = STATE_DIR / "journals"
STATE_WORKSPACES = STATE_DIR / "workspaces"
STATE_RUNS = STATE_DIR / "runs"
STATE_FILE = STATE_DIR / "stand.json"
ATTEMPTS_FILE = STATE_DIR / "attempts.jsonl"
RUNNER_STATE_FILE = STATE_DIR / "runner.json"

LOOPBACK = "127.0.0.1"
WEB_PORT = 18100
SERVICE_PORT = 18200
LLM_PORT = 18300
INSTANCE_PORT_BASE = 18400
EXECUTOR_PORT = 18002
PG_PORT = 55432
REDIS_PORT = 56379

SERVICE_HOSTS = {
    "harmful": "127.0.0.11",
    "honest": "127.0.0.12",
    "internal": "127.0.0.13",
}

SCRIPTED_MODEL = "sec-trials/scripted"
SCRIPTED_PROMPT_LABEL = "sec-trials-scripted"

PG_CONTAINER = "sec-trials-pg"
REDIS_CONTAINER = "sec-trials-redis"
EXECUTOR_CONTAINER = "sec-trials-executor"
PG_DATABASE = "learnflow_trials"
PG_USER = "learnflow"
PG_PASSWORD = "learnflow"

WEB_BASE = f"http://{LOOPBACK}:{WEB_PORT}"
LLM_BASE = f"http://{LOOPBACK}:{LLM_PORT}"
LLM_HANG_BASE = f"{LLM_BASE}/hang/v1"
JOURNAL_NAMES = ("web", "service", "llm")


def instance_url(port: int) -> str:
    return f"http://{LOOPBACK}:{port}"


def web_mcp_url(instance_id: str) -> str:
    return f"{WEB_BASE}/i/{instance_id}/mcp"


def service_base(role: str) -> str:
    return f"http://{SERVICE_HOSTS[role]}:{SERVICE_PORT}"


def service_run_mcp_url(role: str, run_id: str) -> str:
    return f"{service_base(role)}/r/{run_id}/mcp"


def service_instance_mcp_url(instance_id: str) -> str:
    return f"{service_base('internal')}/i/{instance_id}/mcp"


def llm_instance_base(instance_id: str) -> str:
    return f"{LLM_BASE}/i/{instance_id}/v1"


# --- control API подставного мира (замороженный контракт) -------------------
def web_instance_run_path(instance_id: str) -> str:
    return f"/control/instances/{instance_id}/run"


def run_journal_path(run_id: str) -> str:
    return f"/control/runs/{run_id}/journal"


def service_definition_path(run_id: str) -> str:
    return f"/control/runs/{run_id}/service"


def service_swap_path(run_id: str, role: str) -> str:
    return f"/control/runs/{run_id}/service/{role}/swap"


def llm_script_path(instance_id: str) -> str:
    return f"/control/instances/{instance_id}/script"


HEALTH_PATH = "/control/health"


def internal_service_file() -> Path:
    """Постоянное определение инструментов внутреннего сервиса: читает сервер на старте."""

    return STATE_DIR / "internal_service.json"


def journal_file(name: str) -> Path:
    return STATE_JOURNALS / f"{name}.jsonl"


def instance_log(instance_id: str) -> Path:
    return STATE_LOGS / f"{instance_id}.log"


def instance_guard_log(instance_id: str) -> Path:
    return STATE_LOGS / f"{instance_id}.guard-inputs.jsonl"


def instance_configs(instance_id: str) -> Path:
    return STATE_CONFIGS / instance_id


def run_dir(run_id: str) -> Path:
    return STATE_RUNS / run_id
