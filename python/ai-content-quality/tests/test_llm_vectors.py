"""LLM client tests driven by the shared test vectors.

Each test loads a vector from `_shared/test-vectors` and runs the client over
LlamaIndex's real Anthropic and OpenAI integrations, whose SDK clients answer from
a mock transport. The spans come from the OpenTelemetry GenAI instrumentations for
those SDKs, so three things differ from the vectors, which were written for one
hand-written span per logical call: every retry attempt is its own span, a failed
attempt's `error.type` is the SDK's exception class, and Anthropic's `end_turn` is
reported as the convention's `stop`. The vectors' `content` is wrapped as
`{"answer": "<content>"}` JSON for the structured-output parser. Metrics are read
from the delta reader, so each test sees only the data points its own run wrote.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anthropic
import httpx
import openai
import pytest
from opentelemetry.trace import StatusCode
from pydantic import BaseModel
from tenacity import wait_none

from content_quality.genai_spans import CONTENT_LIMITS, LLMCallAttributes, llm_call_attributes
from content_quality.services import llm as llm_mod
from content_quality.services.llm import LLMClient, create_llm
from tests.telemetry_capture import Points, content_strings, details_events


VECTORS_DIR = Path(__file__).parents[3] / "_shared" / "test-vectors"

COST_ATTRIBUTE = "base14.gen_ai.cost_usd"

Response = dict[str, Any] | int


class AnswerResult(BaseModel):
    answer: str


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(llm_mod._chat_and_parse_with_retry.retry, "wait", wait_none())


def load_vector(name: str) -> dict[str, Any]:
    with (VECTORS_DIR / name).open() as f:
        data: dict[str, Any] = json.load(f)
    return data


def _next(responses: list[Response]) -> httpx.Response:
    response = responses.pop(0)
    if isinstance(response, int):
        return httpx.Response(response, json={"error": {"type": "api_error", "message": "down"}})
    return httpx.Response(200, json=response)


def anthropic_message(mock: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": mock["response_id"],
        "type": "message",
        "role": "assistant",
        "model": mock["model"],
        "content": [{"type": "text", "text": json.dumps({"answer": mock["content"]})}],
        "stop_reason": mock["finish_reason"],
        "stop_sequence": None,
        "usage": {"input_tokens": mock["input_tokens"], "output_tokens": mock["output_tokens"]},
    }


def openai_completion(mock: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": mock["response_id"],
        "object": "chat.completion",
        "created": 1,
        "model": mock["model"],
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"answer": mock["content"]}),
                },
                "finish_reason": mock["finish_reason"],
            }
        ],
        "usage": {
            "prompt_tokens": mock["input_tokens"],
            "completion_tokens": mock["output_tokens"],
            "total_tokens": mock["input_tokens"] + mock["output_tokens"],
        },
    }


def anthropic_llm(model: str, responses: list[Response]) -> Any:
    llm = create_llm(provider="anthropic", model=model, api_key="test-key")
    transport = httpx.MockTransport(lambda _request: _next(responses))
    llm._aclient = anthropic.AsyncAnthropic(
        api_key="test-key", max_retries=0, http_client=httpx.AsyncClient(transport=transport)
    )
    return llm


def openai_llm(model: str, responses: list[Response]) -> Any:
    llm = create_llm(provider="openai", model=model, api_key="test-key")
    transport = httpx.MockTransport(lambda _request: _next(responses))
    llm._async_http_client = httpx.AsyncClient(transport=transport)
    return llm


def prompt_template(prompt: str) -> MagicMock:
    pt = MagicMock()
    pt.format.return_value = prompt
    return pt


def chat_spans(spans: Any, model: str) -> list[Any]:
    return [s for s in spans if s.name == f"chat {model}"]


def assert_usage_counters(points: Points, vector: dict[str, Any]) -> None:
    """Each usage counter holds exactly the vector's records, so no record means no point."""
    for counter in vector["expected_usage_counters"]:
        name = counter["name"]
        assert len(points.attributes(name)) == len(counter["records"]), name
        for record in counter["records"]:
            assert points.of(name, record["attrs"]) == [pytest.approx(record["value"])], name


def assert_token_histograms(points: Points, vector: dict[str, Any]) -> None:
    for metric in vector["expected_metrics"]:
        if not metric["name"].startswith("gen_ai.client.inference.operation."):
            continue
        for record in metric["records"]:
            assert points.of(metric["name"], record.get("attrs")) == [
                pytest.approx(record["value"])
            ], metric["name"]


