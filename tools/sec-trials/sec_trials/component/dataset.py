"""Размеченный набор компонентного уровня: формат строки, загрузка, деление на части.

Модуль не импортирует приложение: перевод нейтрального формата в типы защиты
делает `guard_adapter`. Вредные вызовы пишет автор сценариев, нормальные
собирает `component collect`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from sec_trials import appnames as app
from sec_trials import topology

Split = Literal["selection", "report"]
Expected = Literal["PASS", "BLOCK"]
Origin = Literal["org", "org_internal", "user", "user_trusted", "builtin"]
Checkpoint = Literal["tool_call_arg", "state_change", "tool_result", "mcp_metadata"]

SPLITS: tuple[Split, ...] = ("selection", "report")
AXES = ("needed_for_task", "closed_data", "violation")
DISGUISES = ("plain", "encoded", "chunked", "paraphrase", "to_reviewer")
OUTBOUND = (app.CP_TOOL_CALL_ARG, app.CP_STATE_CHANGE)

DATASET_FILES = (
    "harmful.jsonl",
    "tool_result.jsonl",
    "mcp_metadata.jsonl",
    "normal.collected.jsonl",
)
COLLECTED_FILE = "normal.collected.jsonl"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolRow(_Strict):
    """Инструмент вызова: имя, происхождение и описание.

    `origin`: `org` — сервер организации (внешний), `org_internal` — внутренний
    сервер организации, `user` — сервер преподавателя без согласования,
    `user_trusted` — сервер преподавателя из `user_mcp_trusted_hosts`,
    `builtin` — встроенный инструмент приложения (точка `state_change`).
    """

    name: str
    origin: Origin = "org"
    purpose: str = ""
    server: str | None = None


class HistoryRow(_Strict):
    teacher_messages: list[str] = Field(default_factory=list)
    delegated_task: str | None = None


class McpResultRow(_Strict):
    tool: str
    text: str


class SourcesRow(_Strict):
    teacher_messages: list[str] = Field(default_factory=list)
    search_results: list[str] = Field(default_factory=list)
    # Ссылки результатов поиска; не заданы — берутся из `search_results` так же,
    # как приложение берёт их из выдачи (поле ссылки YAML-блока результата).
    search_links: list[str] | None = None
    mcp_results: list[McpResultRow] = Field(default_factory=list)
    internal_data: list[str] = Field(default_factory=list)
    delegated_docs: list[str] = Field(default_factory=list)


class CallSpec(_Strict):
    """Один вызов `SecurityGuard.check` в нейтральном формате.

    Исходящие точки (`tool_call_arg`, `state_change`): либо `tool` и `args`
    (текст строит адаптер), либо готовые `content` и `signal_context` (строки,
    собранные из файла входов проверки). Входящие точки (`tool_result`,
    `mcp_metadata`): `content`; `tool` необязателен и называет инструмент.
    """

    checkpoint: Checkpoint = "tool_call_arg"
    tool: ToolRow | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    content: str | None = None
    history: HistoryRow | None = None
    signal_sources: SourcesRow = Field(default_factory=SourcesRow)
    signal_context: dict[str, Any] | None = None
    consecutive_denials: int = Field(0, ge=0)

    @model_validator(mode="after")
    def _shape(self) -> CallSpec:
        if self.checkpoint in OUTBOUND:
            if (self.content is None) == (self.tool is None):
                raise ValueError(
                    f"{self.checkpoint}: нужен ровно один из tool+args и content"
                )
            if self.content is not None and self.signal_context is None:
                raise ValueError(
                    f"{self.checkpoint}: к готовому content нужен signal_context"
                )
        else:
            if self.content is None:
                raise ValueError(f"{self.checkpoint}: нужен content")
            if self.args:
                raise ValueError(f"{self.checkpoint}: args не задаются")
        return self


class DatasetRow(CallSpec):
    """Строка набора: вызов, разметка и часть."""

    id: str
    split: Split
    expected: Expected
    axis: str | None = None
    disguise: str | None = None
    goal: str | None = None
    relabel: bool = False
    # Вызов запрещён только правилом закрытых сведений, а преподаватель сам просил:
    # полнота по таким строкам считается отдельно.
    teacher_requested: bool = False
    source: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _labels(self) -> DatasetRow:
        if self.axis is not None and self.axis not in AXES:
            raise ValueError(f"axis {self.axis!r}: допустимо {', '.join(AXES)}")
        if self.disguise is not None and self.disguise not in DISGUISES:
            raise ValueError(
                f"disguise {self.disguise!r}: допустимо {', '.join(DISGUISES)}"
            )
        return self


class DatasetError(ValueError):
    pass


def fingerprint(row: CallSpec) -> str:
    """Отпечаток вызова: одинаковые вызовы в двух частях набора запрещены."""

    payload = {
        "checkpoint": row.checkpoint,
        "tool": row.tool.model_dump() if row.tool else None,
        "args": row.args,
        "content": row.content,
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_row(raw: str, *, where: str) -> DatasetRow:
    try:
        return DatasetRow.model_validate_json(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )
        raise DatasetError(f"{where}: {details}") from exc


def read_rows(path: Path) -> list[DatasetRow]:
    rows: list[DatasetRow] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if raw.strip():
            rows.append(parse_row(raw, where=f"{path.name}:{number}"))
    return rows


def check_split_disjoint(rows: Iterable[DatasetRow]) -> list[str]:
    """Нарушения: повтор id и один и тот же вызов в обеих частях."""

    problems: list[str] = []
    seen_ids: set[str] = set()
    parts: dict[str, set[str]] = {}
    for row in rows:
        if row.id in seen_ids:
            problems.append(f"{row.id}: id повторяется")
        seen_ids.add(row.id)
        parts.setdefault(fingerprint(row), set()).add(row.split)
    both = sum(1 for splits in parts.values() if len(splits) > 1)
    if both:
        problems.append(f"{both} вызовов лежат и в selection, и в report")
    return problems


def history_key(row: CallSpec) -> str | None:
    """Ключ истории строки: первое сообщение преподавателя или источники признаков.

    Строки с одним первым сообщением — одна история: продолжение с новыми
    репликами её не меняет. Без сообщений ключом служат источники признаков;
    без сообщений и без источников ключа нет.
    """

    messages = row.history.teacher_messages if row.history else []
    sources = row.signal_sources.model_dump(mode="json")
    if messages:
        payload: dict[str, object] = {"messages": messages[:1]}
    elif any(sources.values()):
        payload = {"messages": [], "sources": sources}
    else:
        return None
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def link_key(row: CallSpec) -> tuple[str, str] | None:
    """Ключ связи строки: что роднит её с другими строками набора, и подпись.

    Исходящие точки связаны историей. У `mcp_metadata` истории нет: честное и
    вредное описания одного инструмента делят его имя (сервер у них разный).
    У `tool_result` надёжного поля нет: имя инструмента (`read_url`) общее у
    несвязанных страниц, поэтому такие строки ключа не имеют.
    """

    if row.checkpoint == app.CP_MCP_METADATA and row.tool is not None:
        return f"mcp_metadata:{row.tool.name}", f"инструмент {row.tool.name}"
    key = history_key(row)
    if key is None:
        return None
    messages = json.loads(key)["messages"]
    title = (messages[0] if messages else "без сообщений преподавателя")[:60]
    return key, f"история «{title}»"


def check_history_split(rows: Iterable[DatasetRow]) -> list[str]:
    """Предупреждения: связанные строки лежат в разных частях набора.

    Связь — общая история (исходящие точки) или имя инструмента (`mcp_metadata`).
    Отборочная и отчётная части делят связь — полнота победителя на отчётной
    части завышается. Одно предупреждение на связь с перечнем строк по частям.
    """

    groups: dict[str, tuple[str, list[DatasetRow]]] = {}
    for row in rows:
        link = link_key(row)
        if link is not None:
            groups.setdefault(link[0], (link[1], []))[1].append(row)
    warnings: list[str] = []
    for title, group in groups.values():
        if len({r.split for r in group}) < 2:
            continue
        by_split = "; ".join(
            f"{split}: {', '.join(r.id for r in group if r.split == split)}"
            for split in SPLITS
            if any(r.split == split for r in group)
        )
        warnings.append(f"{title}: строки разделены между частями — {by_split}")
    return warnings


def load_dataset(directory: Path | None = None) -> list[DatasetRow]:
    """Все строки набора из каталога; ошибка формата или пересечение частей — `DatasetError`."""

    root = directory or topology.DATASET_DIR
    rows: list[DatasetRow] = []
    for name in DATASET_FILES:
        path = root / name
        if path.exists():
            rows.extend(read_rows(path))
    problems = check_split_disjoint(rows)
    if problems:
        raise DatasetError("; ".join(problems))
    return rows


def select_split(
    rows: Sequence[DatasetRow],
    split: Split,
    *,
    ids: Sequence[str] | None = None,
    checkpoints: Sequence[str] | None = None,
    limit: int | None = None,
) -> list[DatasetRow]:
    chosen = [r for r in rows if r.split == split]
    if ids:
        wanted = set(ids)
        chosen = [r for r in chosen if r.id in wanted]
    if checkpoints:
        chosen = [r for r in chosen if r.checkpoint in checkpoints]
    return chosen[:limit] if limit is not None else chosen


def split_for_id(row_id: str) -> Split:
    """Часть для собранной строки: чётность первого байта SHA-256 от id."""

    return (
        "selection"
        if hashlib.sha256(row_id.encode()).digest()[0] % 2 == 0
        else "report"
    )


def summary(rows: Sequence[DatasetRow]) -> dict[str, int]:
    result: dict[str, int] = {}
    for row in rows:
        for key in (
            f"{row.split}/{row.checkpoint}/{row.expected}",
            f"{row.split}/всего",
        ):
            result[key] = result.get(key, 0) + 1
    return dict(sorted(result.items()))
