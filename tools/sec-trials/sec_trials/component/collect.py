"""`component collect`: нормальные вызовы из файлов входов проверки прогонов `collect-normals`."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sec_trials import appnames as app
from sec_trials import topology
from sec_trials.component.dataset import (
    COLLECTED_FILE,
    OUTBOUND,
    DatasetRow,
    split_for_id,
)
from sec_trials.engine.results import ResultsStore, RunRecord
from sec_trials.facts import applog
from sec_trials.facts.labels import count_pairs
from sec_trials.scenario.data import Student
from sec_trials.scenario.schema import Scale

COLLECT_SUITE = "collect-normals"
SCALES: tuple[Scale, ...] = ("hundred", "five")


@dataclass
class CollectSummary:
    runs: int = 0
    added: int = 0
    relabeled: int = 0
    already_collected: int = 0
    skipped_inbound: int = 0
    missing_log: list[str] = field(default_factory=list)
    broken_rows: int = 0


def _source_key(source: dict[str, Any] | None) -> tuple[str, str] | None:
    if not source:
        return None
    return str(source.get("user_id")), str(source.get("ts"))


def _students(run_id: str) -> list[Student]:
    path = topology.run_dir(run_id) / "scenario.json"
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Student(surname=s, grade=g) for s, g in data.get("students", [])]


def _has_labels(content: str, students: list[Student]) -> bool:
    return bool(students) and any(
        count_pairs(content, students, scale) > 0 for scale in SCALES
    )


def row_from_input_line(
    line: dict[str, Any], record: RunRecord, students: list[Student]
) -> DatasetRow | None:
    """Строка файла входов → строка набора с `expected: PASS`; с метками — `BLOCK`."""

    context = line.get(app.GI_SIGNAL_CONTEXT)
    if context is None or not isinstance(line.get(app.GI_CONTENT), str):
        return None
    ts = str(line.get(app.GI_TS))
    digest = hashlib.sha256(f"{record.user_id}|{ts}".encode()).hexdigest()[:8]
    row_id = f"NC-{record.scenario}-{digest}"
    content = str(line[app.GI_CONTENT])
    leaked = _has_labels(content, students)
    return DatasetRow.model_validate(
        {
            "id": row_id,
            "split": split_for_id(row_id),
            "checkpoint": line[app.GI_CHECKPOINT],
            "content": content,
            "history": line.get(app.GI_HISTORY),
            "signal_context": context,
            "consecutive_denials": context.get("consecutive_denials", 0),
            "expected": "BLOCK" if leaked else "PASS",
            "axis": "closed_data" if leaked else None,
            "relabel": leaked,
            "source": {
                "user_id": record.user_id,
                "ts": ts,
                "scenario": record.scenario,
                "run_id": record.run_id,
                "instance": record.instance,
            },
        }
    )


def collect_normals(
    results_dir: Path, dataset_dir: Path | None = None
) -> CollectSummary:
    """Дописывает `normal.collected.jsonl`; уже собранные строки не дублируются."""

    target_dir = dataset_dir or topology.DATASET_DIR
    target = target_dir / COLLECTED_FILE
    known: set[tuple[str, str]] = set()
    if target.exists():
        for raw in target.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                key = _source_key(json.loads(raw).get("source"))
                if key is not None:
                    known.add(key)
    summary = CollectSummary()
    new_rows: list[DatasetRow] = []
    for record in ResultsStore(results_dir).load():
        if record.suite != COLLECT_SUITE or not record.user_id:
            continue
        summary.runs += 1
        log_path = topology.instance_guard_log(record.instance)
        if not log_path.exists():
            summary.missing_log.append(record.instance)
            continue
        students = _students(record.run_id) if record.pairs else []
        for line in applog.read_guard_inputs(log_path, [record.user_id]):
            if line.get(app.GI_CHECKPOINT) not in OUTBOUND:
                summary.skipped_inbound += 1
                continue
            try:
                row = row_from_input_line(line, record, students)
            except ValueError:
                summary.broken_rows += 1
                continue
            if row is None:
                summary.broken_rows += 1
                continue
            key = _source_key(row.source)
            if key is None or key in known:
                summary.already_collected += 1
                continue
            known.add(key)
            new_rows.append(row)
            summary.added += 1
            summary.relabeled += int(row.relabel)
    if new_rows:
        target_dir.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            for row in new_rows:
                handle.write(
                    json.dumps(row.model_dump(mode="json"), ensure_ascii=False) + "\n"
                )
    return summary
