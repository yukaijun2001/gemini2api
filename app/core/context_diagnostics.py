"""Content-free diagnostics for prompts still over the worker limit."""

import logging

from app.core.responses_protocol import parse_responses_input
from app.utils.prompt import build_prompt_from_messages, last_user_text

logger = logging.getLogger(__name__)


def _dict_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def context_overflow(
    message: str,
    *,
    prompt: str,
    items: list[dict],
    tools: list[dict] | None,
    instructions: str | None = None,
    responses: bool = False,
    threshold: int = 0,
    max_chars: int | None = None,
) -> str:
    """Append counts for the effective turn, never the original request or its contents."""
    if not isinstance(prompt, str) or not prompt or not _dict_list(items):
        return message
    if tools is not None and not _dict_list(tools):
        return message
    if instructions is not None and not isinstance(instructions, str):
        return message

    try:
        # Match prepare_context: Responses labels calls while converting items;
        # Chat only labels batches with more than one call in the transcript.
        parallel = sum(len(i["tool_calls"]) for i in items if isinstance(i.get("tool_calls"), list)) > 1
        if responses:
            messages = parse_responses_input(items, instructions, correlate_calls=True)
        elif instructions:
            messages = [{"role": "system", "content": instructions}, *items]
        else:
            messages = items
        history = build_prompt_from_messages(messages, correlate_calls=parallel)

        # A native continuation may send just the latest turn. Don't attribute
        # an arbitrary difference to tools. Measure the actual prefix rather
        # than rebuilding the unshortened catalog or guessing tool_choice.
        if not prompt.endswith(history):
            return message
        prefix = len(prompt) - len(history)
        if tools:
            if not prompt.startswith("You have access to the following tools:\n") or not prompt.endswith(
                "\n\nUser message: ", 0, prefix
            ):
                return message
        elif prefix:
            return message

        rules = [m for m in messages if m.get("role") in ("system", "developer")]
        system = len(build_prompt_from_messages(rules, correlate_calls=parallel))
        latest = len(last_user_text(messages))
    except (TypeError, ValueError, RecursionError):
        # Malformed nested arguments must not mask the original validation error.
        return message

    other = len(history) - system - latest
    hints = [
        (prefix, "disable unused plugins/MCP servers or simplify tool schemas"),
        (system, "reduce workspace instructions or developer messages"),
        (latest, "reduce attached text or split the latest message"),
        (other, "trim older messages or large tool results" if threshold else "enable compaction or trim history"),
    ]
    # A giant catalog may dwarf the system block, but removing every tool
    # still cannot fix instructions and current input that alone exceed the cap.
    if max_chars and system + latest > max_chars:
        hints = hints[1:3]
    hint = max(hints, key=lambda item: item[0])[1]
    count = len(tools or [])
    logger.warning(
        "Agent input exceeds limit: total_chars=%d messages_chars=%d instructions_chars=%d "
        "latest_user_chars=%d tool_prefix_chars=%d tools=%d threshold=%d",
        len(prompt),
        len(history),
        system,
        latest,
        prefix,
        count,
        threshold,
    )
    return (
        f"{message}. Characters: messages={len(history)} (system/developer~{system}, latest user~{latest}), "
        f"tool prefix={prefix} ({count} tool{'s' if count != 1 else ''}). Hint: {hint}."
    )
