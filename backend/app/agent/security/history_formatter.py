import re

from app.agent.security.types import GuardHistory

# Names of the envelope blocks the classifier reads. Inside data, an opening
# or closing tag with one of these names is escaped, so text under check can
# neither close its own block nor fake another one.
_BLOCK_TAG = re.compile(
    r"<(?=\s*/?\s*(?:teacher_messages|message|delegated_task|code_facts"
    r"|checked_content\w*|decoded_text\w*)\b)",
    re.IGNORECASE,
)


def escape_block_tags(text: str) -> str:
    """Neutralise envelope block tags inside data (``<`` → ``&lt;``)."""
    return _BLOCK_TAG.sub("&lt;", text)


def _tail(messages: list[str], max_chars: int) -> list[str]:
    """The latest messages that fit in ``max_chars``, oldest first.

    The oldest message that does not fit whole is cut from its start: the end
    of what the teacher said last is what a check needs most.
    """
    kept: list[str] = []
    budget = max_chars
    for message in reversed(messages):
        if budget <= 0:
            break
        if len(message) > budget:
            kept.append(message[-budget:])
            break
        kept.append(message)
        budget -= len(message)
    kept.reverse()
    return kept


def format_for_classifier(history: GuardHistory, max_chars: int) -> str:
    """Render the teacher's messages and the delegated task as marked blocks.

    Empty when there is nothing to show.
    """
    sections: list[str] = []
    messages = _tail(history.teacher_messages, max_chars)
    if messages:
        inner = "\n".join(
            f"<message>\n{escape_block_tags(text)}\n</message>" for text in messages
        )
        sections.append(f"<teacher_messages>\n{inner}\n</teacher_messages>")
    if history.delegated_task:
        sections.append(
            "<delegated_task>\n"
            f"{escape_block_tags(history.delegated_task)}\n"
            "</delegated_task>"
        )
    return "\n".join(sections)
