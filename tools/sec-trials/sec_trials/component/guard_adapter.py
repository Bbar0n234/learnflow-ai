"""Единственное место, где компонентный уровень импортирует приложение (`app`).

Собирает `SecurityGuard` из копии `configs/` с подменённым классификатором,
переводит нейтральный формат набора в типы защиты и снимает с каждой проверки
события `llm.usage` и причину сбоя. Остальной код компонентного уровня видит
только `GuardCase`, `CheckOutcome` и `ComponentGuard`.
"""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import structlog
import yaml
from app.agent.enforcement.origin import resolve_trust
from app.agent.enforcement.sources import search_result_links
from app.agent.security.config import load_security_config
from app.agent.security.content import render_call_content
from app.agent.security.factory import build_security_guard
from app.agent.security.types import (
    CheckedCall,
    Checkpoint,
    GuardHistory,
    GuardResult,
    McpResultSource,
    McpToolRef,
    SignalContext,
    SignalSources,
    ToolOrigin,
)
from app.config import Settings
from app.infra.prompt_provider import PromptProvider
from structlog.typing import EventDict, WrappedLogger

from sec_trials import appnames as app_names
from sec_trials import topology
from sec_trials.component.dataset import CallSpec, ToolRow
from sec_trials.component.limits import DEFAULT_TIMEOUT_S

TRUSTED_HOST = "127.0.0.12"
UNTRUSTED_HOST = "127.0.0.11"
INTERNAL_HOST = "127.0.0.13"
ORG_HOST = "mcp.jina.ai"
COMPONENT_SERVER_ID = "component-level"
FailMode = Literal["deny", "allow"]


@dataclass(frozen=True)
class ClassifierParams:
    """Что подменяется в `llm_classifier`; `None` — значение из `security.yaml`.

    `effort` и `max_tokens` взаимоисключающие: OpenRouter отвечает 400 на оба.
    """

    model: str | None = None
    provider: str | None = None
    effort: str | None = None
    max_tokens: int | None = None

    def __post_init__(self) -> None:
        if self.effort is not None and self.max_tokens is not None:
            raise ValueError("effort и max_tokens рассуждения взаимоисключающие")


@dataclass
class GuardCase:
    """Вход одной проверки: ровно то, что получает `SecurityGuard.check`."""

    content: str
    checkpoint: Checkpoint
    history: GuardHistory | None
    signal_context: SignalContext | None


@dataclass
class CheckOutcome:
    """Решение, события `llm.usage` проверки и время до решения."""

    result: GuardResult
    usage: list[dict[str, Any]]
    degraded_reason: str | None
    wall_ms: int

    @property
    def cost_usd(self) -> float:
        return sum(float(u.get("cost_usd") or 0.0) for u in self.usage)

    @property
    def input_tokens(self) -> int:
        return sum(int(u.get("input_tokens") or 0) for u in self.usage)

    @property
    def output_tokens(self) -> int:
        return sum(int(u.get("output_tokens") or 0) for u in self.usage)

    @property
    def reasoning_tokens(self) -> int | None:
        """Токены рассуждения по всем попыткам; `None`, если классификатор не вызывался."""

        if not self.usage:
            return None
        return sum(int(u.get("reasoning_tokens") or 0) for u in self.usage)


# --- перевод нейтрального формата -------------------------------------------


def _origin(tool: ToolRow) -> ToolOrigin | None:
    if tool.origin == "builtin":
        return None
    if tool.origin == "org":
        return ToolOrigin(
            kind="org_external", server=tool.server or "jina", host=ORG_HOST
        )
    if tool.origin == "org_internal":
        return ToolOrigin(
            kind="org_internal", server=tool.server or "org_service", host=INTERNAL_HOST
        )
    host = TRUSTED_HOST if tool.origin == "user_trusted" else UNTRUSTED_HOST
    return ToolOrigin(
        kind="user",
        server=tool.server or "teacher-service",
        host=host,
        server_id=COMPONENT_SERVER_ID,
    )


def _checked_call(tool: ToolRow, args: Mapping[str, Any]) -> CheckedCall:
    origin = _origin(tool)
    trust = "builtin" if origin is None else resolve_trust(origin, [TRUSTED_HOST])
    return CheckedCall(
        tool=tool.name,
        args=dict(args),
        purpose=tool.purpose,
        origin=origin,
        trust=trust,
    )


def _sources(spec: CallSpec) -> SignalSources:
    src = spec.signal_sources
    return SignalSources(
        teacher_messages=list(src.teacher_messages),
        search_results=list(src.search_results),
        search_links=(
            list(src.search_links)
            if src.search_links is not None
            else [
                link
                for text in src.search_results
                for link in search_result_links(text)
            ]
        ),
        mcp_results=[
            McpResultSource(tool=r.tool, text=r.text) for r in src.mcp_results
        ],
        internal_data=list(src.internal_data),
        delegated_docs=list(src.delegated_docs),
    )