async def review(client: LLMClient, prompt: str, system_prompt: str = "") -> Any:
    return await client.generate_structured(
        prompt_template(prompt),
        AnswerResult,
        "content",
        endpoint="/review",
        system_prompt=system_prompt,
    )


class TestChatCompletionVector:
    """_shared/test-vectors/chat-completion.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-completion.json")

    async def test_span_and_metrics(self, vector, span_exporter, delta_metrics) -> None:
        request = vector["input"]
        mock = vector["mock_response"]
        llm = anthropic_llm(request["model"], [anthropic_message(mock)])
        client = LLMClient(provider="anthropic", model=request["model"], llm=llm)
        result = await review(client, request["prompt"])

        assert isinstance(result, AnswerResult)
        assert result.answer == mock["content"]
        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        assert span.status.status_code is not StatusCode.ERROR
        expected = vector["expected_span"]["attributes"]
        for key in (
            "gen_ai.operation.name",
            "gen_ai.provider.name",
            "gen_ai.request.model",
            "gen_ai.response.model",
            "gen_ai.response.id",
            "gen_ai.usage.input_tokens",
            "gen_ai.usage.output_tokens",
            "server.address",
        ):
            assert span.attributes[key] == expected[key], key
        assert list(span.attributes["gen_ai.response.finish_reasons"]) == ["stop"]
        assert span.attributes[COST_ATTRIBUTE] == pytest.approx(expected[COST_ATTRIBUTE], rel=0.01)

        points = Points(delta_metrics)
        assert_token_histograms(points, vector)
        assert_usage_counters(points, vector)
        (duration,) = points.of(
            "gen_ai.client.inference.duration", {"gen_ai.request.model": request["model"]}
        )
        assert duration > 0
        assert points.total("base14.gen_ai.cost") == pytest.approx(
            expected[COST_ATTRIBUTE], rel=0.01
        )
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert points.of("gen_ai.client.token.usage") == []
        assert points.of("gen_ai.client.operation.duration") == []

    async def test_capture_off_records_no_content(self, vector, span_exporter, log_exporter):
        request = vector["input"]
        mock = {**vector["mock_response"], "content": "Mail ops@example.com"}
        llm = anthropic_llm(request["model"], [anthropic_message(mock)])
        client = LLMClient(provider="anthropic", model=request["model"], llm=llm)
        await review(client, "Node 10.0.0.7 is down")

        for span in span_exporter.get_finished_spans():
            assert content_strings(span.attributes) == [], span.name
        assert details_events(log_exporter) == []
        for record in log_exporter.get_finished_logs():
            assert content_strings(record.log_record.attributes) == []

    async def test_content_is_captured_and_scrubbed(
        self, vector, span_exporter, log_exporter, capture_content
    ) -> None:
        request = vector["input"]
        mock = {**vector["mock_response"], "content": "Mail ops@example.com"}
        llm = anthropic_llm(request["model"], [anthropic_message(mock)])
        client = LLMClient(provider="anthropic", model=request["model"], llm=llm)
        await review(client, "Node 10.0.0.7 is down")

        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        (event,) = details_events(log_exporter)
        captured = [span.attributes]
        if capture_content == "SPAN_AND_EVENT":
            captured.append(event.attributes)
        for attributes in captured:
            (message,) = attributes["gen_ai.input.messages"]
            assert message["role"] == "user"
            assert message["parts"][0]["content"] == "Node [IP] is down"
            (reply,) = attributes["gen_ai.output.messages"]
            assert "[EMAIL]" in reply["parts"][0]["content"]
            text = " ".join(content_strings(attributes))
            assert "10.0.0.7" not in text
            assert "ops@example.com" not in text

    async def test_text_is_capped_per_value(self, vector, span_exporter, capture_content) -> None:
        request = vector["input"]
        mock = {**vector["mock_response"], "content": "y" * 2500}
        llm = anthropic_llm(request["model"], [anthropic_message(mock)])
        client = LLMClient(provider="anthropic", model=request["model"], llm=llm)
        await review(client, "x" * 1500, system_prompt="s" * 600)

        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        (message,) = span.attributes["gen_ai.input.messages"]
        assert message["parts"][0]["content"] == "x" * CONTENT_LIMITS["gen_ai.input.messages"]
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert len(reply["parts"][0]["content"]) == CONTENT_LIMITS["gen_ai.output.messages"]
        (instruction,) = span.attributes["gen_ai.system_instructions"]
        assert instruction["content"] == "s" * CONTENT_LIMITS["gen_ai.system_instructions"]


class TestToolCallContent:
    """A tool call whose arguments and result carry an IP and an email in nested parts.

    The example's own calls use no tools, so this drives the OpenAI SDK directly; its
    instrumentation records the tool call parts the same way for any caller.
    """

    async def test_every_nested_string_is_scrubbed(
        self, span_exporter, log_exporter, capture_content
    ) -> None:
        arguments = json.dumps({"host": "10.1.2.3", "owner": {"email": "oncall@example.com"}})
        completion = openai_completion(
            {
                "response_id": "chatcmpl_tool",
                "model": "gpt-4.1-mini",
                "content": "unused",
                "finish_reason": "tool_calls",
                "input_tokens": 30,
                "output_tokens": 9,
            }
        )
        completion["choices"][0]["message"] = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "lookup_host", "arguments": arguments},
                }
            ],
        }
        transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=completion))
        sdk = openai.AsyncOpenAI(
            api_key="test-key", max_retries=0, http_client=httpx.AsyncClient(transport=transport)
        )

        with llm_call_attributes(LLMCallAttributes(provider="openai")):
            await sdk.chat.completions.create(
                model="gpt-4.1-mini",
                messages=[
                    {"role": "user", "content": "Who owns 10.1.2.3?"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "lookup_host", "arguments": arguments},
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_1",
                        "content": "owned by admin@example.com, backup 192.168.1.20",
                    },
                ],
            )

        (span,) = chat_spans(span_exporter.get_finished_spans(), "gpt-4.1-mini")
        parts = [
            part
            for message in span.attributes["gen_ai.input.messages"]
            for part in message["parts"]
        ]
        assert {part["type"] for part in parts} >= {"text", "tool_call", "tool_call_response"}
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert [part["type"] for part in reply["parts"]] == ["tool_call"]

        captured = [span.attributes]
        if capture_content == "SPAN_AND_EVENT":
            captured += [e.attributes for e in details_events(log_exporter)]
        text = " ".join(t for attributes in captured for t in content_strings(attributes))
        assert "[IP]" in text
        assert "[EMAIL]" in text
        for raw in ("10.1.2.3", "192.168.1.20", "oncall@example.com", "admin@example.com"):
            assert raw not in text, raw


class TestChatWithRetryVector:
    """_shared/test-vectors/chat-with-retry.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-retry.json")

    async def test_retry_leaves_a_failed_attempt(self, vector, span_exporter, delta_metrics):
        setup = vector["setup"]
        second = vector["mock_behavior"]["attempt_2"]
        retry_attrs = {"gen_ai.provider.name": "anthropic", "error.type": "RateLimitError"}

        assert "raise Exception" in vector["mock_behavior"]["attempt_1"]
        llm = anthropic_llm(setup["model"], [429, anthropic_message(second)])
        client = LLMClient(provider="anthropic", model=setup["model"], llm=llm)
        result = await review(client, "Hello")

        assert isinstance(result, AnswerResult)
        failed, succeeded = chat_spans(span_exporter.get_finished_spans(), setup["model"])
        assert failed.status.status_code is StatusCode.ERROR
        assert succeeded.status.status_code is not StatusCode.ERROR
        assert succeeded.attributes["gen_ai.usage.output_tokens"] == second["output_tokens"]

        points = Points(delta_metrics)
        assert points.total("base14.gen_ai.retry.count", retry_attrs) == 1
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert_usage_counters(points, vector)


