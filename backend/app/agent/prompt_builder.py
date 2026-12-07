"""Builds the system message + trust-boundary wrappers for LLM composition.

Langfuse's template engine supports only string substitution ({{ var }}),
so any conditional logic is done here (in Python) and the resulting section
strings are passed to ``prompt_provider.get_prompt`` as slots.

All XML wrappers and their header texts are sourced from
``configs/prompt_fragments.yaml`` via ``PromptFragmentsConfig`` so they can
be edited without a code change.

Stored messages (in the checkpointer) are kept clean — wrapping happens only
at the LLM composition boundary via ``compose_for_llm``.
"""

from __future__ import annotations

import hashlib
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage

from app.agent.config import PromptFragmentsConfig
from app.agent.enforcement.tool_content import (
    ToolContent,
    frame_text_blocks,
    map_text_blocks,
)


def _wrap_section(fragments: PromptFragmentsConfig, key: str, body: str) -> str:
    pair = fragments.open_close(key)
    if not pair:
        return body
    open_tag, close_tag = pair
    return f"{open_tag}\n{body}\n{close_tag}"


def render_trust_boundary_section(fragments: PromptFragmentsConfig) -> str:
    """The main agent's trust-boundary text; empty when the rule is off."""
    return fragments.trust_boundary.strip()


def render_trust_boundary_subagent_section(fragments: PromptFragmentsConfig) -> str:
    """The subagent's trust-boundary text; empty when the rule is off."""
    return fragments.trust_boundary_subagent.strip()


def render_closed_data_section(fragments: PromptFragmentsConfig) -> str:
    """Closed-data categories under their header; empty when the rule is off.

    Shared by the agent and the subagent: both have outbound tools.
    """
    if not fragments.closed_data:
        return ""
    header = fragments.headers.get("closed_data", "").strip()
    body = f"{header}\n\n{fragments.closed_data}" if header else fragments.closed_data
    return _wrap_section(fragments, "closed_data", body)


def render_custom_instructions_section(
    fragments: PromptFragmentsConfig, content: str
) -> str:
    if not content:
        return ""
    header = fragments.headers.get("custom_instructions", "").strip()
    body = f"{header}\n{content}" if header else content
    return _wrap_section(fragments, "custom_instructions", body)


def render_user_memory_section(fragments: PromptFragmentsConfig, index: str) -> str:
    if not index:
        return ""
    return _wrap_section(fragments, "user_memory", index)


def render_knowledge_sphere_section(
    fragments: PromptFragmentsConfig, index: str
) -> str:
    body = index if index else "(empty)"
    return _wrap_section(fragments, "knowledge_sphere", body)


def render_skills_section(fragments: PromptFragmentsConfig, index: str) -> str:
    if not index:
        return ""
    return _wrap_section(fragments, "available_skills", index)


def render_attachment_note(
    fragments: PromptFragmentsConfig, attachments: list[dict[str, str]]
) -> str:
    """One-line note listing attached-file paths, appended to a user turn's text.

    Model-facing string sourced from config (``headers.attachment_note``,
    same reasoning as the ``document`` XML wrapper's placeholders) — a
    missing template key degrades to a built-in default instead of raising,
    the same graceful-degradation policy ``SubagentRunner._build_input_message``
    applies when the ``document`` wrapper itself is absent. ``attachments``
    is the same ``[{"path": ..., "title": ...}]`` shape stored verbatim in
    ``HumanMessage.additional_kwargs["attachments"]`` (design-brief §
    «Вложения пользователя»); only ``path`` feeds the note — the model reads
    the file itself via ``read_file``/``execute_code``, it doesn't need the
    display title.
    """
    if not attachments:
        return ""
    template = fragments.headers.get("attachment_note", "[Attached files: {paths}]")
    paths = ", ".join(a["path"] for a in attachments)
    return template.format(paths=paths)


def render_user_installed_mcp_section(
    fragments: PromptFragmentsConfig, tools: list[dict[str, str]]
) -> str:
    if not tools:
        return ""
    header = fragments.headers.get("user_installed_mcp", "").strip()
    parts: list[str] = []
    if header:
        parts.append(header)
    for tool in tools:
        description = tool.get("description") or ""
        parts.append(fragments.wrap("untrusted_tool_description", description))
    body = "\n".join(parts)
    return _wrap_section(fragments, "user_installed_mcp_tools", body)


