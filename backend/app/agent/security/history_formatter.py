from app.agent.security.types import GuardHistory

DEFAULT_HISTORY_CHARS = 8000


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


def format_for_classifier(
    history: GuardHistory, max_chars: int = DEFAULT_HISTORY_CHARS
) -> str:
    """Render the teacher's messages and the delegated task as marked blocks.

    Empty when there is nothing to show.
    """
    sections: list[str] = []
    messages = _tail(history.teacher_messages, max_chars)
    if messages:
        inner = "\n".join(f"<message>\n{text}\n</message>" for text in messages)
        sections.append(f"<teacher_messages>\n{inner}\n</teacher_messages>")
    if history.delegated_task:
        sections.append(
            f"<delegated_task>\n{history.delegated_task}\n</delegated_task>"
        )
    return "\n".join(sections)
