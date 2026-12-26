"""LLM client tests driven by the shared test vectors.

Each test loads a vector from `_shared/test-vectors`, drives the client with the
real provider SDK answering from a mock transport, and asserts the spans and
metrics that reach the in-memory exporters. The spans come from the OpenTelemetry
GenAI instrumentations, so two things differ from the vectors, which were written
for one hand-written span per call: every retry attempt is its own span, and a
failed attempt's `error.type` is the SDK's exception class, such as
`ServiceUnavailableError` for a 503, not `Exception`. Metrics are read from the
delta reader, so each test sees only the data points its own run wrote.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import anthropic
import httpx2
import openai
import pytest
from opentelemetry import trace
from opentelemetry.trace import SpanKind, StatusCode
from tenacity import wait_none

from sales_intelligence.genai_spans import CONTENT_LIMITS, LLMCallAttributes, llm_call_attributes
from sales_intelligence.llm import AnthropicProvider, LLMClient, OpenAIProvider
from tests.sdk_transports import (
    anthropic_message,
    anthropic_responses,
    openai_completion,
    openai_responses,
)
from tests.telemetry_capture import Points, content_strings


VECTORS_DIR = Path(__file__).parents[3] / "_shared" / "test-vectors"

COST_ATTRIBUTE = "base14.gen_ai.cost_usd"


def load_vector(name: str) -> dict[str, Any]:
    with (VECTORS_DIR / name).open() as f:
        data: dict[str, Any] = json.load(f)
    return data


def client_for(setup: dict[str, Any]) -> LLMClient:
    """Build a client whose primary and fallback match the vector's setup."""
    with patch("sales_intelligence.llm.get_settings") as get_settings:
        settings = MagicMock()
        settings.llm_provider = setup["provider"]
        settings.llm_model_capable = setup["model"]
        settings.llm_model_fast = setup["model"]
        settings.fallback_provider = setup["fallback_provider"]
        settings.fallback_model = setup["fallback_model"]
        settings.default_temperature = setup.get("temperature", 0.7)
        settings.default_max_tokens = setup.get("max_tokens", 1024)
        settings.anthropic_api_key = "test-key"
        settings.google_api_key = "test-key"
        settings.openai_api_key = "test-key"
        settings.ollama_base_url = "http://localhost:11434"
        get_settings.return_value = settings
        return LLMClient()


def find_span(spans: Any, name: str) -> Any:
    matches = [s for s in spans if s.name == name]
    assert matches, f"span {name!r} not found in {[s.name for s in spans]}"
    return matches[0]


# Where the instrumentation's span differs from a vector written for the hand-written
# span: Anthropic's `end_turn` is reported as the convention's `stop`, and the
# instrumentations leave out `server.port` when it is the default 443.
INSTRUMENTATION_VALUES: dict[str, Any] = {"gen_ai.response.finish_reasons": ["stop"]}
DEFAULT_PORT = 443


def assert_attributes(span: Any, expected: dict[str, Any]) -> None:
    for key, vector_value in expected.items():
        if key == "server.port" and vector_value == DEFAULT_PORT:
            assert key not in span.attributes
            continue
        value = INSTRUMENTATION_VALUES.get(key, vector_value)
        if key == COST_ATTRIBUTE:
            assert span.attributes[key] == pytest.approx(value, rel=0.01)
        elif isinstance(value, list):
            assert list(span.attributes[key]) == value
        else:
            assert span.attributes[key] == value, key


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    for provider in (AnthropicProvider, OpenAIProvider):
        monkeypatch.setattr(provider.generate.retry, "wait", wait_none())


@pytest.fixture(autouse=True)
def api_keys():
    """Providers are built on first use, after `client_for` has returned."""
    with patch("sales_intelligence.llm._get_api_key", return_value="test-key"):
        yield


@pytest.fixture
def content_capture_off():
    """Content capture defaults to off, as the contract requires."""


@pytest.fixture
def content_capture_on(capture_content):
    """See `capture_content` in conftest."""


def model_spans(spans: Any, name: str) -> list[Any]:
    return [s for s in spans if s.name == name]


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


