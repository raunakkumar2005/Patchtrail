import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from agent_cli.oss.summaries import (
    PROMPT_VERSION,
    SummarizationConsentRequired,
    SummaryPipeline,
)
from agent_cli.oss.tools import register_summary_tool
from agent_cli.tools import ToolRegistry
from agent_cli.types import LLMEvent, Usage


class SummaryLLM:
    def __init__(self) -> None:
        self.requests = []
        self.calls = 0

    def stream(self, messages, tools):
        self.requests.append((list(messages), list(tools)))
        prompt = messages[-1].content
        self.calls += 1
        if "Summarize this source file" in prompt:
            if self.calls == 1:
                yield LLMEvent(kind="text_delta", text="{invalid")
                yield LLMEvent(
                    kind="usage",
                    usage=Usage(prompt_tokens=20, completion_tokens=2, total_tokens=22),
                )
                return
            payload = {
                "summary": "Loads a sample runner.",
                "responsibilities": ["run sample work"],
                "public_symbols": ["Runner"],
                "entry_points": ["run"],
                "dependencies": ["pkg"],
                "risks": ["none visible"],
                "confidence": "high",
            }
        elif "Summarize a directory" in prompt:
            payload = {
                "summary": "Contains application entry code.",
                "key_files": ["src/app.py"],
                "dependencies": ["pkg"],
                "risks": [],
                "confidence": "medium",
            }
            yield LLMEvent(
                kind="text_delta",
                text="```json\n" + json.dumps(payload) + "\n```",
            )
            yield LLMEvent(
                kind="usage",
                usage=Usage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
            )
            return
        else:
            payload = {
                "summary": "A small Python application.",
                "key_modules": ["src"],
                "dependencies": ["pkg"],
                "risks": [],
                "confidence": "medium",
            }
        yield LLMEvent(kind="text_delta", text=json.dumps(payload))
        yield LLMEvent(
            kind="usage",
            usage=Usage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
        )


def test_summary_pipeline_retries_invalid_json_and_caches_by_blob_and_model(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    (source / "app.py").write_text(
        "from pkg import run\n\n"
        "class Runner:\n"
        "    pass\n\n"
        "def run():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    llm = SummaryLLM()
    usage = []
    console = Console(file=StringIO(), force_terminal=False)
    pipeline = SummaryPipeline(
        llm,
        tmp_path,
        "test-model",
        console=console,
        interval_seconds=0,
        usage_callback=lambda p, c, t: usage.append((p, c, t)),
    )
    module = SimpleNamespace(
        path="src/app.py",
        blob_hash="blob-123",
        symbols=[SimpleNamespace(name="Runner", kind="class", line=3)],
        imports=["pkg"],
    )

    result = pipeline.summarize([module])
    cached_result = pipeline.summarize([module])

    assert result.files[0].summary == "Loads a sample runner."
    assert cached_result.files[0].summary == "Loads a sample runner."
    assert result.directories[0].summary == "Contains application entry code."
    assert result.repository.summary == "A small Python application."
    assert llm.requests
    assert all(not tools for _, tools in llm.requests)
    assert usage
    assert PROMPT_VERSION in {
        "oss-summary-v1"
    }
    with pipeline.db_path.open("rb") as handle:
        assert handle.read(1)


def test_private_summary_requires_confirmation(tmp_path: Path) -> None:
    llm = SummaryLLM()
    pipeline = SummaryPipeline(
        llm,
        tmp_path,
        "test-model",
        console=Console(file=StringIO(), force_terminal=False),
        is_private=True,
        confirm_external_send=lambda: False,
    )

    try:
        pipeline.summarize([])
    except SummarizationConsentRequired as exc:
        assert "not sent" in str(exc)
    else:
        raise AssertionError("Private summarization should require consent.")


def test_summary_tool_accepts_default_arguments(
    tmp_path: Path, monkeypatch
) -> None:
    pipeline = SummaryPipeline(
        SummaryLLM(),
        tmp_path,
        "test-model",
        console=Console(file=StringIO(), force_terminal=False),
        interval_seconds=0,
    )
    expected = {"repository": "sample"}
    monkeypatch.setattr(
        pipeline,
        "summarize",
        lambda modules: SimpleNamespace(to_dict=lambda: expected),
    )
    registry = ToolRegistry(tmp_path)
    register_summary_tool(registry, pipeline)

    result = registry.execute_with_status("OSSSummarize", {})

    assert result.outcome == "success"
    assert json.loads(result.result) == expected
