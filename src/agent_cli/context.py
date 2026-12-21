import json
from collections.abc import Sequence

from agent_cli.types import Message, ToolSpec


def estimate_text_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def estimate_tokens(
    messages: Sequence[Message], tools: Sequence[ToolSpec] = ()
) -> int:
    material = {
        "messages": [
            {
                "role": message.role,
                "content": message.content,
                "name": message.name,
                "tool_calls": [
                    {"name": call.name, "arguments": call.arguments}
                    for call in message.tool_calls
                ],
            }
            for message in messages
        ],
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            for tool in tools
        ],
    }
    return estimate_text_tokens(json.dumps(material, ensure_ascii=False))


def render_turns(messages: Sequence[Message]) -> str:
    rendered: list[str] = []
    for message in messages:
        if message.role == "system":
            continue
        label = f"{message.role}:{message.name}" if message.name else message.role
        rendered.append(f"{label}\n{message.content}")
        for call in message.tool_calls:
            rendered.append(
                f"assistant tool call {call.name}\n"
                f"{json.dumps(call.arguments, ensure_ascii=False)}"
            )
    return "\n\n".join(rendered)


def group_conversation_turns(messages: Sequence[Message]) -> list[list[Message]]:
    turns: list[list[Message]] = []
    for message in messages:
        if message.role == "system":
            continue
        if message.role == "user":
            turns.append([])
        if not turns:
            turns.append([])
        turns[-1].append(message)
    return turns