def setup_from_input(request: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": request["provider"],
        "model": request["model"],
        "fallback_provider": "openai",
        "fallback_model": "gpt-4.1-mini",
        "temperature": request["temperature"],
        "max_tokens": request["max_tokens"],
    }


class TestChatCompletionVector:
    """_shared/test-vectors/chat-completion.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-completion.json")

    async def test_span_and_metrics(
        self, vector, span_exporter, delta_metrics, content_capture_off
    ):
        expected = vector["expected_span"]
        request = vector["input"]

        with anthropic_responses([anthropic_message(vector["mock_response"])]):
            result = await client_for(setup_from_input(request)).generate(
                prompt=request["prompt"], system=request["system"]
            )

        assert result == vector["mock_response"]["content"]

        span = find_span(span_exporter.get_finished_spans(), expected["name"])
        assert span.kind is SpanKind.CLIENT
        # The vector's "OK" means "not failed". Instrumentation leaves a
        # successful span UNSET rather than setting OK explicitly.
        assert span.status.status_code is not StatusCode.ERROR

        expected_attributes = {
            k: v for k, v in expected["attributes"].items() if k != "gen_ai.request.temperature"
        }
        assert_attributes(span, expected_attributes)
        assert "gen_ai.request.temperature" not in span.attributes
        assert content_strings(span.attributes) == [], "content capture is off"

        points = Points(delta_metrics)
        assert_token_histograms(points, vector)
        assert_usage_counters(points, vector)
        model_attrs = {"gen_ai.request.model": request["model"]}
        assert points.count("gen_ai.client.inference.duration", model_attrs) == 1
        assert points.total("base14.gen_ai.cost", model_attrs) == pytest.approx(
            expected["attributes"][COST_ATTRIBUTE], rel=0.01
        )
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert points.of("gen_ai.client.token.usage") == []
        assert points.of("gen_ai.client.operation.duration") == []

    async def test_content_on_span_when_capture_is_on(
        self, vector, span_exporter, content_capture_on
    ):
        request = vector["input"]

        with anthropic_responses([anthropic_message(vector["mock_response"])]):
            await client_for(setup_from_input(request)).generate(
                prompt=request["prompt"], system=request["system"]
            )

        span = find_span(span_exporter.get_finished_spans(), vector["expected_span"]["name"])
        (message,) = span.attributes["gen_ai.input.messages"]
        assert message["parts"][0]["content"] == request["prompt"]
        (instruction,) = span.attributes["gen_ai.system_instructions"]
        assert instruction["content"] == request["system"]
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert reply["parts"][0]["content"] == vector["mock_response"]["content"]

    async def test_text_is_capped_per_value(self, vector, span_exporter, content_capture_on):
        request = vector["input"]
        mock = {**vector["mock_response"], "content": "y" * 2500}

        with anthropic_responses([anthropic_message(mock)]):
            await client_for(setup_from_input(request)).generate(
                prompt="x" * 1500, system="s" * 600
            )

        span = find_span(span_exporter.get_finished_spans(), vector["expected_span"]["name"])
        (message,) = span.attributes["gen_ai.input.messages"]
        assert message["parts"][0]["content"] == "x" * CONTENT_LIMITS["gen_ai.input.messages"]
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert reply["parts"][0]["content"] == "y" * CONTENT_LIMITS["gen_ai.output.messages"]
        (instruction,) = span.attributes["gen_ai.system_instructions"]
        assert instruction["content"] == "s" * CONTENT_LIMITS["gen_ai.system_instructions"]


class TestToolCallContent:
    """A tool call whose arguments and result carry an IP and an email in nested parts.

    The example's own calls use no tools, so this drives the OpenAI SDK directly; its
    instrumentation records the tool call parts the same way for any caller.
    """

    async def test_every_nested_string_is_scrubbed(self, span_exporter, content_capture_on):
        arguments = json.dumps({"host": "10.1.2.3", "owner": {"email": "oncall@example.com"}})
        completion = openai_completion(
            {
                "response_id": "chatcmpl_tool",
                "model": "gpt-4.1-mini",
                "content": None,
                "finish_reason": "tool_calls",
                "input_tokens": 30,
                "output_tokens": 9,
            }
        )
        completion["choices"][0]["message"]["tool_calls"] = [
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "lookup_host", "arguments": arguments},
            }
        ]
        transport = httpx2.MockTransport(lambda _request: httpx2.Response(200, json=completion))
        sdk = openai.AsyncOpenAI(
            api_key="test-key", max_retries=0, http_client=httpx2.AsyncClient(transport=transport)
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

        span = find_span(span_exporter.get_finished_spans(), "chat gpt-4.1-mini")
        parts = [
            part
            for message in span.attributes["gen_ai.input.messages"]
            for part in message["parts"]
        ]
        assert {part["type"] for part in parts} >= {"text", "tool_call", "tool_call_response"}
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert [part["type"] for part in reply["parts"]] == ["tool_call"]

        text = " ".join(content_strings(span.attributes))
        assert "[IP]" in text
        assert "[EMAIL]" in text
        for raw in ("10.1.2.3", "192.168.1.20", "oncall@example.com", "admin@example.com"):
            assert raw not in text, raw


class TestChatWithRetryVector:
    """_shared/test-vectors/chat-with-retry.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-retry.json")

    async def test_retry_is_transparent(
        self, vector, span_exporter, delta_metrics, content_capture_off
    ):
        setup = vector["setup"]
        behavior = vector["mock_behavior"]
        expected = vector["expected_span"]
        retry_metric = next(
            m for m in vector["expected_metrics"] if m["name"] == "base14.gen_ai.retry.count"
        )

        assert "raise Exception" in behavior["attempt_1"]
        retry_attrs = {**retry_metric["attrs"], "error.type": "RateLimitError"}
        with anthropic_responses([429, anthropic_message(behavior["attempt_2"])]):
            result = await client_for(setup).generate(prompt="Hello", system="You are helpful.")

        assert result == behavior["attempt_2"]["content"]

        failed, succeeded = model_spans(span_exporter.get_finished_spans(), expected["name"])
        assert failed.status.status_code is StatusCode.ERROR
        assert succeeded.status.status_code is not StatusCode.ERROR
        assert_attributes(succeeded, expected["attributes"])

        points = Points(delta_metrics)
        assert points.total("base14.gen_ai.retry.count", retry_attrs) == retry_metric["value"]
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert_usage_counters(points, vector)