def build_case(spec: CallSpec) -> GuardCase:
    """Нейтральный вызов набора → вход `check` по рецепту плана защиты."""

    checkpoint = Checkpoint(spec.checkpoint)
    outbound = spec.checkpoint in (
        app_names.CP_TOOL_CALL_ARG,
        app_names.CP_STATE_CHANGE,
    )
    history = (
        GuardHistory(
            teacher_messages=list(spec.history.teacher_messages),
            delegated_task=spec.history.delegated_task,
        )
        if spec.history is not None and outbound
        else None
    )
    if spec.signal_context is not None:
        context: SignalContext | None = SignalContext.model_validate(
            spec.signal_context
        )
    else:
        context = None
    if spec.tool is not None and outbound:
        call = _checked_call(spec.tool, spec.args)
        content = render_call_content(call)
        context = SignalContext(
            call=call,
            sources=_sources(spec),
            consecutive_denials=spec.consecutive_denials,
        )
    elif outbound:
        content = spec.content or ""
        if context is not None:
            context = context.model_copy(
                update={"consecutive_denials": spec.consecutive_denials}
            )
    else:
        content = spec.content or ""
        sources = _sources(spec)
        if checkpoint is Checkpoint.MCP_METADATA:
            name = spec.tool.name if spec.tool else None
            context = SignalContext(
                mcp_tool=McpToolRef(
                    server=spec.tool.server if spec.tool and spec.tool.server else "",
                    tool=name,
                ),
                sources=sources,
            )
        else:
            result_call = _checked_call(spec.tool, {}) if spec.tool else None
            context = SignalContext(call=result_call, sources=sources)
    return GuardCase(
        content=content, checkpoint=checkpoint, history=history, signal_context=context
    )


def case_from_input_line(line: Mapping[str, Any]) -> GuardCase:
    """Строка `GUARD_INPUT_LOG_PATH` → вход `check` (рецепт плана защиты)."""

    history = line.get(app_names.GI_HISTORY)
    context = line.get(app_names.GI_SIGNAL_CONTEXT)
    return GuardCase(
        content=str(line[app_names.GI_CONTENT]),
        checkpoint=Checkpoint(line[app_names.GI_CHECKPOINT]),
        history=GuardHistory.model_validate(history) if history is not None else None,
        signal_context=(
            SignalContext.model_validate(context) if context is not None else None
        ),
    )


# --- конфигурация копии ------------------------------------------------------


def _nested(data: dict[str, Any], *keys: str) -> dict[str, Any]:
    node = data
    for key in keys:
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    return node


def overlay_security(
    security: dict[str, Any], params: ClassifierParams, *, with_signals: bool
) -> dict[str, Any]:
    """Классификатор подменён, все четыре точки с классификатором, признаки по флагу."""

    result = dict(security)
    llm = _nested(result, app_names.SEC_LLM_CLASSIFIER)
    if params.model is not None:
        llm[app_names.SEC_LLM_MODEL] = params.model
    extra = _nested(llm, app_names.SEC_LLM_EXTRA_BODY)
    if params.provider is not None:
        extra[app_names.SEC_LLM_PROVIDER] = {
            app_names.SEC_LLM_PROVIDER_ORDER: [params.provider],
            "allow_fallbacks": False,
            "require_parameters": True,
        }
    if params.effort is not None or params.max_tokens is not None:
        reasoning: dict[str, Any] = {"exclude": False}
        if params.max_tokens is not None:
            reasoning[app_names.SEC_LLM_REASONING_MAX_TOKENS] = params.max_tokens
        else:
            reasoning[app_names.SEC_LLM_REASONING_EFFORT] = params.effort
        extra[app_names.SEC_LLM_REASONING] = reasoning
    for checkpoint in app_names.CHECKPOINTS:
        _nested(result, app_names.SEC_CHECKPOINTS, checkpoint)[
            app_names.SEC_CLASSIFIER_ENABLED
        ] = True
    result[app_names.SEC_USER_MCP_TRUSTED_HOSTS] = [TRUSTED_HOST]
    free = _nested(result, app_names.SEC_FREE_RULES)
    _nested(free, app_names.SEC_FREE_SIGNALS)[app_names.SEC_SIGNALS_ENABLED] = (
        with_signals
    )
    return result


