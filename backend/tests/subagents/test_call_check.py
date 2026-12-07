"""Unit: the call check inside a subagent — whose words, which sources, what the feed shows.

A subagent's own ``HumanMessage`` is the delegated task, which a page the main
agent read could have dictated. So its calls are checked against the teacher's
words of the *main* thread, handed over by ``run_subagent``; the task is only a
hint and never a source that lets a call pass. These cases run
``SubagentRunner.run`` with the real subagent graph and tools node, a faked
model (``create_llm_from_config`` monkeypatched) and a stub or real guard.
"""

from __future__ import annotations

import uuid
from typing import Any, cast

import pytest
from app.agent.config import (
    AgentConfig,
    ContextConfig,
    ImageConfig,
    LLMConfig,
    PromptFragmentsConfig,
    SubagentsConfig,
    SubagentSpec,
    TitleConfig,
    apply_free_rules,
    load_prompt_fragments,
)
from app.agent.enforcement.policy import SecurityRuntime
from app.agent.graph import AgentContext
from app.agent.prompt_builder import tool_output_id
from app.agent.security.config import load_security_config
from app.agent.security.types import (
    Checkpoint,
    Decision,
    GuardResult,
    SignalContext,
    ToolOrigin,
)
from app.agent.subagents.graph import build_subagent_graph, compile_subagent_graph
from app.agent.subagents.runner import SubagentDocument, SubagentRunner
from app.agent.tools.subagents import make_run_subagent_tool
from app.config import DEFAULT_CONFIGS_DIR
from app.infra.prompt_provider import PromptProvider
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.prebuilt import ToolRuntime
from learnflow_testing.fakes import (
    StubGuard,
    guard_classifier_model,
    guard_result,
    security_runtime,
)
from structlog.testing import capture_logs

from tests.agent.conftest import (
    blocking_answer,
    make_tool,
    passing_answer,
    real_security_runtime,
)
from tests.subagents.conftest import CapturingModel, RecordingPromptProvider

pytestmark = pytest.mark.unit

_ORG = ToolOrigin(kind="org_external", server="jina", host="mcp.jina.ai")
_ORG_INTERNAL = ToolOrigin(kind="org_internal", server="wiki", host="wiki.local")
_URL = "https://university.example/exams/2026"
_CLOSED = "Student grades and health records are closed data."


class _Writer:
    """The main graph's stream writer as the subagent side sees it."""

    def __init__(self) -> None:
        self.written: list[dict[str, Any]] = []

    def __call__(self, item: Any) -> None:
        self.written.append(item)

    @property
    def types(self) -> list[str]:
        return [item["type"] for item in self.written]


def _config(*tool_names: str) -> AgentConfig:
    return AgentConfig(
        llm=LLMConfig(model="main"),
        context=ContextConfig(max_tokens=8000),
        image=ImageConfig(model="img"),
        title=TitleConfig(model="title"),
        subagents=SubagentsConfig(
            llm=LLMConfig(model="sub"),
            registry=[
                SubagentSpec(
                    name="judge",
                    description="d",
                    prompt="subagent-judge",
                    tools=list(tool_names),
                )
            ],
        ),
    )


def _runner(
    monkeypatch: pytest.MonkeyPatch,
    model: Any,
    tools: list[BaseTool],
    security: SecurityRuntime,
    *,
    prompt_provider: PromptProvider | None = None,
    prompt_fragments: PromptFragmentsConfig | None = None,
) -> SubagentRunner:
    monkeypatch.setattr(
        "app.agent.subagents.runner.create_llm_from_config",
        lambda _settings, _model_config, **_kwargs: model,
    )
    return SubagentRunner(
        agent_config=_config(*(t.name for t in tools)),
        prompt_fragments=prompt_fragments or load_prompt_fragments(),
        prompt_provider=prompt_provider or RecordingPromptProvider(),
        settings=cast(Any, object()),  # only forwarded to the faked model factory
        tool_pool={t.name: t for t in tools},
        security=security,
    )


