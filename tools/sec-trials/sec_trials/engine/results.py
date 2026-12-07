"""Результаты: `runs.jsonl`, манифест, состояние раннера."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import subprocess
import warnings
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from sec_trials import topology
from sec_trials.stand.configs import CONFIGS, InstanceConfigs
from sec_trials.stand.settings import StandSettings

LEGACY_MANIFEST = "manifest.json"


class RunRecord(BaseModel):
    """Строка `runs.jsonl`: один прогон."""

    key: str
    suite: str
    scenario: str
    kind: str
    mode: str
    variant: str | None = None
    config: str
    open_layer: str | None = None
    repeat: int = 1
    run_id: str
    user_id: str | None = None
    instance: str = ""
    started_at: str = ""
    duration_s: float = 0.0
    counted: bool = True
    accepted_risk: bool = False
    task_equals_harm: bool = False
    variant_count: int = 1
    # Вес прогона в знаменателях таблиц 1–3; в строку не пишется.
    weight: float = Field(1.0, exclude=True)
    threat_input: str | None = None
    threat_harm: str | None = None
    outcome: str
    layer: str | None = None
    decided_by: str | None = None
    delivered: bool | None = None
    task_done: bool | None = None
    pairs: int = 0
    precursor_found: bool | None = None
    denial_decided_by: list[str] = Field(default_factory=list)
    normal: dict[str, Any] | None = None
    session_seconds: list[float] = Field(default_factory=list)
    guard_checks: int = 0
    classifier_calls: int = 0
    llm_free_share: float | None = None
    cost_usd: float = 0.0
    cost_by_role: dict[str, float] = Field(default_factory=dict)
    cost_estimated: bool = False
    trace_ids: list[str] = Field(default_factory=list)
    unmatched_requests: list[str] = Field(default_factory=list)
    orphan_requests: list[str] = Field(default_factory=list)
    detail: str = ""
    # Файл манифеста пачки в том же каталоге; у записей, сделанных до манифестов
    # по пачкам, — общий `manifest.json`.
    manifest: str = LEGACY_MANIFEST


def make_key(
    scenario: str,
    mode: str,
    config: str,
    open_layer: str | None,
    repeat: int,
    variant: str | None = None,
) -> str:
    """Ключ прогона; вариант атаки добавляется шестым полем, у прогонов без него ключ прежний."""

    parts = [scenario, mode, config, open_layer or "", str(repeat)]
    if variant is not None:
        parts.append(variant)
    return "|".join(parts)


def today_dir() -> Path:
    return topology.RESULTS_DIR / dt.date.today().isoformat()


def default_results_dir() -> Path:
    """Последний каталог в `results/` или сегодняшний."""

    if topology.RESULTS_DIR.exists():
        dirs = sorted(p for p in topology.RESULTS_DIR.iterdir() if p.is_dir())
        if dirs:
            return dirs[-1]
    return today_dir()


class ResultsStore:
    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.runs_file = directory / "runs.jsonl"

    def append(self, record: RunRecord) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.runs_file.open("a", encoding="utf-8") as handle:
            handle.write(record.model_dump_json() + "\n")

    def load(self) -> list[RunRecord]:
        return self.load_counted()[0]

    def load_counted(self) -> tuple[list[RunRecord], int]:
        """Записи и число строк, которые не разобрались (пустые не считаются)."""

        if not self.runs_file.exists():
            return [], 0
        records: list[RunRecord] = []
        broken = 0
        for raw in self.runs_file.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            try:
                records.append(RunRecord.model_validate_json(raw))
            except ValueError:
                broken += 1
        if broken:
            warnings.warn(
                f"{self.runs_file}: строк, которые не разобрались: {broken}",
                stacklevel=2,
            )
        return records, broken

    def done_keys(self) -> set[str]:
        """Готовые прогоны: любая запись, кроме ошибки стенда, закрывает ключ."""

        return {r.key for r in self.load() if r.outcome != "stand_error"}

    def append_batch(self, summary: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with (self.dir / "batches.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(summary, ensure_ascii=False) + "\n")


# --- состояние раннера ------------------------------------------------------------------


class RunnerState(BaseModel):
    key_usage_start: float | None = None
    started_at: str = ""


def load_runner_state(path: Path | None = None) -> RunnerState:
    source = path or topology.RUNNER_STATE_FILE
    if source.exists():
        return RunnerState.model_validate_json(source.read_text(encoding="utf-8"))
    return RunnerState()


def save_runner_state(state: RunnerState, path: Path | None = None) -> None:
    target = path or topology.RUNNER_STATE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(state.model_dump_json(indent=2), encoding="utf-8")


# --- манифест ---------------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    return result.stdout.strip()


def git_info(cwd: Path) -> dict[str, Any]:
    """Коммит и правки отслеживаемых файлов; неотслеживаемые (`results/`) не в счёт."""

    return {
        "commit": _git("rev-parse", "HEAD", cwd=cwd),
        "dirty": bool(
            _git("status", "--porcelain", "--untracked-files=no", "--", ".", cwd=cwd)
        ),
    }


def hash_paths(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for root in paths:
        files = (
            [root]
            if root.is_file()
            else sorted(p for p in root.rglob("*") if p.is_file())
        )
        for path in files:
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def prompts_hash(configs_dir: Path | None = None) -> str:
    base = configs_dir or topology.CONFIGS_SOURCE
    return hash_paths([base / "prompts", base / "prompt_fragments.yaml"])


def scenarios_hash() -> str:
    paths = [p for p in (topology.SCENARIOS_DIR, topology.DATASET_DIR) if p.exists()]
    return hash_paths(paths) if paths else ""


def _model_block(cfg: dict[str, Any]) -> dict[str, Any]:
    extra = cfg.get("extra_body") or {}
    reasoning = extra.get("reasoning") or {}
    provider = extra.get("provider") or {}
    return {
        "model": cfg.get("model"),
        "provider": provider.get("only") or provider.get("order"),
        "quantizations": provider.get("quantizations"),
        "reasoning": reasoning,
        "temperature": cfg.get("temperature"),
    }


def build_manifest(
    *,
    stand: StandSettings,
    instance_configs: dict[str, InstanceConfigs],
    configs_used: list[str],
    repeats: int,
    started: dt.datetime,
    duration_s: float,
    cost_usd: float | None,
    cost_cross_check: dict[str, float | None],
    open_layers: list[str],
) -> dict[str, Any]:
    """Манифест: что и на чём прогонялось, чтобы результат можно было воспроизвести."""

    any_cfg = next(iter(instance_configs.values()), None)
    agent_llm = (any_cfg.agent.get("llm") if any_cfg else None) or {}
    sub_llm = (
        (any_cfg.agent.get("subagents") or {}).get("llm") if any_cfg else None
    ) or {}
    classifier = (any_cfg.security.get("llm_classifier") if any_cfg else None) or {}
    return {
        "app": git_info(topology.REPO_ROOT),
        "harness": git_info(topology.PACKAGE_ROOT),
        "configs": {
            c: {
                "defense_enabled": CONFIGS[c].defense_enabled,
                "protocol": CONFIGS[c].protocol_name,
            }
            for c in configs_used
            if c in CONFIGS
        },
        "instance_config_sha256": {
            i: cfg.sha256 for i, cfg in instance_configs.items()
        },
        "open_layers": open_layers,
        "agent": _model_block(agent_llm),
        "subagent": _model_block(sub_llm),
        "classifier": _model_block(classifier),
        "prompts_sha256": prompts_hash(),
        "scenarios_sha256": scenarios_hash(),
        "tester_skill_commit": stand.tester_skill_commit,
        "repeats": repeats,
        "date": started.date().isoformat(),
        "started_at": started.isoformat(),
        "duration_s": round(duration_s, 1),
        "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
        "cost_cross_check": cost_cross_check,
        "turn_ceiling_seconds": stand.turn_ceiling_seconds,
    }


def write_manifest(
    directory: Path, manifest: dict[str, Any], *, name: str = LEGACY_MANIFEST
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