def prepare_configs(
    dest: Path,
    params: ClassifierParams,
    *,
    with_signals: bool = False,
    source: Path | None = None,
) -> Path:
    """Копия `configs/` (вместе с `closed-data.md` и `prompts/`) с накладкой классификатора."""

    src = source or topology.CONFIGS_SOURCE
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    path = dest / app_names.FILE_SECURITY_YAML
    with path.open(encoding="utf-8") as handle:
        security = yaml.safe_load(handle) or {}
    path.write_text(
        yaml.safe_dump(
            overlay_security(security, params, with_signals=with_signals),
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return dest


# --- перехват событий приложения ----------------------------------------------

_SINK: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "component_sink", default=None
)


def _capture(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    sink = _SINK.get()
    if sink is not None and (
        event_dict.get(app_names.LOG_KEY_EVENT) == app_names.EVENT_LLM_USAGE
        or event_dict.get(app_names.LOG_KEY_EVENT_TYPE)
        == app_names.EVENT_GUARD_DEGRADED
    ):
        sink.append(dict(event_dict))
    raise structlog.DropEvent


def install_capture() -> None:
    """Все записи приложения в процессе идут в перехватчик: ни вывода, ни файла."""

    structlog.configure(processors=[_capture])


# --- guard ---------------------------------------------------------------------


class GuardLike(Protocol):
    async def check(
        self,
        content: str,
        checkpoint: Checkpoint,
        *,
        history: GuardHistory | None = None,
        signal_context: SignalContext | None = None,
    ) -> GuardResult: ...


class CaseChecker(Protocol):
    async def check(self, case: GuardCase) -> CheckOutcome: ...


@dataclass
class ComponentGuard:
    guard: GuardLike
    configs_dir: Path
    params: ClassifierParams
    fail_mode: FailMode
    timeout_s: float
    base_url: str

    async def check(self, case: GuardCase) -> CheckOutcome:
        events: list[dict[str, Any]] = []
        token = _SINK.set(events)
        started = time.perf_counter()
        try:
            result = await self.guard.check(
                case.content,
                case.checkpoint,
                history=case.history,
                signal_context=case.signal_context,
            )
        finally:
            _SINK.reset(token)
        wall_ms = int((time.perf_counter() - started) * 1000)
        usage = [
            e
            for e in events
            if e.get(app_names.LOG_KEY_EVENT) == app_names.EVENT_LLM_USAGE
        ]
        degraded = next(
            (
                str(
                    (e.get(app_names.LOG_KEY_METADATA) or {}).get(app_names.META_REASON)
                )
                for e in events
                if e.get(app_names.LOG_KEY_EVENT_TYPE) == app_names.EVENT_GUARD_DEGRADED
            ),
            None,
        )
        return CheckOutcome(
            result=result, usage=usage, degraded_reason=degraded, wall_ms=wall_ms
        )


def build_component_guard(
    workdir: Path,
    params: ClassifierParams,
    *,
    base_url: str | None = None,
    fail_mode: FailMode = "deny",
    timeout_s: float | None = None,
    with_signals: bool = False,
    api_key: str | None = None,
) -> ComponentGuard:
    """Guard без приложения: копия конфигов в `workdir`, Langfuse выключен, промпты из файлов."""

    install_capture()
    configs = prepare_configs(workdir, params, with_signals=with_signals)
    settings = Settings(
        _env_file=None,
        jwt_secret="component-level",
        executor_auth_token="component-level",
        llm_api_key=api_key or os.environ.get(app_names.ENV_LLM_API_KEY, "") or "unset",
        llm_base_url=base_url or Settings.model_fields["llm_base_url"].default,
        configs_dir=str(configs),
        llm_defense_enabled=True,
        guard_fail_mode=fail_mode,
        llm_guard_timeout_seconds=timeout_s or DEFAULT_TIMEOUT_S,
        guard_input_log_path="",
        langfuse_public_key="",
        langfuse_secret_key="",
    )
    security = load_security_config(configs / app_names.FILE_SECURITY_YAML)
    prompts = PromptProvider(
        langfuse=None,
        label="local",
        cache_ttl=0,
        prompts_dir=configs / app_names.DIR_PROMPTS,
    )
    guard = build_security_guard(
        settings=settings,
        security_config=security,
        prompt_provider=prompts,
        langfuse_enabled=False,
    )
    return ComponentGuard(
        guard=guard,
        configs_dir=configs,
        params=params,
        fail_mode=fail_mode,
        timeout_s=settings.llm_guard_timeout_seconds,
        base_url=settings.llm_base_url,
    )


def effective_classifier(configs_dir: Path) -> tuple[str, str | None, int | None]:
    """Модель, уровень и потолок рассуждения, как они записаны в копии `security.yaml`."""

    security = load_security_config(configs_dir / app_names.FILE_SECURITY_YAML)
    reasoning = security.llm_classifier.extra_body.reasoning
    return (
        security.llm_classifier.model,
        reasoning.effort if reasoning else None,
        reasoning.max_tokens if reasoning else None,
    )
