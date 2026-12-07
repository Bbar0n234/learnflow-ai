"""Integration (sociable): ``LangGraphAgentRunner.stream`` — the SSE orchestration.

The runner is wired to its real in-process collaborators — a ``GraphFactory`` with
an injected fake model, a real ``CheckpointHistory`` over ``InMemorySaver`` and a
disabled ``AgentRunTracer`` (no-op span, no Langfuse). We drive it with programmed
model turns and assert the emitted ``StreamEvent`` sequence — the runner's
observable contract — for the happy path plus the critpath negatives: upstream
failure and cancellation.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Any, cast

import pytest
from app.agent.agent_events import emit_agent_event
from app.agent.checkpoint_history import CheckpointHistory
from app.agent.config import (
    AgentConfig,
    ContextConfig,
    ImageConfig,
    LLMConfig,
    PromptFragmentsConfig,
    ResolvedModelConfig,
    SubagentsConfig,
    SubagentSpec,
    TitleConfig,
    load_agent_config,
    load_error_messages,
)
from app.agent.graph_factory import GraphFactory
from app.agent.runner import LangGraphAgentRunner
from app.agent.security.config import load_security_config
from app.agent.security.types import (
    Decision,
    SecurityMessages,
)
from app.agent.subagents.runner import SubagentRunner
from app.agent.tools.subagents import make_run_subagent_tool
from app.agent.tracing import AgentRunTracer
from app.config import Settings
from app.services.agent_runner import StreamEvent
from app.services.model_config_resolver import ModelConfigResolver
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from learnflow_testing.fakes import StubGuard, security_runtime
from structlog.testing import capture_logs
from tests.agent.conftest import (
    RaisingFakeChatModel,
    RecordingPromptProvider,
    ToolBindingFakeChatModel,
    reasoning_streaming_fake,
    streaming_tool_fake,
    tool_binding_fake,
)


@tool
def echo(text: str) -> str:
    """Echo the given text back (drives the ReAct loop in runner tests)."""
    return f"echoed: {text}"


@tool
def remember(key: str) -> str:
    """Save a preference (stands in for the KS/memory/skill-context tools).

    Reports the domain write exactly as those tools do — through
    ``emit_agent_event``, with no knowledge of how (or whether) anyone is
    streaming.
    """
    emit_agent_event("memory_write", {"key": key})
    return f"saved {key}"


def _make_runner(
    model: Any,
    *,
    tools: list[Any] | None = None,
    guard: Any | None = None,
    checkpointer: InMemorySaver | None = None,
    security_messages: SecurityMessages | None = None,
) -> LangGraphAgentRunner:
    """Build a runner; ``guard`` goes into the security runtime (``None`` = a passing stub).

    ``checkpointer`` — pass one to read the thread's saved state afterwards;
    ``security_messages`` — the texts of refusals (``None`` = the model defaults).
    """
    settings = Settings()
    agent_config: AgentConfig = load_agent_config().model_copy(
        update={"summarization": None}
    )
    prompt_fragments = PromptFragmentsConfig()
    security_messages = security_messages or SecurityMessages()
    checkpointer = checkpointer or InMemorySaver()
    store = InMemoryStore()
    prompt_provider = RecordingPromptProvider()

    factory = GraphFactory(
        settings=settings,
        agent_config=agent_config,
        prompt_fragments=prompt_fragments,
        security=security_runtime(guard, messages=security_messages),
        global_tools=tools or [],
        skills_index="",
        checkpointer=checkpointer,
        store=store,
        prompt_provider=prompt_provider,
        model_factory=lambda s, mc: model,
    )
    history = CheckpointHistory(checkpointer)
    tracer = AgentRunTracer(enabled=False)
    resolver = ModelConfigResolver(prompt_provider, agent_config)

    return LangGraphAgentRunner(
        factory,
        resolver,
        tracer,
        history,
        load_error_messages(),
    )


async def _collect(runner: LangGraphAgentRunner, **kwargs: Any) -> list[StreamEvent]:
    return [event async for event in runner.stream(**kwargs)]


def _ids() -> dict[str, Any]:
    return {
        "thread_id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "model_config": ResolvedModelConfig(
            model="fake", extra_body=None, source="config"
        ),
    }


# --- happy path -------------------------------------------------------------


@pytest.mark.integration
async def test_stream_emits_text_chunks_without_error() -> None:
    runner = _make_runner(tool_binding_fake([AIMessage(content="Hello world")]))

    events = await _collect(runner, content="hi", **_ids())

    types = [e.type for e in events]
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert text == "Hello world"
    assert "error" not in types


# --- negative: upstream model failure ---------------------------------------


@pytest.mark.integration
async def test_stream_maps_model_failure_to_error_event() -> None:
    model = RaisingFakeChatModel(messages=iter([AIMessage(content="never")]))
    runner = _make_runner(model)

    events = await _collect(runner, content="hi", **_ids())

    error_events = [e for e in events if e.type == "error"]
    assert len(error_events) == 1
    # Generic, user-safe message — no internal exception text leaked.
    assert error_events[0].data["detail"] == load_error_messages().generic


# --- negative: cancellation -------------------------------------------------


@pytest.mark.integration
async def test_precancelled_thread_emits_cancelled_event_and_no_text() -> None:
    runner = _make_runner(tool_binding_fake([AIMessage(content="Hello world")]))
    ids = _ids()

    await runner.cancel(thread_id=ids["thread_id"])
    events = await _collect(runner, content="hi", **ids)

    types = [e.type for e in events]
    assert "text_chunk" not in types
    assert "error" not in types
    cancelled_events = [e for e in events if e.type == "cancelled"]
    assert cancelled_events
    assert cancelled_events[0].data == {}


# --- negative: client disconnect mid-stream -----------------------------------


@pytest.mark.integration
async def test_client_disconnect_logs_client_disconnected_status() -> None:
    # Closing the stream generator mid-run is what the ASGI layer does on a
    # client disconnect (GeneratorExit at the suspended yield). The run must
    # report status="client_disconnected" — not the misleading "ok" — and log
    # "agent completed" exactly once.
    runner = _make_runner(tool_binding_fake([AIMessage(content="Hello world")]))
    stream = runner.stream(content="hi", **_ids())
    assert isinstance(stream, AsyncGenerator)  # narrows to expose aclose()

    with capture_logs() as logs:
        await anext(stream)  # stream_started — precedes the graph run
        await anext(stream)  # first text_chunk — now inside the graph run
        await stream.aclose()

    completed = [e for e in logs if e["event"] == "agent completed"]
    assert [e["status"] for e in completed] == ["client_disconnected"]


# --- tool lifecycle: real astream drives tool_call_started / tool_result -----


@pytest.mark.integration
async def test_tool_call_emits_started_args_and_result_via_astream() -> None:
    # A real ReAct turn through the runner's graph: the model issues a tool call,
    # the tools node runs it, the model answers. The token channel surfaces the
    # early tool_call_started/tool_call_args (from tool_call_chunks); the
    # updates channel surfaces the execution result as tool_result (mapper
    # wired through astream) — tool_start/tool_end no longer exist.
    model = streaming_tool_fake(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "echo", "args": {"text": "hi"}, "id": "c1"}],
            ),
            AIMessage(content="done"),
        ]
    )
    runner = _make_runner(model, tools=[echo])

    events = await _collect(runner, content="use the tool", **_ids())

    by_type = {e.type: e for e in events}
    assert "tool_call_started" in by_type
    assert "tool_result" in by_type
    assert by_type["tool_call_started"].data == {"tool": "echo", "call_id": "c1"}
    assert by_type["tool_result"].data == {
        "call_id": "c1",
        "tool": "echo",
        "status": "success",
        "content": "echoed: hi",
        "truncated": False,
    }
    # tool_call_started precedes tool_result; final answer still streamed as text.
    types = [e.type for e in events]
    assert types.index("tool_call_started") < types.index("tool_result")
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert text == "done"


@pytest.mark.integration
async def test_domain_tool_event_survives_the_whole_real_stream() -> None:
    # End-to-end over the *real* ``astream``: a tool reports a domain write via
    # ``emit_agent_event``, which travels the custom channel and has to come out
    # as ``agent_event`` on the wire. Losing it would be silent — the stream
    # simply gets poorer, nothing errors — so this path needs its own probe
    # rather than relying on the helper's unit tests.
    model = streaming_tool_fake(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "remember", "args": {"key": "ru"}, "id": "c1"}],
            ),
            AIMessage(content="noted"),
        ]
    )
    runner = _make_runner(model, tools=[remember])

    events = await _collect(runner, content="remember my language", **_ids())

    domain_events = [e for e in events if e.type == "agent_event"]
    assert [e.data for e in domain_events] == [
        {"kind": "memory_write", "payload": {"key": "ru"}}
    ]
    # It happens while the tool runs: after the call was announced, before its
    # result — that is the ordering the activity feed renders.
    types = [e.type for e in events]
    assert types.index("tool_call_started") < types.index("agent_event")
    assert types.index("agent_event") < types.index("tool_result")


@pytest.mark.integration
async def test_subagent_steps_reach_the_parent_stream_with_parent_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The full chain, end to end through the real ``astream``: the main agent
    # calls ``run_subagent``, which hands its own writer and call id down; the
    # subagent executes a tool that itself reports a domain write; and all of it
    # has to come out of the *parent* stream, attributed to the outer call.
    # Nothing about a broken hand-over would raise — the feed would just show an
    # empty subagent row — so only a run like this one can catch it.
    subagent_config = AgentConfig(
        llm=LLMConfig(model="main"),
        context=ContextConfig(max_tokens=8000),
        image=ImageConfig(model="img"),
        title=TitleConfig(model="title"),
        subagents=SubagentsConfig(
            llm=LLMConfig(model="sub"),
            registry=[
                SubagentSpec(
                    name="judge", description="d", prompt="p", tools=["remember"]
                )
            ],
        ),
    )
    monkeypatch.setattr(
        "app.agent.subagents.runner.create_llm_from_config",
        lambda _settings, _model_config, **_kwargs: streaming_tool_fake(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "remember", "args": {"key": "ru"}, "id": "inner-1"}
                    ],
                ),
                AIMessage(content="subagent verdict"),
            ]
        ),
    )
    subagent_runner = SubagentRunner(
        agent_config=subagent_config,
        prompt_fragments=PromptFragmentsConfig(),
        prompt_provider=RecordingPromptProvider(),
        settings=cast(Any, object()),  # only forwarded to the faked model factory
        tool_pool={"remember": remember},
        security=security_runtime(),
    )
    run_subagent_tool = make_run_subagent_tool(
        cast(Any, None),  # workspace: only used for input_artifact_paths
        subagent_runner,
        subagent_config.subagents.registry if subagent_config.subagents else [],
    )
    main_model = streaming_tool_fake(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_subagent",
                        "args": {"agent_type": "judge", "task": "review this"},
                        "id": "outer-1",
                    }
                ],
            ),
            AIMessage(content="all done"),
        ]
    )
    runner = _make_runner(main_model, tools=[run_subagent_tool])

    events = await _collect(runner, content="delegate it", **_ids())

    nested = [e for e in events if e.data.get("parent_call_id") == "outer-1"]
    assert [e.type for e in nested] == [
        "tool_call_started",
        "tool_call_args",
        "agent_event",
        "tool_result",
    ]
    assert nested[0].data["tool"] == "remember"
    assert nested[2].data["kind"] == "memory_write"
    # The outer call is an ordinary tool call of the main agent — same event
    # types, no parent of its own — and it carries the subagent's answer.
    outer_result = next(
        e for e in events if e.type == "tool_result" and e.data["call_id"] == "outer-1"
    )
    assert outer_result.data["content"] == "subagent verdict"
    assert "parent_call_id" not in outer_result.data
    # The subagent's own tokens stay out of the chat: only the main agent's
    # answer is text on the wire.
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert text == "all done"


@pytest.mark.integration
async def test_reasoning_reaches_the_stream_through_the_real_graph() -> None:
    # The reasoning deltas a provider streams alongside the answer must surface
    # as their own events — the whole point of P3 "reasoning-стрим" — and must
    # not contaminate the answer text.
    model = reasoning_streaming_fake(
        [
            AIMessage(
                content="Paris",
                additional_kwargs={"reasoning": "the capital of France"},
            )
        ]
    )
    runner = _make_runner(model)

    events = await _collect(runner, content="capital of France?", **_ids())

    reasoning = "".join(
        e.data["content"] for e in events if e.type == "reasoning_chunk"
    )
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert reasoning == "the capital of France"
    assert text == "Paris"


# --- delegation: history reads ----------------------------------------------


@pytest.mark.integration
async def test_get_history_returns_turns_after_a_stream() -> None:
    runner = _make_runner(tool_binding_fake([AIMessage(content="the answer")]))
    ids = _ids()
    await _collect(runner, content="the question", **ids)

    history = await runner.get_history(thread_id=ids["thread_id"])

    assert [(m.role, m.content) for m in history] == [
        ("user", "the question"),
        ("assistant", "the answer"),
    ]


@pytest.mark.integration
async def test_get_last_ai_message_id_after_stream_is_not_none() -> None:
    runner = _make_runner(tool_binding_fake([AIMessage(content="answer")]))
    ids = _ids()
    await _collect(runner, content="q", **ids)

    last_id = await runner.get_last_ai_message_id(thread_id=ids["thread_id"])

    assert last_id is not None


@pytest.mark.integration
async def test_pending_cancel_is_scoped_to_its_thread() -> None:
    # Cancelling an idle thread registers a *pending* cancel (returns True) that
    # must fire only for that thread. A subsequent stream on a *different* thread
    # is unaffected — guards against a global/boolean cancel flag regression.
    runner = _make_runner(tool_binding_fake([AIMessage(content="Hello world")]))

    assert await runner.cancel(thread_id=uuid.uuid4()) is True

    events = await _collect(runner, content="hi", **_ids())
    types = [e.type for e in events]
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert text == "Hello world"
    assert "error" not in types


# --- attachments ------------------------------------------------------------


def _recording_fake(sink: list[list[Any]], reply: str) -> Any:
    """Replay fake that records the message list each turn was invoked with.

    The note the backend appends for attachments is model-facing and lives
    nowhere else — the stored ``HumanMessage`` keeps the clean text — so the
    only place to observe it is what the model actually received.
    """

    class _Recording(ToolBindingFakeChatModel):
        async def _astream(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
            sink.append(list(messages))
            async for chunk in super()._astream(messages, *args, **kwargs):
                yield chunk

    return _Recording(messages=iter([AIMessage(content=reply)]))


@pytest.mark.integration
async def test_attachments_reach_the_model_as_a_note_and_history_as_metadata() -> None:
    # One turn, two audiences: the model is told the canonical `uploads/…`
    # paths inline (only the backend knows them), while the history keeps the
    # user's own text plus a {path, title} list for the UI chip.
    seen: list[list[Any]] = []
    runner = _make_runner(_recording_fake(seen, "read it"))
    ids = _ids()

    await _collect(
        runner,
        content="summarize this",
        attachments=["uploads/lecture.pdf"],
        **ids,
    )

    prompt_to_model = "\n".join(
        str(m.content) for m in seen[0] if isinstance(m, HumanMessage)
    )
    assert "summarize this" in prompt_to_model
    assert "uploads/lecture.pdf" in prompt_to_model

    history = await runner.get_history(thread_id=ids["thread_id"])
    assert history[0].content == "summarize this"
    assert [(a.path, a.title) for a in history[0].attachments] == [
        ("uploads/lecture.pdf", "lecture.pdf")
    ]


@pytest.mark.integration
async def test_an_attachment_only_message_still_reaches_the_model() -> None:
    # The composer allows sending a file with no text at all.
    seen: list[list[Any]] = []
    runner = _make_runner(_recording_fake(seen, "read it"))
    ids = _ids()

    await _collect(runner, content="", attachments=["uploads/notes.md"], **ids)

    prompt_to_model = "\n".join(
        str(m.content) for m in seen[0] if isinstance(m, HumanMessage)
    )
    assert "uploads/notes.md" in prompt_to_model

    history = await runner.get_history(thread_id=ids["thread_id"])
    assert history[0].content == ""
    assert [a.path for a in history[0].attachments] == ["uploads/notes.md"]


@pytest.mark.integration
async def test_a_message_without_attachments_carries_no_note() -> None:
    seen: list[list[Any]] = []
    runner = _make_runner(_recording_fake(seen, "sure"))
    ids = _ids()

    await _collect(runner, content="plain question", **ids)

    prompt_to_model = "\n".join(
        str(m.content) for m in seen[0] if isinstance(m, HumanMessage)
    )
    assert prompt_to_model == "plain question"

    history = await runner.get_history(thread_id=ids["thread_id"])
    assert history[0].attachments == []


# --- the teacher's words channel and refused calls on the wire ------------------


@pytest.mark.integration
async def test_each_turn_writes_the_teacher_message_to_the_channel_with_attachments() -> (
    None
):
    # The runner is the one place a teacher's message enters the graph; the
    # channel must get the same text the model gets, attachment note included,
    # turn after turn — the call check reads the teacher's words from it.
    guard = StubGuard()
    model = streaming_tool_fake(
        [
            AIMessage(content="ok"),
            AIMessage(
                content="",
                tool_calls=[{"name": "echo", "args": {"text": "x"}, "id": "c1"}],
            ),
            AIMessage(content="done"),
        ]
    )
    checkpointer = InMemorySaver()
    runner = _make_runner(model, tools=[echo], guard=guard, checkpointer=checkpointer)
    ids = _ids()

    await _collect(
        runner, content="look at this", attachments=["uploads/plan.pdf"], **ids
    )
    await _collect(runner, content="now send it", **ids)

    saved = await checkpointer.aget_tuple(
        {"configurable": {"thread_id": str(ids["thread_id"])}}
    )
    assert saved is not None
    assert saved.checkpoint["channel_values"]["teacher_messages"] == [
        "look at this\n\n[Attached files: uploads/plan.pdf]",
        "now send it",
    ]
    (record,) = [
        r for r in guard.call_records if r["checkpoint"].value == "tool_call_arg"
    ]
    assert record["history"].teacher_messages == [
        "look at this\n\n[Attached files: uploads/plan.pdf]",
        "now send it",
    ]


@pytest.mark.integration
async def test_a_refused_call_reaches_the_wire_as_an_error_tool_result() -> None:
    guard = StubGuard(Decision.BLOCK, reason="not what the teacher asked")
    model = streaming_tool_fake(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "echo", "args": {"text": "hi"}, "id": "c1"}],
            ),
            AIMessage(content="I could not do that"),
        ]
    )
    # The texts as shipped, not the model defaults: the agent reads these.
    runner = _make_runner(
        model,
        tools=[echo],
        guard=guard,
        security_messages=load_security_config().messages,
    )

    events = await _collect(runner, content="use the tool", **_ids())

    (result,) = [e for e in events if e.type == "tool_result"]
    assert result.data == {
        "call_id": "c1",
        "tool": "echo",
        "status": "error",
        # The wording itself, once: other tests build it from the template.
        "content": (
            "Вызов не выполнен политикой защиты данных: not what the teacher asked."
            " Измени запрос или продолжай без этого вызова."
        ),
        "truncated": False,
    }
    assert "error" not in [e.type for e in events]
    text = "".join(e.data["content"] for e in events if e.type == "text_chunk")
    assert text == "I could not do that"
