"""Local fixtures/helpers for the agent-runtime scope (S3).

Shared building blocks for graph / runner tests: a tool-binding fake model, the
real agent/prompt config loaded from ``configs/``, an in-memory checkpointer +
store, and small recording stubs for the prompt provider.

NOTE (harness gap, see runlog § "Баги для Ф5"): the frozen harness
``fake_chat_model`` returns a bare ``GenericFakeChatModel`` whose ``bind_tools``
is unimplemented (raises ``NotImplementedError``). ``build_graph`` /
``GraphFactory.build`` call ``model.bind_tools(tools)`` on the injected model, so
the advertised seam ``GraphFactory(model_factory=model_factory(fake))`` cannot
drive the graph as-is. ``tool_binding_fake`` below is the local adapter that
unblocks graph tests without touching the frozen package.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Iterable
from typing import Any, Literal

import pytest
from app.agent.config import (
    AgentConfig,
    PromptFragmentsConfig,
    load_agent_config,
    load_prompt_fragments,
)
from app.agent.enforcement.origin import stamp_origin
from app.agent.enforcement.policy import SecurityRuntime, ToolPolicy
from app.agent.graph import AgentContext, build_graph, compile_graph
from app.agent.security.config import load_security_config
from app.agent.security.factory import build_security_guard
from app.agent.security.guard import SecurityGuard
from app.agent.security.types import SecurityConfig, SecurityMessages, ToolOrigin
from app.config import DEFAULT_CONFIGS_DIR, Settings
from app.infra.prompt_provider import PromptProvider
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.store.memory import InMemoryStore
from learnflow_testing.fakes import security_runtime


class ToolBindingFakeChatModel(GenericFakeChatModel):
    """``GenericFakeChatModel`` that answers ``bind_tools`` (returns itself).

    Tool schemas are irrelevant to a replay fake, so binding is a no-op; the
    programmed message iterator still drives the ReAct loop deterministically.
    """

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


class RaisingFakeChatModel(ToolBindingFakeChatModel):
    """Tool-binding fake whose ``ainvoke`` raises — the model-failure branch."""

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated upstream connection failure")


def tool_binding_fake(
    responses: Iterable[AIMessage | str],
) -> ToolBindingFakeChatModel:
    """Replay fake usable through ``build_graph`` (``bind_tools`` works)."""
    messages: list[AIMessage] = [
        m if isinstance(m, AIMessage) else AIMessage(content=m) for m in responses
    ]
    return ToolBindingFakeChatModel(messages=iter(messages))


class StreamingToolCallFakeChatModel(ToolBindingFakeChatModel):
    """Tool-binding fake that streams *tool calls* as proper chunks.

    The runner drives the graph with ``stream_mode=["messages", ...]``, which
    forces the agent node's ``ainvoke`` through the streaming path
    (``generate_from_stream``). Stock ``GenericFakeChatModel`` only streams
    ``content``/``additional_kwargs``, so a programmed ``AIMessage(tool_calls=...)``
    loses its tool calls during reconstruction (and an empty-content turn yields
    *no* chunks → ``ValueError``). This override emits a terminal
    ``tool_call_chunks`` chunk so the reconstructed message keeps its tool calls
    and the ReAct loop routes to the tools node — letting runner tests exercise
    ``tool_call_started``/``tool_call_args``/``tool_result`` through the real
    ``astream``.
    """

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        message = next(self.messages)
        if not isinstance(message, AIMessage):
            message = AIMessage(content=str(message))
        content = message.content if isinstance(message.content, str) else ""
        for token in (t for t in re.split(r"(\s)", content) if t):
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(content=token, id=message.id)
            )
            if run_manager:
                await run_manager.on_llm_new_token(token, chunk=chunk)
            yield chunk
        if message.tool_calls:
            tccs = [
                tool_call_chunk(
                    name=tc["name"],
                    args=json.dumps(tc["args"]),
                    id=tc.get("id"),
                    index=i,
                )
                for i, tc in enumerate(message.tool_calls)
            ]
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(content="", id=message.id, tool_call_chunks=tccs)
            )
            if run_manager:
                await run_manager.on_llm_new_token("", chunk=chunk)
            yield chunk
        if not content and not message.tool_calls:
            # Terminal empty chunk so ``generate_from_stream`` has a generation.
            yield ChatGenerationChunk(message=AIMessageChunk(content="", id=message.id))


def streaming_tool_fake(
    responses: Iterable[AIMessage | str],
) -> StreamingToolCallFakeChatModel:
    """Replay fake that streams tool calls (for runner ``astream`` tool tests)."""
    messages: list[AIMessage] = [
        m if isinstance(m, AIMessage) else AIMessage(content=m) for m in responses
    ]
    return StreamingToolCallFakeChatModel(messages=iter(messages))


class StreamingReasoningFakeChatModel(ToolBindingFakeChatModel):
    """Tool-binding fake that streams a ``reasoning`` delta per chunk.

    Mirrors ``ReasoningChatOpenAI._convert_chunk_to_generation_chunk``
    (``app/infra/llm.py``): on the wire, each streamed chunk that carries a
    reasoning fragment stamps it onto that chunk's own
    ``additional_kwargs["reasoning"]`` — a fresh per-chunk delta, not the
    whole-so-far text. Stock ``GenericFakeChatModel`` only streams
    ``content``, so a programmed ``AIMessage(additional_kwargs={"reasoning":
    ...})`` would lose that key during reconstruction. This override splits
    the programmed reasoning text into several chunks (each carrying only its
    own fragment, arriving before the content chunks — reasoning models finish
    their reasoning delta before the answer) so a test exercises the real
    ``AIMessageChunk`` merge (string concatenation, see
    ``langchain_core.utils._merge.merge_dicts``) and ``message_chunk_to_message``
    conversion, instead of asserting against an already-merged chunk.
    """

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        message = next(self.messages)
        if not isinstance(message, AIMessage):
            message = AIMessage(content=str(message))
        reasoning = message.additional_kwargs.get("reasoning", "")
        content = message.content if isinstance(message.content, str) else ""

        for frag in (f for f in re.split(r"(\s)", reasoning) if f):
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    id=message.id,
                    additional_kwargs={"reasoning": frag},
                )
            )
            if run_manager:
                await run_manager.on_llm_new_token("", chunk=chunk)
            yield chunk
        for token in (t for t in re.split(r"(\s)", content) if t):
            chunk = ChatGenerationChunk(
                message=AIMessageChunk(content=token, id=message.id)
            )
            if run_manager:
                await run_manager.on_llm_new_token(token, chunk=chunk)
            yield chunk
        if not reasoning and not content:
            # Terminal empty chunk so ``generate_from_stream`` has a generation.
            yield ChatGenerationChunk(message=AIMessageChunk(content="", id=message.id))


def reasoning_streaming_fake(
    responses: Iterable[AIMessage | str],
) -> StreamingReasoningFakeChatModel:
    """Replay fake that streams reasoning deltas (for the T1.1 checkpoint probe)."""
    messages: list[AIMessage] = [
        m if isinstance(m, AIMessage) else AIMessage(content=m) for m in responses
    ]
    return StreamingReasoningFakeChatModel(messages=iter(messages))


class RecordingPromptProvider(PromptProvider):
    """Recording stub ``PromptProvider``: records ``get_prompt`` calls + marker.

    Subclasses the concrete ``PromptProvider`` (which is not a Protocol) so it
    types cleanly where one is expected, but overrides ``__init__`` to skip the
    Langfuse/file wiring. The returned string embeds the section slot values so
    composition can be asserted without reaching into private state.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get_prompt(self, name: str, **variables: str) -> str:
        self.calls.append((name, dict(variables)))
        joined = "|".join(f"{k}={v}" for k, v in variables.items())
        return f"PROMPT[{name}]{joined}"

    def get_config(self, name: str) -> dict[str, Any] | None:
        return None