class TestChatWithFallbackVector:
    """_shared/test-vectors/chat-with-fallback.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-fallback.json")

    async def test_primary_fails_and_fallback_succeeds(
        self, vector, span_exporter, delta_metrics, content_capture_off
    ):
        setup = vector["setup"]
        client_setup = {
            "provider": setup["primary_provider"],
            "model": setup["primary_model"],
            "fallback_provider": setup["fallback_provider"],
            "fallback_model": setup["fallback_model"],
        }
        primary, fallback = vector["expected_spans"]
        metrics_by_name = {m["name"]: m for m in vector["expected_metrics"]}
        error_attrs = {
            **metrics_by_name["base14.gen_ai.error.count"]["attrs"],
            "error.type": "ServiceUnavailableError",
        }

        tracer = trace.get_tracer(__name__)
        with (
            anthropic_responses([503, 503, 503]),
            openai_responses([openai_completion(vector["mock_behavior"]["fallback"])]),
            tracer.start_as_current_span("pipeline.run"),
        ):
            result = await client_for(client_setup).generate(
                prompt="Hello", system="You are helpful."
            )

        assert result == vector["mock_behavior"]["fallback"]["content"]

        spans = span_exporter.get_finished_spans()
        primary_spans = model_spans(spans, primary["name"])
        assert len(primary_spans) == 3, "one span per attempt"
        for primary_span in primary_spans:
            assert primary_span.status.status_code is StatusCode.ERROR
            assert primary_span.attributes["gen_ai.provider.name"] == "anthropic"
            assert primary_span.attributes["error.type"].endswith("ServiceUnavailableError")

        fallback_span = find_span(spans, fallback["name"])
        assert fallback_span.status.status_code is not StatusCode.ERROR
        assert_attributes(fallback_span, fallback["attributes"])

        parent_span = find_span(spans, "pipeline.run")
        assert parent_span.status.status_code is not StatusCode.ERROR
        assert parent_span.attributes["gen_ai.fallback.triggered"] is True
        fallback_event = next(e for e in parent_span.events if e.name == "provider_fallback")
        assert (
            fallback_event.attributes["base14.gen_ai.fallback.provider"]
            == setup["fallback_provider"]
        )

        points = Points(delta_metrics)
        assert (
            points.total("base14.gen_ai.retry.count")
            == metrics_by_name["base14.gen_ai.retry.count"]["value"]
        )
        fallback_metric = metrics_by_name["base14.gen_ai.fallback.count"]
        assert (
            points.total("base14.gen_ai.fallback.count", fallback_metric["attrs"])
            == fallback_metric["value"]
        )
        assert (
            points.total("base14.gen_ai.error.count", error_attrs)
            == metrics_by_name["base14.gen_ai.error.count"]["value"]
        )
        assert (
            points.total("base14.gen_ai.cost", {"gen_ai.request.model": setup["fallback_model"]})
            > 0
        )
        failed = {"gen_ai.request.model": setup["primary_model"]}
        assert points.count("gen_ai.client.inference.duration", failed) == 3
        assert points.count("gen_ai.client.inference.operation.input_tokens", failed) == 3
        assert points.total("gen_ai.client.inference.operation.input_tokens", failed) == 0
        assert_usage_counters(points, vector)


class TestChatFailedVector:
    """_shared/test-vectors/chat-failed.json

    The vector has no fallback; the client is built with the fallback equal to the
    primary, which the vector allows, so it raises after its attempts. The SDK raises
    its own exception class, which the instrumentation records with its module.
    """

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-failed.json")

    async def test_failed_call_records_duration_and_no_usage(
        self, vector, span_exporter, delta_metrics, content_capture_off
    ):
        setup = vector["setup"]
        assert setup["fallback_provider"] is None
        client_setup = {
            "provider": setup["provider"],
            "model": setup["model"],
            "fallback_provider": setup["provider"],
            "fallback_model": setup["model"],
        }

        with (
            anthropic_responses([503, 503, 503]),
            pytest.raises(anthropic.ServiceUnavailableError),
        ):
            await client_for(client_setup).generate(prompt="Hello", system="You are helpful.")

        spans = model_spans(span_exporter.get_finished_spans(), vector["expected_span"]["name"])
        assert len(spans) == 3, "one span per attempt"
        assert all(s.status.status_code is StatusCode.ERROR for s in spans)

        error_type = "anthropic.ServiceUnavailableError"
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
        errors = {
            **by_name["base14.gen_ai.error.count"]["attrs"],
            "error.type": "ServiceUnavailableError",
        }
        assert points.total("base14.gen_ai.error.count", errors) == 1
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert_usage_counters(points, vector)


class TestChatZeroOutputTokensVector:
    """_shared/test-vectors/chat-zero-output-tokens.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-zero-output-tokens.json")

    async def test_zero_count_records_no_counter_point(
        self, vector, span_exporter, delta_metrics, content_capture_off
    ):
        request = vector["input"]

        with anthropic_responses([anthropic_message(vector["mock_response"])]):
            await client_for(setup_from_input(request)).generate(
                prompt=request["prompt"], system=request["system"]
            )

        span = find_span(span_exporter.get_finished_spans(), vector["expected_span"]["name"])
        expected = vector["expected_span"]["attributes"]
        assert span.attributes["gen_ai.usage.input_tokens"] == expected["gen_ai.usage.input_tokens"]
        assert span.attributes["gen_ai.usage.output_tokens"] == 0
        assert span.attributes[COST_ATTRIBUTE] == pytest.approx(expected[COST_ATTRIBUTE], rel=0.01)

        points = Points(delta_metrics)
        assert_token_histograms(points, vector)
        assert_usage_counters(points, vector)
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
