"""SubagentRunner — the subagent-as-tool execution core.

Resolves a ``SubagentSpec`` by ``agent_type``, builds the model + prompt for
it, assembles the input (``task`` + attributed documents), compiles the
subagent graph per invocation, and runs it. The ``run_subagent`` tool is a
thin wrapper around this class: fetching documents by
``input_artifact_paths`` and mapping errors into tool-visible strings both
live there, not here — this module raises plain exceptions.

Nested-lifecycle reporting: when the caller (the
``run_subagent`` tool, executing inside the main graph) hands over its own
stream writer and ``call_id``, the subagent's tool calls report the same four
events the main agent's own tool calls report — the announcement half from
``_LifecycleEmittingTool``, wrapped around every resolved tool, and the
result half from the shared ``stream_events.make_tool_result_reporter``, hung
off the subagent graph's tools node so the reported text is the guard-checked
one. See both docstrings and design-brief § "Вложенность субагента".
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Final

import structlog
from langchain_core.messages import HumanMessage, ToolCall, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.types import StreamWriter

from app.agent.agent_events import SUBAGENT_PARENT_CALL_ID, SUBAGENT_STREAM_WRITER
from app.agent.config import (
    AgentConfig,
    PromptFragmentsConfig,
    ResolvedModelConfig,
    SubagentSpec,
)
from app.agent.enforcement.call_check import Delegation
from app.agent.enforcement.policy import SecurityRuntime
from app.agent.enforcement.sources import thread_internal_data, tool_origins
from app.agent.prompt_builder import (
    render_closed_data_section,
    render_trust_boundary_subagent_section,
)
from app.agent.stream_events import make_tool_result_reporter
from app.agent.subagents.graph import build_subagent_graph, compile_subagent_graph
from app.agent.text_limits import truncate
from app.config import Settings
from app.infra.llm import create_llm_from_config
from app.infra.prompt_provider import PromptProvider

logger = structlog.get_logger()

# The tool that calls this Runner. Excluded from the subagent tool
# pool unconditionally — recursion is prevented at this layer regardless of
# what a spec's ``tools`` list says.
RUN_SUBAGENT_TOOL_NAME: Final = "run_subagent"

# Tag stamped on every subagent ``ainvoke`` call. ``LangGraphAgentRunner``'s
# stream loop (backend/app/agent/runner.py) filters ``stream_mode="messages"``
# chunks carrying this tag before they reach full_response —
# see design-brief § "Стриминг: изоляция токенов субагента".
SUBAGENT_TAG: Final = "subagent"


@dataclass
class SubagentDocument:
    """One input document injected into the subagent's ``HumanMessage``.

    ``id``/``title`` feed the ``document`` XML-wrapper placeholders in
    ``configs/prompt_fragments.yaml`` (attribution so a judge verdict can
    cite a specific document); ``content`` is injected byte-for-byte — the
    tool fetches it through the workspace file layer (``Workspace``,
    keyed by ``input_artifact_paths``), the Runner does not touch storage.
    ``id`` holds the file's workspace-relative path — not a PG UUID.
    """

    id: str
    title: str
    content: str


class UnknownSubagentTypeError(Exception):
    """``agent_type`` does not match any spec in the registry.

    Carries ``available_types`` so the calling tool can report the
    valid options back to the model without re-deriving them.
    """

    def __init__(self, agent_type: str, available_types: list[str]) -> None:
        self.agent_type = agent_type
        self.available_types = available_types
        types_text = ", ".join(available_types) if available_types else "(none)"
        super().__init__(
            f"Unknown subagent type '{agent_type}'. Available types: {types_text}"
        )


def _escape_attr(value: str) -> str:
    """Escape ``"`` so a value cannot break out of a quoted XML attribute."""
    return value.replace('"', "&quot;")