@pytest.fixture
def agent_config() -> AgentConfig:
    return load_agent_config()


@pytest.fixture
def agent_config_no_summarization() -> AgentConfig:
    """Agent config with summarization disabled.

    ``GraphFactory.build`` constructs the summarization client via the real
    ``create_summarization_llm`` (it is not routed through the injectable
    ``model_factory`` seam), which needs live ``Settings``. Disabling it keeps
    factory/runner tests free of a real model client.
    """
    return load_agent_config().model_copy(update={"summarization": None})


@pytest.fixture
def prompt_fragments() -> PromptFragmentsConfig:
    return load_prompt_fragments()


@pytest.fixture
def security_messages() -> SecurityMessages:
    return SecurityMessages()


@pytest.fixture
def stub_prompt_provider() -> RecordingPromptProvider:
    return RecordingPromptProvider()


@pytest.fixture
def checkpointer() -> InMemorySaver:
    """Fresh in-memory checkpointer per test (official LangGraph test pattern)."""
    return InMemorySaver()


@pytest.fixture
def store() -> InMemoryStore:
    """Fresh in-memory store per test (the agent node requires a Store)."""
    return InMemoryStore()


@pytest.fixture
def agent_context() -> AgentContext:
    return AgentContext(project_id="proj-1", user_id="user-1")


