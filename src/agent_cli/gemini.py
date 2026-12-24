import json
import os
import sys
import time
from collections.abc import Iterator, Sequence
from typing import Any

import httpx

from agent_cli.llm import LLMError
from agent_cli.types import LLMEvent, Message, ToolSpec, ToolCall, Usage

API_KEY_HELP = """\
Asking questions and /oss summarize need a Gemini API key.

1. Create a free key: https://aistudio.google.com/app/apikey
2. Exit, then set it in your terminal:
     PowerShell:   $env:GEMINI_API_KEY = "your-key"
     macOS/Linux:  export GEMINI_API_KEY="your-key"
3. Run patchtrail again.

The other /oss commands work without a key."""


class MissingKeyClient:
    """Stands in for the model until the user sets an API key."""

    def close(self) -> None:
        pass

    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        raise LLMError(API_KEY_HELP)


class GeminiClient:
    """Direct REST adapter for Gemini's streaming generateContent endpoint."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-2.5-flash",
        *,
        debug: bool = False,
        max_retries: int = 2,
        timeout: float = 60.0,
    ) -> None:
        if not api_key:
            raise ValueError("A Gemini API key is required.")
        if max_retries < 0:
            raise ValueError("max_retries cannot be negative.")
        self.api_key = api_key
        self.model = model
        self.debug = debug
        self.max_retries = max_retries
        self._client = httpx.Client(timeout=timeout)

    @classmethod
    def from_environment(
        cls, *, debug: bool = False
    ) -> "GeminiClient | MissingKeyClient":
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return MissingKeyClient()
        return cls(
            api_key=api_key,
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            debug=debug,
        )

    def close(self) -> None:
        self._client.close()

    def stream(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> Iterator[LLMEvent]:
        payload = self._make_payload(messages, tools)
        url = (
            "https://generativelanguage.googleapis.com/v1beta/"
            f"models/{self.model}:streamGenerateContent?alt=sse"
        )
        headers = {"x-goog-api-key": self.api_key}

        for attempt in range(self.max_retries + 1):
            emitted_event = False
            try:
                with self._client.stream(
                    "POST", url, headers=headers, json=payload
                ) as response:
                    if self.debug:
                        self._debug_json("Gemini request", payload)

                    if response.is_error:
                        body = response.read().decode("utf-8", errors="replace")
                        if self._should_retry(response.status_code, attempt):
                            self._wait_before_retry(response, attempt)
                            continue
                        raise LLMError(
                            f"Gemini returned HTTP {response.status_code}: "
                            f"{self._error_detail(body)}"
                        )

                    for line in response.iter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw_json = line[len("data:") :].strip()
                        if raw_json == "[DONE]":
                            break
                        if self.debug:
                            self._debug_json("Gemini response chunk", raw_json)
                        try:
                            chunk = json.loads(raw_json)
                        except json.JSONDecodeError as exc:
                            raise LLMError(
                                f"Gemini sent malformed stream JSON: {raw_json}"
                            ) from exc
                        for event in self._events_from_chunk(chunk):
                            emitted_event = True
                            yield event
                    return
            except httpx.TransportError as exc:
                # Includes timeouts, refused connections, and dropped streams.
                if emitted_event or attempt >= self.max_retries:
                    detail = str(exc) or type(exc).__name__
                    raise LLMError(f"Gemini network request failed: {detail}") from exc
                time.sleep(2**attempt)
            except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
                raise LLMError(f"Gemini request failed: {exc}") from exc

        raise LLMError("Gemini request ended without a response.")

    @staticmethod
    def _error_detail(body: str) -> str:
        """Prefer Google's own message to the whole JSON response."""
        try:
            message = json.loads(body)["error"]["message"]
        except (KeyError, TypeError, ValueError):
            return body
        return str(message) or body

    def _make_payload(
        self, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> dict[str, object]:
        system_text = "\n\n".join(
            message.content for message in messages if message.role == "system"
        )
        contents: list[dict[str, object]] = []
        previous_role = ""
        for message in messages:
            if message.role == "system":
                continue
            content = self._to_gemini_content(message)
            if message.role == "tool" and previous_role == "tool":
                # Gemini expects all results of one parallel call in one turn.
                contents[-1]["parts"].extend(content["parts"])  # type: ignore
            else:
                contents.append(content)
            previous_role = message.role
        payload: dict[str, object] = {"contents": contents}
        if system_text:
            payload["systemInstruction"] = {"parts": [{"text": system_text}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parameters": tool.parameters,
                        }
                        for tool in tools
                    ]
                }
            ]
        return payload

    @staticmethod
    def _to_gemini_content(message: Message) -> dict[str, object]:
        if message.role == "tool":
            if not message.name:
                raise LLMError("Tool result message is missing its tool name.")
            return {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "name": message.name,
                            "response": {"result": message.content},
                        }
                    }
                ],
            }

        parts: list[dict[str, Any]] = []
        if message.content:
            parts.append({"text": message.content})
        for call in message.tool_calls:
            function_call: dict[str, object] = {
                "name": call.name,
                "args": call.arguments,
            }
            parts.append({"functionCall": function_call, **(call.provider_data or {})})
        if not parts:
            raise LLMError(f"Cannot send an empty {message.role} message to Gemini.")
        return {
            "role": "model" if message.role == "assistant" else "user",
            "parts": parts,
        }

    @staticmethod
    def _events_from_chunk(chunk: object) -> Iterator[LLMEvent]:
        if not isinstance(chunk, dict):
            raise LLMError("Gemini stream chunk must be a JSON object.")
        usage_metadata = chunk.get("usageMetadata")
        saw_usage = False
        if isinstance(usage_metadata, dict):
            usage = Usage(
                prompt_tokens=GeminiClient._optional_int(
                    usage_metadata.get("promptTokenCount")
                ),
                completion_tokens=GeminiClient._optional_int(
                    usage_metadata.get("candidatesTokenCount")
                ),
                total_tokens=GeminiClient._optional_int(
                    usage_metadata.get("totalTokenCount")
                ),
            )
            yield LLMEvent(kind="usage", usage=usage)
            saw_usage = True
        candidates = chunk.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            feedback = chunk.get("promptFeedback")
            if isinstance(feedback, dict) and feedback.get("blockReason"):
                raise LLMError(
                    f"Gemini blocked the request: {feedback['blockReason']}."
                )
            if saw_usage:
                return
            raise LLMError(f"Gemini response did not contain a candidate: {feedback}")
        candidate = candidates[0]
        if not isinstance(candidate, dict):
            raise LLMError("Gemini candidate must be a JSON object.")
        content = candidate.get("content", {})
        if not isinstance(content, dict):
            raise LLMError("Gemini candidate content must be a JSON object.")
        parts = content.get("parts", [])
        if not isinstance(parts, list):
            raise LLMError("Gemini candidate parts must be a JSON array.")

        for part in parts:
            if not isinstance(part, dict):
                raise LLMError("Gemini response part must be a JSON object.")
            text = part.get("text")
            if isinstance(text, str) and text:
                yield LLMEvent(kind="text_delta", text=text)
            function_call = part.get("functionCall")
            if function_call is not None:
                if not isinstance(function_call, dict):
                    raise LLMError("Gemini functionCall must be a JSON object.")
                name = function_call.get("name")
                if not isinstance(name, str) or not name:
                    raise LLMError("Gemini functionCall is missing a name.")
                provider_data = {
                    key: part[key]
                    for key in ("thoughtSignature", "thought_signature")
                    if key in part
                }
                yield LLMEvent(
                    kind="tool_call",
                    tool_call=ToolCall(
                        name=name,
                        arguments=function_call.get("args"),
                        provider_data=provider_data or None,
                    ),
                )

        finish_reason = candidate.get("finishReason")
        if isinstance(finish_reason, str) and finish_reason:
            yield LLMEvent(kind="finish", finish_reason=finish_reason)

    @staticmethod
    def _optional_int(value: object) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    def _should_retry(self, status_code: int, attempt: int) -> bool:
        return attempt < self.max_retries and (
            status_code == 429 or 500 <= status_code < 600
        )

    @staticmethod
    def _wait_before_retry(response: httpx.Response, attempt: int) -> None:
        retry_after = response.headers.get("Retry-After")
        try:
            delay = float(retry_after) if retry_after else 2**attempt
        except ValueError:
            delay = 2**attempt
        time.sleep(min(max(delay, 0), 30))

    @staticmethod
    def _debug_json(label: str, value: object) -> None:
        rendered = (
            value if isinstance(value, str) else json.dumps(value, indent=2)
        )
        print(f"\n--- {label} ---\n{rendered}", file=sys.stderr)