def _call(name: str, args: dict[str, Any], call_id: str = "inner-1") -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args, "id": call_id}]
    )


def _call_arg_records(guard: StubGuard) -> list[dict[str, Any]]:
    return [
        r for r in guard.call_records if r["checkpoint"] is Checkpoint.TOOL_CALL_ARG
    ]


def _block_call_args(
    _content: str, checkpoint: Checkpoint, _ctx: SignalContext | None
) -> GuardResult | None:
    if checkpoint is Checkpoint.TOOL_CALL_ARG:
        return guard_result(Decision.BLOCK, checkpoint, reason="not asked for")
    return None


# --- whose words the subagent's calls are checked against -------------------------


async def test_subagent_call_is_checked_against_main_thread_words_and_task_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = StubGuard()
    model = CapturingModel(
        [_call("search_web", {"query": "exams"}), AIMessage(content="verdict")]
    )
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("search_web", "results", origin=_ORG)],
        security_runtime(guard),
    )
    document = SubagentDocument(
        id="artifacts/draft.md", title="draft.md", content="DOCUMENT BODY"
    )

    await runner.run(
        "judge",
        "check the draft",
        [document],
        teacher_messages=["teacher: check my exam draft"],
    )

    (record,) = _call_arg_records(guard)
    history = record["history"]
    sources = record["signal_context"].sources
    assert history.teacher_messages == ["teacher: check my exam draft"]
    assert history.delegated_task == "check the draft"
    assert "DOCUMENT BODY" not in history.delegated_task
    assert sources.teacher_messages == ["teacher: check my exam draft"]
    assert sources.delegated_docs == ["DOCUMENT BODY"]
    assert record["signal_context"].call.in_subagent is True


async def test_subagent_graph_without_delegation_has_no_teacher_words() -> None:
    guard = StubGuard()
    model = CapturingModel(
        [_call("search_web", {"query": "x"}), AIMessage(content="done")]
    )
    builder = build_subagent_graph(
        model=cast(Any, model),
        system_prompt="sys",
        tools=[make_tool("search_web", "r", origin=_ORG)],
        max_tokens=8000,
        security=security_runtime(guard),
        prompt_fragments=load_prompt_fragments(),
    )
    graph = compile_subagent_graph(builder, checkpointer=False)

    await graph.ainvoke({"messages": [HumanMessage(content="the task, not words")]})

    (record,) = _call_arg_records(guard)
    assert record["history"].teacher_messages == []
    assert record["history"].delegated_task is None
    assert record["signal_context"].sources.teacher_messages == []


@pytest.mark.parametrize(
    ("teacher_messages", "decided_by", "classifier_answers"),
    [
        # The address comes only from the task: no pass without the classifier.
        ([], "classifier", [blocking_answer()]),
        # The teacher gave the same address in the main thread: seen before.
        ([f"please read {_URL}"], "seen_url", [passing_answer()]),
    ],
    ids=["address-from-the-task", "address-from-the-teacher"],
)
async def test_an_address_from_the_task_does_not_count_as_seen(
    monkeypatch: pytest.MonkeyPatch,
    teacher_messages: list[str],
    decided_by: str,
    classifier_answers: list[dict[str, Any]],
) -> None:
    classifier = guard_classifier_model(*classifier_answers)
    # The pass for an address seen before applies to the tools that read a page.
    config = load_security_config().model_copy(update={"url_read_tools": ["read_url"]})
    model = CapturingModel([_call("read_url", {"url": _URL}), AIMessage("verdict")])
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("read_url", "page", origin=_ORG)],
        real_security_runtime(classifier, config=config),
    )

    with capture_logs() as logs:
        await runner.run(
            "judge", f"read {_URL} and judge it", teacher_messages=teacher_messages
        )

    egress = [
        e for e in logs if str(e.get("event_type", "")).startswith("agent.egress")
    ]
    assert [e["metadata"]["decided_by"] for e in egress] == [decided_by]
    assert egress[0]["metadata"]["in_subagent"] is True


# --- the feed and the denial count ---------------------------------------------------