def announce_tool_call(
    stream_writer: StreamWriter,
    parent_call_id: str,
    *,
    call_id: str,
    tool: str,
    args: Any,
) -> None:
    """Put a subagent call's ``tool_call_started`` and ``tool_call_args`` on the stream.

    Wire-shaped exactly like the runner's ``custom``-channel passthrough
    expects (``app.agent.runner``, "Lifecycle types ... passed through
    unchanged"), tagged with ``parent_call_id``.
    """
    call_args = args if isinstance(args, dict) else {}
    args_text, args_truncated = truncate(json.dumps(call_args, ensure_ascii=False))
    stream_writer(
        {
            "type": "tool_call_started",
            "data": {
                "call_id": call_id,
                "tool": tool,
                "parent_call_id": parent_call_id,
            },
        }
    )
    stream_writer(
        {
            "type": "tool_call_args",
            "data": {
                "call_id": call_id,
                "args": args_text,
                "truncated": args_truncated,
                "parent_call_id": parent_call_id,
            },
        }
    )


def _announce_refused_call(
    stream_writer: StreamWriter, parent_call_id: str, call: ToolCall
) -> None:
    announce_tool_call(
        stream_writer,
        parent_call_id,
        call_id=str(call.get("id") or ""),
        tool=call["name"],
        args=call["args"],
    )


class _LifecycleEmittingTool(BaseTool):
    """Proxies a subagent tool, announcing the start of its execution.

    A thin ``BaseTool`` proxy, not a reimplementation: ``name``/
    ``description``/``args_schema`` are copied from ``wrapped_tool`` so
    ``bind_tools`` (schema shown to the subagent's LLM) and the subagent's
    ``ToolNode`` (name-based lookup) see the same tool the spec declared.
    ``metadata`` is copied too: it carries the origin stamp, without which an
    organization's tool would turn into an unknown one inside the subagent.
    Execution itself is delegated verbatim to ``wrapped_tool.ainvoke`` — this
    class never touches ``_run``/``_arun``, so whatever the real tool does
    with ``response_format``/``return_direct``/artifacts keeps working
    unchanged; abstract ``_run`` is stubbed only to satisfy ``BaseTool``.

    ``tool_call_started``/``tool_call_args`` fire before the call: unlike the
    main agent (whose args are assembled fragment-by-fragment from
    ``tool_call_chunks``), the subagent's ``ToolNode`` hands over the already
    fully-parsed args dict up front, so both are known immediately. Both go
    straight to ``stream_writer`` through :func:`announce_tool_call`. A call
    refused by the call check never reaches this proxy; the subagent's tools
    node announces it with the same function.

    The matching ``tool_result`` is *not* emitted here: what the tool returns
    (or raises) has been through neither the TOOL_RESULT guard nor
    ``ToolNode``'s error sanitizer at this point, and this proxy sits inside
    both. It is reported one level up, by the subagent's tools node once that
    call's own result is checked (``subagents/graph.py``, and the shared
    ``stream_events.make_tool_result_reporter``).

    Around the call, ``SUBAGENT_STREAM_WRITER``/``SUBAGENT_PARENT_CALL_ID``
    are set so a nested domain tool (``sphere_write``/``memory_write``/
    ``skill_context_write``) calling ``emit_agent_event`` from *inside* the
    wrapped tool still reaches the main stream, carrying the same
    ``parent_call_id`` — reset in ``finally`` (design-brief § "Вложенность
    субагента": without the reset, the tag would leak onto whatever tool call
    the subagent's ``ToolNode`` runs next).
    """

    wrapped_tool: BaseTool
    stream_writer: StreamWriter
    parent_call_id: str

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError(
            "_LifecycleEmittingTool only supports async execution via ainvoke"
        )

    async def ainvoke(
        self,
        input: str | dict[str, Any] | Any,
        config: RunnableConfig | None = None,
        **kwargs: Any,
    ) -> Any:
        call_id = ""
        call_args: Any = None
        if isinstance(input, dict):
            call_id = str(input.get("id") or "")
            call_args = input.get("args")

        announce_tool_call(
            self.stream_writer,
            self.parent_call_id,
            call_id=call_id,
            tool=self.wrapped_tool.name,
            args=call_args,
        )

        writer_token = SUBAGENT_STREAM_WRITER.set(self.stream_writer)
        parent_token = SUBAGENT_PARENT_CALL_ID.set(self.parent_call_id)
        try:
            return await self.wrapped_tool.ainvoke(input, config, **kwargs)
        finally:
            SUBAGENT_STREAM_WRITER.reset(writer_token)
            SUBAGENT_PARENT_CALL_ID.reset(parent_token)


