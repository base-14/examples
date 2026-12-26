"""The OpenAI Agents path end to end through both GenAI instrumentations: the model calls go
through the OpenAI client to a mock `/v1` endpoint, as they reach Ollama in the app."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from agents import OpenAIChatCompletionsModel
from openai import AsyncOpenAI
from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
from opentelemetry.instrumentation.genai.openai_agents import OpenAIAgentsInstrumentor
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.util.genai.types import ContentCapturingMode

from filing_analyst.frameworks.openai_agents import WORKFLOW_NAME, OpenAIAgentsFramework
from filing_analyst.telemetry import (
    CAPTURE_CONTENT_VARIABLE,
    CONTENT_LIMITS,
    DETAILS_EVENT,
    build_logger_provider,
    build_resource,
)
from filing_analyst.tools import ToolContext
from filing_analyst.verifier import ToolResultCollector
from tests.agent_support import GOOD_ANSWER, LOOKUP, Call, Say, Turn, config
from tests.agent_support import request as question_request
from tests.metric_capture import delta_points
from tests.sec_support import FakeClock, RecordingHandler, sec_client
from tests.span_capture import captured_spans, named
from tests.test_tools import FRAME
from tests.tools_support import WORKIVA, MemoryFacts


ANSWER = Call("FilingAnswer", GOOD_ANSWER)
PII_VALUES = ("jane.doe@example.com", "10.20.30.40")
PII_LOOKUP = Call(
    "query_facts",
    {"concept": "net_income for jane.doe@example.com at 10.20.30.40", "fiscal_year_from": 2019},
)
INPUT_TOKENS = 100
OUTPUT_TOKENS = 20
REPLACED_METRICS = (
    "gen_ai.client.token.usage",
    "gen_ai.client.operation.duration",
    "gen_ai.invoke_workflow.duration",
)
UNAVAILABLE = 503


class ChatServer:
    """Answers each chat completion request with the next turn, a tool call or a message."""

    def __init__(self, turns: list[Turn], output_tokens: int = OUTPUT_TOKENS) -> None:
        self.turns = list(turns)
        self.output_tokens = output_tokens
        self.calls = 0

    def __call__(self, http_request: httpx.Request) -> httpx.Response:
        self.calls += 1
        turn = self.turns.pop(0) if self.turns else Say("Done.")
        if isinstance(turn, Call):
            tool_call = {
                "id": f"call-{self.calls}",
                "type": "function",
                "function": {"name": turn.name, "arguments": json.dumps(turn.input)},
            }
            message: dict[str, Any] = {"role": "assistant", "content": None}
            message["tool_calls"] = [tool_call]
            finish_reason = "tool_calls"
        else:
            assert isinstance(turn, Say)
            message, finish_reason = {"role": "assistant", "content": turn.text}, "stop"
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{self.calls}",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen3.5:9B",
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {
                    "prompt_tokens": INPUT_TOKENS,
                    "completion_tokens": self.output_tokens,
                    "total_tokens": INPUT_TOKENS + self.output_tokens,
                },
            },
        )


def unavailable(http_request: httpx.Request) -> httpx.Response:
    return httpx.Response(UNAVAILABLE, json={"error": {"message": "model unavailable"}})


class Telemetry:
    """Both instrumentations on the shared tracer and meter providers, with a logger provider
    built the way the app builds it."""

    def __init__(self) -> None:
        self.spans = captured_spans()
        self.logs = InMemoryLogRecordExporter()
        self.logger_provider: LoggerProvider = build_logger_provider(self.logs, build_resource())
        delta_points()

    def finished_spans(self) -> tuple[ReadableSpan, ...]:
        return self.spans.get_finished_spans()

    def details_events(self) -> list[Any]:
        self.logger_provider.force_flush()
        return [
            log.log_record
            for log in self.logs.get_finished_logs()
            if log.log_record.event_name == DETAILS_EVENT
        ]


@pytest.fixture
def telemetry(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Telemetry]:
    """Re-instruments both libraries in the capture mode the test names, and restores the
    module-level OpenAI Agents instrumentation afterwards."""
    mode: ContentCapturingMode = getattr(request, "param", ContentCapturingMode.SPAN_ONLY)
    monkeypatch.setenv(CAPTURE_CONTENT_VARIABLE, mode.name)
    captured = Telemetry()
    agents_instrumentor, openai_instrumentor = OpenAIAgentsInstrumentor(), OpenAIInstrumentor()
    agents_instrumentor.uninstrument()
    agents_instrumentor.instrument(
        disable_openai_trace_export=True,
        logger_provider=captured.logger_provider,
        content_capturing_mode=mode,
    )
    openai_instrumentor.instrument(
        logger_provider=captured.logger_provider, content_capturing_mode=mode
    )
    yield captured
    openai_instrumentor.uninstrument()
    agents_instrumentor.uninstrument()
    agents_instrumentor.instrument(disable_openai_trace_export=True)
    captured.logger_provider.shutdown()


@pytest.fixture(scope="module")
def facts() -> MemoryFacts:
    return MemoryFacts.of(WORKIVA)


async def ask(facts: MemoryFacts, server: Any) -> None:
    client = AsyncOpenAI(
        base_url="http://ollama.test:11434/v1",
        api_key="ollama",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(server)),
    )
    frames = RecordingHandler(lambda _r: httpx.Response(200, json=FRAME))
    context = ToolContext(facts=facts, sec=sec_client(frames, FakeClock()), cik=WORKIVA)
    framework = OpenAIAgentsFramework(
        lambda model_id: OpenAIChatCompletionsModel(model=model_id, openai_client=client),
        think=False,
    )
    await framework.run(question_request(), config(), context, ToolResultCollector())


def values(points: list[Any]) -> list[float]:
    return [getattr(point, "value", None) or point.sum for point in points]


def strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, tuple | list):
        for item in value:
            yield from strings(item)


def content_attributes(spans: tuple[ReadableSpan, ...]) -> dict[str, list[object]]:
    found: dict[str, list[object]] = {}
    for span in spans:
        for key in CONTENT_LIMITS:
            if key in (span.attributes or {}):
                found.setdefault(key, []).append((span.attributes or {})[key])
    return found


async def test_the_run_records_the_semconv_metrics(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    await ask(facts, ChatServer([LOOKUP, ANSWER]))
    points = delta_points()
    assert values(points["gen_ai.client.inference.operation.input_tokens"]) == [2 * INPUT_TOKENS]
    assert values(points["gen_ai.client.inference.operation.output_tokens"]) == [2 * OUTPUT_TOKENS]
    assert values(points["gen_ai.client.inference.usage.input_tokens"]) == [2 * INPUT_TOKENS]
    assert values(points["gen_ai.client.inference.usage.output_tokens"]) == [2 * OUTPUT_TOKENS]
    (duration,) = points["gen_ai.client.inference.duration"]
    assert duration.count == 2
    assert duration.attributes["gen_ai.operation.name"] == "chat"
    assert {p.attributes["gen_ai.tool.name"] for p in points["gen_ai.execute_tool.duration"]} == {
        "query_facts",
        "FilingAnswer",
    }
    agents = {
        (p.attributes["gen_ai.operation.name"], p.attributes["gen_ai.agent.name"])
        for p in points["gen_ai.invoke_agent.duration"]
    }
    assert agents == {("invoke_agent", "analyst"), ("invoke_workflow", WORKFLOW_NAME)}
    assert values(points["gen_ai.invoke_agent.inference_calls"]) == [2]
    assert values(points["gen_ai.invoke_agent.tool_calls"]) == [2]
    assert not set(REPLACED_METRICS) & set(points)


async def test_the_workflow_is_named(facts: MemoryFacts, telemetry: Telemetry) -> None:
    await ask(facts, ChatServer([LOOKUP, ANSWER]))
    (workflow,) = named(telemetry.finished_spans(), f"invoke_workflow {WORKFLOW_NAME}")
    assert (workflow.attributes or {})["gen_ai.agent.name"] == WORKFLOW_NAME


async def test_a_zero_output_count_adds_no_usage_point(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    await ask(facts, ChatServer([LOOKUP, ANSWER], output_tokens=0))
    points = delta_points()
    assert values(points["gen_ai.client.inference.operation.output_tokens"]) == [0]
    assert "gen_ai.client.inference.usage.output_tokens" not in points
    assert values(points["gen_ai.client.inference.usage.input_tokens"]) == [2 * INPUT_TOKENS]


async def test_a_failed_call_records_duration_and_tokens_with_its_error_type(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    with pytest.raises(Exception, match="model unavailable"):
        await ask(facts, unavailable)
    points = delta_points()
    for name in (
        "gen_ai.client.inference.duration",
        "gen_ai.client.inference.operation.input_tokens",
        "gen_ai.client.inference.operation.output_tokens",
    ):
        (point,) = points[name]
        assert point.attributes["error.type"] == "openai.InternalServerError", name
    assert values(points["gen_ai.client.inference.operation.input_tokens"]) == [0]
    assert not any(name.startswith("gen_ai.client.inference.usage.") for name in points)


@pytest.mark.parametrize("telemetry", [ContentCapturingMode.NO_CONTENT], indirect=True)
async def test_capture_off_records_no_content_and_no_details_event(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    await ask(facts, ChatServer([PII_LOOKUP, ANSWER]))
    spans = telemetry.finished_spans()
    assert named(spans, "execute_tool query_facts")
    assert content_attributes(spans) == {}
    assert telemetry.details_events() == []


async def test_a_tool_call_carrying_pii_is_scrubbed_everywhere(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    await ask(facts, ChatServer([PII_LOOKUP, ANSWER]))
    spans = telemetry.finished_spans()
    content = content_attributes(spans)
    assert {"gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.tool.call.arguments"} <= (
        set(content)
    )
    (tool,) = named(spans, "execute_tool query_facts")
    arguments = (tool.attributes or {})["gen_ai.tool.call.arguments"]
    assert isinstance(arguments, dict)
    assert arguments["concept"] == "net_income for [email] at [ip]"
    for span in spans:
        for value in strings(dict(span.attributes or {})):
            assert not any(pii in value for pii in PII_VALUES), span.name
    details = telemetry.details_events()
    assert details
    for record in details:
        for value in strings(dict(record.attributes or {})):
            assert not any(pii in value for pii in PII_VALUES)


async def test_message_text_is_capped_per_text_value(
    facts: MemoryFacts, telemetry: Telemetry
) -> None:
    long_answer = Say("Workiva " + "x" * 5000)
    await ask(facts, ChatServer([LOOKUP, long_answer, ANSWER]))
    content = content_attributes(telemetry.finished_spans())
    for key in ("gen_ai.input.messages", "gen_ai.output.messages"):
        limit = CONTENT_LIMITS[key]
        assert limit is not None
        texts = [text for value in content[key] for text in strings(value)]
        assert max(len(text) for text in texts) == limit, key