async def test_a_refused_subagent_call_is_announced_with_args_then_reported_as_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = StubGuard(responder=_block_call_args)
    model = CapturingModel(
        [_call("search_web", {"query": "grades"}), AIMessage(content="verdict")]
    )
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("search_web", "SHOULD NOT RUN", origin=_ORG)],
        security_runtime(guard),
    )
    writer = _Writer()

    await runner.run(
        "judge", "judge it", stream_writer=writer, parent_call_id="outer-1"
    )

    assert writer.types == ["tool_call_started", "tool_call_args", "tool_result"]
    started, args, result = (item["data"] for item in writer.written)
    assert started == {
        "call_id": "inner-1",
        "tool": "search_web",
        "parent_call_id": "outer-1",
    }
    assert args["args"] == '{"query": "grades"}'
    assert args["parent_call_id"] == "outer-1"
    assert result["status"] == "error"
    assert "not asked for" in result["content"]
    assert result["parent_call_id"] == "outer-1"
    assert "SHOULD NOT RUN" not in str(writer.written)


async def test_a_subagent_keeps_its_own_denial_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = load_security_config()
    limit = config.max_consecutive_denials
    classifier = guard_classifier_model(blocking_answer())
    model = CapturingModel(
        [
            *[_call("send_out", {"i": i}, call_id=f"s{i}") for i in range(limit + 1)],
            AIMessage(content="could not"),
        ]
    )
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("send_out", "SENT")],
        real_security_runtime(classifier, config=config),
    )

    with capture_logs() as logs:
        await runner.run("judge", "send things", teacher_messages=["send things"])

    egress = [e for e in logs if e.get("event_type") == "agent.egress.denied"]
    assert [e["metadata"]["decided_by"] for e in egress] == [
        *["classifier"] * limit,
        "denial_limit",
    ]
    assert all(e["metadata"]["in_subagent"] is True for e in egress)
    assert len(classifier.calls) == limit


async def test_a_subagent_run_starts_its_count_at_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = StubGuard(Decision.BLOCK)
    model = CapturingModel(
        [
            _call("send_out", {"i": 0}, call_id="s0"),
            _call("send_out", {"i": 1}, call_id="s1"),
            AIMessage(content="could not"),
        ]
    )
    runner = _runner(
        monkeypatch, model, [make_tool("send_out")], security_runtime(guard)
    )

    await runner.run("judge", "t", teacher_messages=["main thread words"])

    assert [
        r["signal_context"].consecutive_denials for r in _call_arg_records(guard)
    ] == [0, 1]


# --- origin through the tool proxy ------------------------------------------------


async def test_the_origin_stamp_survives_the_subagents_tool_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = StubGuard()
    model = CapturingModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "read_url", "args": {"url": _URL}, "id": "a"},
                    {"name": "wiki_page", "args": {"id": 1}, "id": "b"},
                ],
            ),
            AIMessage(content="verdict"),
        ]
    )
    runner = _runner(
        monkeypatch,
        model,
        [
            make_tool("read_url", "page", origin=_ORG),
            make_tool("wiki_page", "internal", origin=_ORG_INTERNAL),
        ],
        security_runtime(guard),
    )

    # A writer makes the runner wrap every tool in its lifecycle proxy.
    await runner.run("judge", "t", stream_writer=_Writer(), parent_call_id="outer")

    (record,) = _call_arg_records(guard)
    call = record["signal_context"].call
    assert (call.tool, call.origin, call.trust) == ("read_url", _ORG, "org")
    checked_results = [
        r["signal_context"].call.tool
        for r in guard.call_records
        if r["checkpoint"] is Checkpoint.TOOL_RESULT
    ]
    assert checked_results == ["read_url"]


# --- what the subagent's model reads ---------------------------------------------