# --- tools with an origin and a real guard ------------------------------------


def make_tool(
    name: str,
    result: Any = "ok",
    *,
    origin: ToolOrigin | None = None,
    description: str | None = None,
) -> BaseTool:
    """A fresh tool named ``name`` answering ``result``, stamped with ``origin``.

    Built per call, never at module level: the origin stamp mutates
    ``tool.metadata``, and a shared tool would carry one test's stamp into the
    next. ``result`` may be a string or a list of content blocks (the shape MCP
    tools return); the tool takes any keyword arguments.
    """

    async def _run(**_kwargs: Any) -> Any:
        return result

    tool = StructuredTool.from_function(
        coroutine=_run,
        name=name,
        description=description or f"The {name} tool.",
        args_schema={"type": "object", "properties": {}, "additionalProperties": True},
    )
    if origin is not None:
        stamp_origin(tool, origin)
    return tool


def real_guard(
    classifier: BaseChatModel | None = None,
    *,
    config: SecurityConfig | None = None,
    fail_mode: Literal["deny", "allow"] = "deny",
) -> SecurityGuard:
    """The real ``SecurityGuard`` from the shipped ``security.yaml``.

    ``classifier`` is the fake classifier model; ``None`` builds the guard with
    the defense switched off (signals only, ``classifier_off`` otherwise). No
    input log, no Langfuse, no network.
    """
    settings = Settings(
        llm_defense_enabled=classifier is not None,
        guard_fail_mode=fail_mode,
        guard_input_log_path="",
    )
    return build_security_guard(
        settings=settings,
        security_config=config or load_security_config(),
        prompt_provider=PromptProvider(
            langfuse=None,
            label="local",
            cache_ttl=0,
            prompts_dir=DEFAULT_CONFIGS_DIR / "prompts",
        ),
        classifier_llm=classifier,
    )


def real_security_runtime(
    classifier: BaseChatModel | None = None,
    *,
    builtin_tools: frozenset[str] = frozenset(),
    config: SecurityConfig | None = None,
    fail_mode: Literal["deny", "allow"] = "deny",
) -> SecurityRuntime:
    """A ``SecurityRuntime`` over :func:`real_guard` with the shipped tool policy."""
    cfg = config or load_security_config()
    return SecurityRuntime(
        guard=real_guard(classifier, config=cfg, fail_mode=fail_mode),
        policy=ToolPolicy.from_config(cfg, builtin_tools),
        messages=cfg.messages,
    )


def blocking_answer(reason: str = "not needed for the task") -> dict[str, Any]:
    """A ``tool_call_arg`` classifier answer that refuses the call."""
    return {"reason": reason, "needed_for_task": False, "closed_data": False}


def passing_answer() -> dict[str, Any]:
    """A ``tool_call_arg`` classifier answer that lets the call through."""
    return {"reason": "fits the task", "needed_for_task": True, "closed_data": False}


GraphBuilderFn = Any


@pytest.fixture
def build_compiled_graph(
    agent_config_no_summarization: AgentConfig,
    prompt_fragments: PromptFragmentsConfig,
    security_messages: SecurityMessages,
    checkpointer: InMemorySaver,
    store: InMemoryStore,
) -> GraphBuilderFn:
    """Fixture-factory: build + compile a graph driven by an injected fake model.

    Wraps the real ``build_graph``/``compile_graph`` with the in-memory
    checkpointer + store so each test supplies only the programmed model, tools,
    and optional guard. ``interrupt_after`` exposes the HITL pause point;
    ``security`` replaces the whole runtime (a real guard, a tool policy).
    """

    def _build(
        model: Any,
        *,
        tools: list[Any] | None = None,
        security_guard: Any | None = None,
        interrupt_after: list[str] | None = None,
        security: SecurityRuntime | None = None,
    ) -> CompiledStateGraph[Any, Any, Any, Any]:
        builder = build_graph(
            model=model,
            tools=tools or [],
            agent_config=agent_config_no_summarization,
            prompt_fragments=prompt_fragments,
            security=security
            or security_runtime(security_guard, messages=security_messages),
        )
        if interrupt_after is not None:
            return builder.compile(
                checkpointer=checkpointer,
                store=store,
                interrupt_after=interrupt_after,
            )
        return compile_graph(builder, checkpointer=checkpointer, store=store)

    return _build