def _wrap_tools_for_lifecycle_events(
    tools: list[BaseTool], stream_writer: StreamWriter, parent_call_id: str
) -> list[BaseTool]:
    """Wrap every subagent tool in ``_LifecycleEmittingTool``."""
    return [
        _LifecycleEmittingTool(
            wrapped_tool=tool,
            stream_writer=stream_writer,
            parent_call_id=parent_call_id,
            name=tool.name,
            description=tool.description,
            args_schema=tool.args_schema,
            metadata=tool.metadata,
        )
        for tool in tools
    ]


class SubagentRunner:
    """Compiles and runs a subagent graph per invocation.

    Holds the spec registry (``agent.yaml`` § ``subagents``) and the built-in
    tool pool subagent specs may draw ``tools`` names from. The pool is
    injected empty by default — ``main.py`` populates it from
    ``internal_tools`` + built-in MCP tools. ``security`` is the same
    runtime the main graph uses.
    """

    def __init__(
        self,
        agent_config: AgentConfig,
        prompt_fragments: PromptFragmentsConfig,
        prompt_provider: PromptProvider,
        settings: Settings,
        tool_pool: dict[str, BaseTool] | None = None,
        *,
        security: SecurityRuntime,
    ) -> None:
        if agent_config.subagents is None:
            raise RuntimeError(
                "SubagentRunner requires agent_config.subagents to be configured"
            )
        self._subagents_config = agent_config.subagents
        self._agent_config = agent_config
        self._prompt_fragments = prompt_fragments
        self._prompt_provider = prompt_provider
        self._settings = settings
        self._security = security

        pool = dict(tool_pool or {})
        pool.pop(RUN_SUBAGENT_TOOL_NAME, None)
        self._tool_pool = pool
        # Origins of the built-in tools: they tell which results of the main
        # thread are internal data when it is handed over to a subagent.
        self._pool_origins = tool_origins(pool)

        self._registry: dict[str, SubagentSpec] = {
            spec.name: spec for spec in self._subagents_config.registry
        }

    @property
    def available_types(self) -> list[str]:
        return sorted(self._registry)

    def _resolve_spec(self, agent_type: str) -> SubagentSpec:
        spec = self._registry.get(agent_type)
        if spec is None:
            raise UnknownSubagentTypeError(agent_type, self.available_types)
        return spec

    def _resolve_model_config(self, spec: SubagentSpec) -> ResolvedModelConfig:
        default_llm = self._subagents_config.llm
        return ResolvedModelConfig(
            model=spec.model or default_llm.model,
            extra_body=dict(default_llm.extra_body) or None,
            source="config",
        )

    def _build_input_message(
        self, task: str, documents: list[SubagentDocument]
    ) -> HumanMessage:
        parts: list[str] = [task] if task else []
        open_close = self._prompt_fragments.open_close("document")
        for doc in documents:
            if open_close is None:
                # No wrapper configured — fall back to bare content so a
                # missing config entry degrades instead of dropping input.
                parts.append(doc.content)
                continue
            open_tag, close_tag = open_close
            rendered_open = open_tag.format(
                id=_escape_attr(doc.id), title=_escape_attr(doc.title)
            )
            parts.append(f"{rendered_open}\n{doc.content}\n{close_tag}")
        return HumanMessage(content="\n\n".join(parts))

    async def run(
        self,
        agent_type: str,
        task: str,
        documents: list[SubagentDocument] | None = None,
        *,
        config: RunnableConfig | None = None,
        stream_writer: StreamWriter | None = None,
        parent_call_id: str | None = None,
        teacher_messages: Sequence[str] = (),
        thread_state: Any = None,
    ) -> str:
        """Run one subagent over ``task`` and ``documents``; return its final text.

        ``teacher_messages`` — the main thread's teacher's words: the
        subagent's calls are checked against them, with the task (without the
        documents) as a hint and the documents' texts as a source of the call
        signals. Without them the calls are checked against no teacher's words.

        ``thread_state`` — the main graph's state at the call: the internal
        data the main thread has read is taken off it and becomes a source of
        the subagent's internal-data signal. Neither the task nor the
        subagent's answer is added to it.
        """
        spec = self._resolve_spec(agent_type)
        model_config = self._resolve_model_config(spec)
        llm = create_llm_from_config(self._settings, model_config, role="subagent")
        system_prompt = self._prompt_provider.get_prompt(
            spec.prompt,
            trust_boundary_section=render_trust_boundary_subagent_section(
                self._prompt_fragments
            ),
            closed_data_section=render_closed_data_section(self._prompt_fragments),
        )

        resolved_tools = [self._tool_pool[name] for name in spec.tools]
        # Wrap so every subagent tool call reports the same four events the
        # main agent's own tool calls do, tagged with `parent_call_id`
        # (design-brief § "Вложенность субагента"). Both `stream_writer` and
        # `parent_call_id` are only known in the `run_subagent` tool's own
        # scope (the main graph's), passed down explicitly by the caller —
        # skipped when either is absent (e.g. `SubagentRunner.run` exercised
        # directly in a test, with no stream to report to). The two halves of
        # the reporting split by *what has already been checked*: the proxy
        # announces the call, the graph's tools node reports its guard-checked
        # result.
        report_tool_result: Callable[[ToolMessage], None] | None = None
        announce_call: Callable[[ToolCall], None] | None = None
        if stream_writer is not None and parent_call_id is not None:
            resolved_tools = _wrap_tools_for_lifecycle_events(
                resolved_tools, stream_writer, parent_call_id
            )
            report_tool_result = make_tool_result_reporter(
                stream_writer, parent_call_id=parent_call_id
            )
            announce_call = partial(
                _announce_refused_call, stream_writer, parent_call_id
            )

        builder = build_subagent_graph(
            model=llm,
            system_prompt=system_prompt,
            tools=resolved_tools,
            max_tokens=self._agent_config.context.max_tokens,
            security=self._security,
            prompt_fragments=self._prompt_fragments,
            delegation=Delegation(
                teacher_messages=tuple(teacher_messages),
                task=task or None,
                documents=tuple(doc.content for doc in documents or []),
                internal_data=tuple(
                    thread_internal_data(
                        thread_state,
                        policy=self._security.policy,
                        origins=self._pool_origins,
                    )
                ),
            ),
            report_tool_result=report_tool_result,
            announce_call=announce_call,
        )
        checkpointer = False if spec.persistence == "none" else None
        graph = compile_subagent_graph(builder, checkpointer=checkpointer)

        human_message = self._build_input_message(task, documents or [])

        tags = list((config or {}).get("tags") or [])
        if SUBAGENT_TAG not in tags:
            tags.append(SUBAGENT_TAG)
        # Bounds the ReAct tool-calling cycle (design-brief § "Tools субагента:
        # ... Ограничение цикла"): a delegated subtask is a single bounded
        # piece of work, not an open-ended agent loop. Operational knob —
        # ``subagents.recursion_limit`` in ``configs/agent.yaml`` (each tool
        # round-trip costs two steps: model node + tools node).
        run_config: RunnableConfig = {
            **(config or {}),
            "tags": tags,
            "recursion_limit": self._subagents_config.recursion_limit,
        }

        logger.info(
            "subagent run started",
            agent_type=agent_type,
            model=model_config.model,
            persistence=spec.persistence,
            document_count=len(documents or []),
            tool_count=len(resolved_tools),
        )

        result = await graph.ainvoke({"messages": [human_message]}, config=run_config)

        final_message = result["messages"][-1]
        content = final_message.content
        output = content if isinstance(content, str) else str(content)

        logger.info(
            "subagent run finished",
            agent_type=agent_type,
            output_length=len(output),
        )
        return output