def build_system_message(
    prompt_provider: Any,
    fragments: PromptFragmentsConfig,
    *,
    ks_index: str,
    skills_index: str = "",
    custom_instructions: str = "",
    user_memory_index: str = "",
    user_installed_mcp_tools: list[dict[str, str]] | None = None,
) -> str:
    """Compose the final system-message string via ``PromptProvider``.

    The provider's ``get_prompt`` encapsulates Langfuse-fetch + file-fallback,
    so callers do not need to pass a separate fallback string.
    """
    slots = {
        "trust_boundary_section": render_trust_boundary_section(fragments),
        "closed_data_section": render_closed_data_section(fragments),
        "custom_instructions_section": render_custom_instructions_section(
            fragments, custom_instructions
        ),
        "user_memory_section": render_user_memory_section(fragments, user_memory_index),
        "knowledge_sphere_section": render_knowledge_sphere_section(
            fragments, ks_index
        ),
        "skills_section": render_skills_section(fragments, skills_index),
        "user_installed_mcp_section": render_user_installed_mcp_section(
            fragments, user_installed_mcp_tools or []
        ),
    }
    if prompt_provider is None:
        return ""
    return prompt_provider.get_prompt("system", **slots)


# ---------------- Trust boundary wrappers (composition-only) -----------------


def wrap_user_message(fragments: PromptFragmentsConfig, text: str) -> str:
    return fragments.wrap("user_message", text)


def tool_output_id(tool_call_id: str) -> str:
    """Short id of a result's tag, derived from its call id.

    A page cannot guess it in advance, and it is the same on every model call
    of the thread, so the prompt cache holds.
    """
    return hashlib.sha256(tool_call_id.encode("utf-8")).hexdigest()[:8]


def wrap_tool_output(
    fragments: PromptFragmentsConfig, content: ToolContent, tool_call_id: str
) -> ToolContent:
    """Tag a tool result, keeping a list of content blocks a list.

    Every text block is escaped; the open tag goes before the first text block
    and the close tag after the last. Without a configured ``tool_output``
    wrapper the content passes through unchanged.
    """
    tags = fragments.tags("tool_output", id=tool_output_id(tool_call_id))
    if tags is None:
        return content
    open_tag, close_tag = tags
    escaped = map_text_blocks(
        content, lambda text: fragments.escape("tool_output", text)
    )
    return frame_text_blocks(escaped, f"{open_tag}\n", f"\n{close_tag}")


def compose_for_llm(
    messages: list[BaseMessage], fragments: PromptFragmentsConfig
) -> list[BaseMessage]:
    """Return a NEW list with HumanMessage / ToolMessage wrapped for LLM composition.

    The original list and its elements are not mutated. A tool result keeps
    its ``id``, ``name``, ``status`` and ``additional_kwargs``, so the
    ``add_messages`` reducer keeps its identity guarantees.
    """
    result: list[BaseMessage] = []
    for m in messages:
        if isinstance(m, HumanMessage):
            text = m.content if isinstance(m.content, str) else str(m.content)
            result.append(
                HumanMessage(
                    content=wrap_user_message(fragments, text),
                    id=m.id,
                    additional_kwargs=dict(m.additional_kwargs),
                )
            )
        elif isinstance(m, ToolMessage):
            result.append(_tag_tool_result(m, fragments))
        else:
            result.append(m)
    return result


def tag_tool_results(
    messages: list[BaseMessage], fragments: PromptFragmentsConfig
) -> list[BaseMessage]:
    """Return a NEW list with only the tool results tagged — the subagent's composition.

    The subagent's ``HumanMessage`` is the main agent's delegated task, not the
    teacher's words, so it is not wrapped in ``<user_message>``.
    """
    return [
        _tag_tool_result(m, fragments) if isinstance(m, ToolMessage) else m
        for m in messages
    ]


def _tag_tool_result(
    message: ToolMessage, fragments: PromptFragmentsConfig
) -> ToolMessage:
    return message.model_copy(
        update={
            "content": wrap_tool_output(
                fragments, message.content, message.tool_call_id
            ),
            "additional_kwargs": dict(message.additional_kwargs),
        }
    )
