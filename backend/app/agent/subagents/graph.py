"""Subagent graph builder (subagent-as-tool engine).

Every subagent is a ReAct agent: ``START -> llm -> (tools_condition) ->
tools -> llm -> ... -> END``, built from the same ``ToolNode``/
``tools_condition``/``handle_tool_errors`` building blocks as the main graph
(``app.agent.graph.build_graph``), reused rather than reimplemented. There is
no separate "toolless" form — a run in which the model never emits a tool
call simply ends after one super-step (``tools_condition`` routes to END);
that is a degenerate case of the same graph, not a distinct graph shape.
Every spec resolves a non-empty ``tools`` list — enforced at boot by
``app.main._validate_subagent_tool_pool``, so ``bind_tools`` never sees an
empty list (which OpenAI-compatible APIs reject).

The loop is bounded by ``recursion_limit`` (set by the caller — see
``SubagentRunner.run``), not here: it is invoke-time ``RunnableConfig``, not
a compile-time or graph-construction concern.

System message contract: *only* the spec's own prompt — no
KS/user-memory/skills/compaction sections — context cleanliness is the whole
point of a subagent (see design-brief § "Слоистость"). Of the trust-boundary
wrappers only the ``<tool_output>`` tag applies: tool results are tagged on
the way to the model, while the delegated task is not wrapped in
``<user_message>`` — it is the main agent's text, not the teacher's. Subagent
tool descriptions are
never rendered into the prompt (unlike the main graph's
user-installed-MCP section) — the model sees them the ordinary way, through
``bind_tools``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, SystemMessage, ToolCall, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately, trim_messages
from langchain_core.tools import BaseTool
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from app.agent.config import PromptFragmentsConfig
from app.agent.enforcement.call_check import Delegation, batch_calls
from app.agent.enforcement.denials import is_denial
from app.agent.enforcement.policy import SecurityRuntime
from app.agent.prompt_builder import tag_tool_results
from app.agent.tool_guards import (
    execute_tools_guarded,
    handle_tool_error,
)


def _announcing_denials(
    report: Callable[[ToolMessage], None],
    announce: Callable[[ToolCall], None],
    state: Any,
) -> Callable[[ToolMessage], None]:
    """Report a result, announcing a refused call first.

    A subagent's call is announced by the tool proxy inside ``ToolNode``; a
    refused call never gets there, so the tools node announces it itself —
    the start and the arguments, then the error result — or the feed would
    show a row without arguments.
    """
    messages = state.get("messages") if isinstance(state, dict) else None
    calls = {
        call["id"]: call for call in batch_calls(messages or []) or [] if call.get("id")
    }

    def on_result(message: ToolMessage) -> None:
        call = calls.get(message.tool_call_id)
        if call is not None and is_denial(message):
            announce(call)
        report(message)

    return on_result


def build_subagent_graph(
    model: BaseChatModel,
    system_prompt: str,
    tools: list[BaseTool],
    max_tokens: int,
    *,
    security: SecurityRuntime,
    prompt_fragments: PromptFragmentsConfig,
    delegation: Delegation | None = None,
    report_tool_result: Callable[[ToolMessage], None] | None = None,
    announce_call: Callable[[ToolCall], None] | None = None,
) -> StateGraph[Any, Any, Any, Any]:
    """Build the subagent ReAct ``StateGraph``.

    Tool calls and results go through the same path as in the main graph
    (``app.agent.tool_guards``): a call that sends data out or changes state
    is checked before it runs — against the main thread's teacher's words
    from ``delegation``, with the task as a hint and the documents as a
    source — and a refused one answers the subagent with an error result;
    every result is cleaned of invisible characters, and a poisoned one is
    swapped for the stub from ``security.messages`` while the cycle continues
    (``execute_tools_guarded``, inside the tools node). On the way to the
    model the results are tagged ``<tool_output>`` by ``prompt_fragments``.

    Without ``delegation`` the calls are checked against no teacher's words —
    never against the subagent's own ``HumanMessage``, which is the task.

    ``announce_call`` puts a refused call's start and arguments on the parent
    stream before its result — the proxy that announces ordinary calls never
    sees a refused one.

    ``report_tool_result`` is called with each checked result the moment its
    own call finishes — the hook ``SubagentRunner`` uses to put nested
    ``tool_result`` events on the parent stream. It hangs off this node rather
    than off the tool proxy so that what reaches the user is the same text the
    guard cleared, never the raw one (streaming.md § «Вложенность субагента»).
    """
    bound_model = model.bind_tools(tools)
    call_delegation = delegation if delegation is not None else Delegation()

    async def llm_node(state: MessagesState) -> dict[str, list[BaseMessage]]:
        messages = state["messages"]

        # Safety net for oversized inputs (a large injected document, a large
        # scraped page) — not a compaction step: subagents get no
        # summarization pass, by design (clean-context invariant).
        trimmed = trim_messages(
            messages,
            strategy="last",
            token_counter=count_tokens_approximately,
            max_tokens=max_tokens,
            start_on="human",
            end_on=("human", "tool"),
        )
        system = SystemMessage(content=system_prompt)
        response = await bound_model.ainvoke(
            [system, *tag_tool_results(trimmed, prompt_fragments)]
        )

        return {"messages": [response]}

    tool_node = ToolNode(tools, handle_tool_errors=handle_tool_error)

    async def tools_node(state: MessagesState) -> Any:
        on_result = report_tool_result
        if on_result is not None and announce_call is not None:
            on_result = _announcing_denials(on_result, announce_call, state)
        return await execute_tools_guarded(
            tool_node,
            state,
            security=security,
            tools_by_name=tool_node.tools_by_name,
            on_result=on_result,
            in_subagent=True,
            delegation=call_delegation,
        )

    builder = StateGraph(MessagesState)
    builder.add_node("llm", llm_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "llm")
    builder.add_conditional_edges("llm", tools_condition)
    builder.add_edge("tools", "llm")
    return builder


def compile_subagent_graph(
    builder: StateGraph[Any, Any, Any, Any],
    *,
    checkpointer: Any,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile per-invoke.

    ``checkpointer=False`` (``persistence: none``, v1 default for all specs)
    disables checkpoint inheritance — zero writes to PG. ``checkpointer=None``
    (``persistence: inherit``) makes the subgraph inherit the parent's PG
    checkpointer instead (checkpoints land in the same thread under a
    separate ``checkpoint_ns``); not exercised by any v1 spec.
    """
    return builder.compile(checkpointer=checkpointer)