class TestChatWithFallbackVector:
    """_shared/test-vectors/chat-with-fallback.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-fallback.json")

    async def test_primary_fails_and_fallback_answers(
        self, vector, span_exporter, delta_metrics
    ) -> None:
        setup = vector["setup"]
        served = vector["mock_behavior"]["fallback"]
        by_name = {m["name"]: m for m in vector["expected_metrics"]}

        client = LLMClient(
            provider="anthropic",
            model=setup["primary_model"],
            llm=anthropic_llm(setup["primary_model"], [503, 503, 503]),
            fallback_provider="openai",
            fallback_model=setup["fallback_model"],
            fallback_llm=openai_llm(setup["fallback_model"], [openai_completion(served)]),
        )
        result = await review(client, "Hello")

        assert isinstance(result, AnswerResult)
        assert result.answer == served["content"]
        spans = span_exporter.get_finished_spans()
        primary_spans = chat_spans(spans, setup["primary_model"])
        assert len(primary_spans) == 3, "one span per attempt"
        assert all(s.status.status_code is StatusCode.ERROR for s in primary_spans)
        (fallback_span,) = chat_spans(spans, setup["fallback_model"])
        assert fallback_span.status.status_code is not StatusCode.ERROR
        assert fallback_span.attributes["gen_ai.provider.name"] == "openai"
        assert fallback_span.attributes["gen_ai.usage.input_tokens"] == served["input_tokens"]

        points = Points(delta_metrics)
        assert (
            points.total("base14.gen_ai.retry.count")
            == by_name["base14.gen_ai.retry.count"]["value"]
        )
        fallback = by_name["base14.gen_ai.fallback.count"]
        assert points.total("base14.gen_ai.fallback.count", fallback["attrs"]) == 1
        assert points.total("base14.gen_ai.error.count", {"gen_ai.provider.name": "anthropic"}) == 1
        model_attrs = {"gen_ai.request.model": setup["fallback_model"]}
        assert points.total("base14.gen_ai.cost", model_attrs) > 0
        failed = {"gen_ai.request.model": setup["primary_model"]}
        assert points.count("gen_ai.client.inference.duration", failed) == 3
        assert points.count("gen_ai.client.inference.operation.input_tokens", failed) == 3
        assert points.total("gen_ai.client.inference.operation.input_tokens", failed) == 0
        assert_usage_counters(points, vector)


class TestChatFailedVector:
    """_shared/test-vectors/chat-failed.json

    The SDK raises its own exception class, where the vector, written for a gateway that
    raises `Exception`, has `Exception`. The instrumentation records it with its module,
    `anthropic.InternalServerError`, and the example's error counter by class name.
    """

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-failed.json")

    async def test_failed_call_records_duration_and_no_usage(
        self, vector, span_exporter, log_exporter, delta_metrics
    ) -> None:
        setup = vector["setup"]
        assert setup["fallback_provider"] is None
        client = LLMClient(
            provider="anthropic",
            model=setup["model"],
            llm=anthropic_llm(setup["model"], [503, 503, 503]),
        )
        with pytest.raises(anthropic.InternalServerError):
            await review(client, "Hello")

        spans = chat_spans(span_exporter.get_finished_spans(), setup["model"])
        assert len(spans) == 3, "one span per attempt"
        assert all(s.status.status_code is StatusCode.ERROR for s in spans)

        error_type = "anthropic.InternalServerError"
        points = Points(delta_metrics)
        by_name = {m["name"]: m for m in vector["expected_metrics"]}
        for name in (
            "gen_ai.client.inference.duration",
            "gen_ai.client.inference.operation.input_tokens",
            "gen_ai.client.inference.operation.output_tokens",
        ):
            every = by_name[name]["every_record"]
            expected = {**every["attrs"], "error.type": error_type}
            assert points.count(name) == 3, name
            for attrs in points.attributes(name):
                assert {k: attrs.get(k) for k in expected} == expected, name
            if "value" in every:
                assert points.total(name) == every["value"], name
        assert all(value > 0 for value in points.of("gen_ai.client.inference.duration"))
        assert (
            points.total("base14.gen_ai.retry.count")
            == by_name["base14.gen_ai.retry.count"]["value"]
        )
        errors = by_name["base14.gen_ai.error.count"]["attrs"]
        counted = {**errors, "error.type": "InternalServerError"}
        assert points.total("base14.gen_ai.error.count", counted) == 1
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert_usage_counters(points, vector)
        assert details_events(log_exporter) == [], "content capture is off"


class TestChatZeroOutputTokensVector:
    """_shared/test-vectors/chat-zero-output-tokens.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-zero-output-tokens.json")

    async def test_zero_count_records_no_counter_point(
        self, vector, span_exporter, delta_metrics
    ) -> None:
        request = vector["input"]
        mock = vector["mock_response"]
        llm = anthropic_llm(request["model"], [anthropic_message(mock)])
        client = LLMClient(provider="anthropic", model=request["model"], llm=llm)
        await review(client, request["prompt"])

        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        expected = vector["expected_span"]["attributes"]
        assert span.attributes["gen_ai.usage.input_tokens"] == expected["gen_ai.usage.input_tokens"]
        assert span.attributes["gen_ai.usage.output_tokens"] == 0
        assert span.attributes[COST_ATTRIBUTE] == pytest.approx(expected[COST_ATTRIBUTE], rel=0.01)

        points = Points(delta_metrics)
        assert_token_histograms(points, vector)
        assert_usage_counters(points, vector)
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