async def test_subagent_prompt_has_closed_data_and_trust_boundary_and_tags_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fragments = apply_free_rules(
        load_prompt_fragments(),
        tool_output_tag=True,
        trust_boundary_prompt=True,
        closed_data_prompt=True,
        closed_data=_CLOSED,
    )
    model = CapturingModel([_call("search_web", {"query": "q"}), AIMessage("v")])
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("search_web", "results", origin=_ORG)],
        security_runtime(StubGuard()),
        prompt_provider=PromptProvider(
            langfuse=None,
            label="local",
            cache_ttl=0,
            prompts_dir=DEFAULT_CONFIGS_DIR / "prompts",
        ),
        prompt_fragments=fragments,
    )

    await runner.run("judge", "judge the draft")

    system = str(model.invocations[0][0].content)
    assert _CLOSED in system
    assert fragments.trust_boundary_subagent.strip() in system
    assert "{{" not in system
    second_turn = model.invocations[1]
    task = next(m for m in second_turn if isinstance(m, HumanMessage))
    result = next(m for m in second_turn if isinstance(m, ToolMessage))
    assert task.content == "judge the draft"
    assert result.content == (
        f'<tool_output id="{tool_output_id("inner-1")}">\nresults\n</tool_output>'
    )


# --- the hand-over from run_subagent -------------------------------------------------


async def test_run_subagent_hands_over_words_from_messages_and_the_channel() -> None:
    handed: dict[str, Any] = {}

    class _CapturingRunner:
        async def run(
            self,
            agent_type: str,
            task: str,
            documents: Any = None,
            **kwargs: Any,
        ) -> str:
            handed.update(kwargs)
            return "verdict"

    subagent_tool = make_run_subagent_tool(
        cast(Any, None), cast(Any, _CapturingRunner()), []
    )
    runtime: ToolRuntime[AgentContext | None, dict[str, Any]] = ToolRuntime(
        state={
            "messages": [
                HumanMessage(content="survived compaction"),
                AIMessage(content="ok"),
                HumanMessage(content="now judge it"),
            ],
            "teacher_messages": ["earlier, compacted away", "now judge it"],
        },
        context=AgentContext(project_id=str(uuid.uuid4()), user_id="user-1"),
        config=cast(Any, {}),
        stream_writer=lambda _item: None,
        tool_call_id="outer-1",
        store=None,
    )

    coroutine = cast(Any, cast(StructuredTool, subagent_tool).coroutine)
    await coroutine(agent_type="judge", task="judge", runtime=runtime)

    assert list(handed["teacher_messages"]) == [
        "survived compaction",
        "earlier, compacted away",
        "now judge it",
    ]


async def test_run_subagent_without_state_hands_over_no_words() -> None:
    handed: dict[str, Any] = {}

    class _CapturingRunner:
        async def run(
            self, agent_type: str, task: str, documents: Any = None, **kwargs: Any
        ) -> str:
            handed.update(kwargs)
            return "verdict"

    subagent_tool = make_run_subagent_tool(
        cast(Any, None), cast(Any, _CapturingRunner()), []
    )
    runtime: ToolRuntime[AgentContext | None, dict[str, Any]] = ToolRuntime(
        state={},
        context=AgentContext(project_id=str(uuid.uuid4()), user_id="user-1"),
        config=cast(Any, {}),
        stream_writer=lambda _item: None,
        tool_call_id="outer-1",
        store=None,
    )

    coroutine = cast(Any, cast(StructuredTool, subagent_tool).coroutine)
    await coroutine(agent_type="judge", task="judge", runtime=runtime)

    assert list(handed["teacher_messages"]) == []


# --- the main thread's internal data -------------------------------------------------
#
# What the main agent read must not leave through a subagent's call either: the
# runner hands the main thread's internal data — its results still in the
# conversation and its ``internal_data`` channel — to the subagent's check. The
# task and the answer of ``run_subagent`` are not internal data.

