import json
from types import SimpleNamespace
from pathlib import Path

import httpx

from agent_cli.gemini import GeminiClient
from agent_cli.oss.contribution import ContributionAnalyzer
from agent_cli.oss.tools import (
    register_oss_tools,
    register_prep_tools,
    register_repo_tools,
    register_summary_tool,
)
from agent_cli.tools import ToolRegistry
from agent_cli.types import LLMEvent, Message, ToolCall, ToolSpec, Usage


def test_payload_maps_generic_chat_and_tool_schemas_to_gemini_rest() -> None:
    client = GeminiClient(api_key="test-key")
    try:
        payload = client._make_payload(
            [
                Message(role="system", content="Be concise."),
                Message(role="user", content="What time is it?"),
                Message(
                    role="assistant",
                    content="Checking.",
                    tool_calls=(ToolCall(name="get_time", arguments={}),),
                ),
                Message(role="tool", name="get_time", content="12:30"),
            ],
            [
                ToolSpec(
                    name="get_time",
                    description="Get local time.",
                    parameters={"type": "object", "properties": {}},
                )
            ],
        )
    finally:
        client.close()

    assert payload["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    contents = payload["contents"]
    assert contents[0] == {
        "role": "user",
        "parts": [{"text": "What time is it?"}],
    }
    assert contents[1] == {
        "role": "model",
        "parts": [
            {"text": "Checking."},
            {"functionCall": {"name": "get_time", "args": {}}},
        ],
    }
    assert contents[2] == {
        "role": "user",
        "parts": [
            {
                "functionResponse": {
                    "name": "get_time",
                    "response": {"result": "12:30"},
                }
            }
        ],
    }
    assert payload["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "get_time",
                    "description": "Get local time.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ]
        }
    ]


def test_registered_tool_schemas_are_accepted_by_gemini(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry(tmp_path)
    register_oss_tools(registry, ContributionAnalyzer(tmp_path))
    register_repo_tools(registry, project_root=tmp_path)
    register_summary_tool(
        registry,
        SimpleNamespace(project_root=tmp_path, max_files=500),
    )
    register_prep_tools(registry, project_root=tmp_path)
    client = GeminiClient(api_key="test-key")
    try:
        payload = client._make_payload(
            [Message(role="user", content="Summarize this project.")],
            registry.specs(),
        )
    finally:
        client.close()

    def contains_additional_properties(value: object) -> bool:
        if isinstance(value, dict):
            return "additionalProperties" in value or any(
                contains_additional_properties(item)
                for item in value.values()
            )
        if isinstance(value, list):
            return any(contains_additional_properties(item) for item in value)
        return False

    assert not contains_additional_properties(payload["tools"])


def test_stream_chunk_becomes_adapter_neutral_events() -> None:
    events = list(
        GeminiClient._events_from_chunk(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Now: "},
                                {
                                    "functionCall": {
                                        "name": "get_time",
                                        "args": {},
                                    },
                                    "thoughtSignature": "opaque-signature",
                                },
                            ]
                        }
                    }
                ]
            }
        )
    )

    assert events[0].kind == "text_delta"
    assert events[0].text == "Now: "
    assert events[1].kind == "tool_call"
    assert events[1].tool_call is not None
    assert events[1].tool_call.name == "get_time"
    assert events[1].tool_call.provider_data == {
        "thoughtSignature": "opaque-signature"
    }


def test_stream_chunk_maps_usage_metadata_to_generic_usage_event() -> None:
    events = list(
        GeminiClient._events_from_chunk(
            {
                "usageMetadata": {
                    "promptTokenCount": 17,
                    "candidatesTokenCount": 5,
                    "totalTokenCount": 22,
                },
                "candidates": [
                    {"content": {"parts": [{"text": "hello"}]}}
                ],
            }
        )
    )

    assert events[0] == LLMEvent(
        kind="usage",
        usage=Usage(prompt_tokens=17, completion_tokens=5, total_tokens=22),
    )
    assert events[1].text == "hello"


def test_stream_posts_rest_payload_and_parses_sse() -> None:
    response_chunk = {
        "candidates": [
            {"content": {"parts": [{"text": "Hello from a mocked stream."}]}}
        ]
    }
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            text=f"data: {json.dumps(response_chunk)}\n\n",
        )

    client = GeminiClient(api_key="test-key")
    client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        events = list(
            client.stream(
                [Message(role="user", content="Say hello.")],
                [
                    ToolSpec(
                        name="get_time",
                        description="Get local time.",
                        parameters={"type": "object"},
                    )
                ],
            )
        )
    finally:
        client.close()

    assert requests[0].url.path.endswith(
        "/models/gemini-2.5-flash:streamGenerateContent"
    )
    assert requests[0].url.params["alt"] == "sse"
    assert requests[0].headers["x-goog-api-key"] == "test-key"
    payload = json.loads(requests[0].content)
    assert payload["contents"][0]["parts"][0]["text"] == "Say hello."
    assert events[0].text == "Hello from a mocked stream."


def test_stream_retries_rate_limit(monkeypatch) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429, headers={"Retry-After": "0"}, text="rate limited"
            )
        return httpx.Response(
            200,
            text='data: {"candidates":[{"content":{"parts":[{"text":"ok"}]}}]}\n\n',
        )

    monkeypatch.setattr("agent_cli.gemini.time.sleep", lambda _: None)
    client = GeminiClient(api_key="test-key", max_retries=1)
    client.close()
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        events = list(client.stream([Message(role="user", content="Hello")], []))
    finally:
        client.close()

    assert attempts == 2
    assert events[0].text == "ok"