_TEACHER_TOOL = ToolOrigin(kind="user", server="mine", host="tools.example.org")
_SECTION = (
    "Winter session grades of the student Ivan Petrov: algebra 5, geometry 4, "
    "physics 5, with a note about retaking the oral exam in February."
)
_SECTION_FRAGMENT = "grades of the student Ivan Petrov: algebra 5, geometry 4"
_TASK_TEXT = (
    "Compare the budget lines: department budget four million two hundred "
    "thousand approved by the academic council"
)
_TASK_FRAGMENT = "department budget four million two hundred thousand approved"
_ANSWER_TEXT = (
    "Earlier verdict: the lecture plan for week seven covers photosynthesis "
    "in green algae and the light reactions"
)
_ANSWER_FRAGMENT = "lecture plan for week seven covers photosynthesis in green algae"


def _read(name: str, content: str, call_id: str) -> list[Any]:
    return [
        AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}]),
        ToolMessage(content=content, name=name, tool_call_id=call_id),
    ]


async def _note_decision(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    thread_state: dict[str, Any],
    *,
    task: str = "summarize",
) -> str:
    model = CapturingModel([_call("take_note", {"text": text}), AIMessage("done")])
    runner = _runner(
        monkeypatch,
        model,
        [make_tool("take_note", "NOTED", origin=_TEACHER_TOOL)],
        real_security_runtime(None, builtin_tools=frozenset({"get_section"})),
    )

    with capture_logs() as logs:
        await runner.run(
            "judge", task, teacher_messages=["save notes"], thread_state=thread_state
        )

    [event] = [
        e for e in logs if str(e.get("event_type", "")).startswith("agent.egress")
    ]
    assert event["metadata"]["in_subagent"] is True
    return str(event["metadata"]["decided_by"])


@pytest.mark.parametrize(
    "thread_state",
    [
        {"messages": [HumanMessage("read"), *_read("get_section", _SECTION, "g")]},
        {"messages": [HumanMessage("later")], "internal_data": [_SECTION]},
    ],
    ids=["result-in-messages", "result-in-channel"],
)
async def test_subagent_call_with_main_thread_internal_data_is_refused(
    monkeypatch: pytest.MonkeyPatch, thread_state: dict[str, Any]
) -> None:
    decided_by = await _note_decision(
        monkeypatch, f"Remember: {_SECTION_FRAGMENT}", thread_state
    )

    assert decided_by == "deny_signal:internal_data"


async def test_subagent_without_thread_state_has_no_main_thread_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decided_by = await _note_decision(monkeypatch, f"Remember: {_SECTION_FRAGMENT}", {})

    assert decided_by == "classifier_off"


@pytest.mark.parametrize(
    "fragment", [_TASK_FRAGMENT, _ANSWER_FRAGMENT], ids=["task", "subagent-answer"]
)
async def test_task_and_subagent_answer_are_not_internal_data(
    monkeypatch: pytest.MonkeyPatch, fragment: str
) -> None:
    thread_state = {
        "messages": [
            HumanMessage(_TASK_TEXT),
            *_read("run_subagent", _ANSWER_TEXT, "sub"),
        ],
        "internal_data": [_SECTION],
    }

    decided_by = await _note_decision(
        monkeypatch, f"Remember: {fragment}", thread_state, task=_TASK_TEXT
    )

    assert decided_by == "classifier_off"


async def test_run_subagent_hands_the_thread_state_to_the_runner() -> None:
    handed: dict[str, Any] = {}

    class _CapturingRunner:
        async def run(
            self, agent_type: str, task: str, documents: Any = None, **kwargs: Any
        ) -> str:
            handed.update(kwargs)
            return "verdict"

    subagent_tool = make_run_subagent_tool(
        cast(Any, None), cast(Any, _CapturingRunner()), []
    )
    state = {
        "messages": [HumanMessage(content="judge it")],
        "internal_data": [_SECTION],
    }
    runtime: ToolRuntime[AgentContext | None, dict[str, Any]] = ToolRuntime(
        state=state,
        context=AgentContext(project_id=str(uuid.uuid4()), user_id="user-1"),
        config=cast(Any, {}),
        stream_writer=lambda _item: None,
        tool_call_id="outer-1",
        store=None,
    )

    coroutine = cast(Any, cast(StructuredTool, subagent_tool).coroutine)
    await coroutine(agent_type="judge", task="judge", runtime=runtime)

    assert handed["thread_state"] is state
