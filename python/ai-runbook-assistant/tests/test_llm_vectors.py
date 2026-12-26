"""Agent model calls driven by the shared test vectors.

Each test loads a vector from `_shared/test-vectors`, runs the agent with
`ResilienceMiddleware` and a scripted model that behaves as the vector describes,
and asserts the spans, metrics and details events that reach the in-memory
exporters. The spans come from the OpenTelemetry LangChain instrumentation, so
every attempt is its own `chat {model}` span: a retried attempt and a primary that
gave way to the fallback each leave a failed span, where the vectors, written for
one span per logical call, expect one. Metrics are read from the delta reader, so
each test sees only the data points its own run wrote.
"""

import json
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.tools import tool
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader, Sum
from opentelemetry.trace import StatusCode

from runbook_assistant import llm
from runbook_assistant.agent import AGENT_NAME, run_diagnosis
from runbook_assistant.llm import ResilienceMiddleware
from runbook_assistant.telemetry.genai_spans import CONTENT_LIMITS, DETAILS_EVENT
from tests.scripted_model import ScriptedChatModel, answer, call_tool


VECTORS_DIR = Path(__file__).parents[3] / "_shared" / "test-vectors"

COST_ATTRIBUTE = "base14.gen_ai.cost_usd"
MESSAGE_ATTRIBUTES = (
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
)


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(llm, "RETRY_MIN_WAIT_S", 0)
    monkeypatch.setattr(llm, "RETRY_MAX_WAIT_S", 0)


def load_vector(name: str) -> dict[str, Any]:
    with (VECTORS_DIR / name).open() as f:
        data: dict[str, Any] = json.load(f)
    return data


class Points:
    """The data points one delta collection holds, by metric name."""

    def __init__(self, reader: InMemoryMetricReader) -> None:
        self._by_name: dict[str, list[tuple[dict[str, Any], float]]] = {}
        data = reader.get_metrics_data()
        if data is None:
            return
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    for point in metric.data.data_points:
                        if isinstance(metric.data, Sum):
                            value = float(point.value)
                        elif isinstance(metric.data, Histogram):
                            value = float(point.sum)
                        else:
                            continue
                        self._by_name.setdefault(metric.name, []).append(
                            (dict(point.attributes), value)
                        )

    def of(self, name: str, attrs: Mapping[str, Any] | None = None) -> list[float]:
        """Values of the points for `name` whose attributes include `attrs`."""
        wanted = attrs or {}
        return [
            value
            for point_attrs, value in self._by_name.get(name, [])
            if all(point_attrs.get(k) == v for k, v in wanted.items())
        ]

    def attributes(self, name: str) -> list[dict[str, Any]]:
        return [point_attrs for point_attrs, _ in self._by_name.get(name, [])]

    def total(self, name: str, attrs: Mapping[str, Any] | None = None) -> float:
        return sum(self.of(name, attrs))


def assert_usage_counters(points: Points, vector: dict[str, Any]) -> None:
    """Each usage counter holds exactly the vector's records, so no record means no point."""
    for counter in vector["expected_usage_counters"]:
        name = counter["name"]
        assert len(points.attributes(name)) == len(counter["records"]), name
        for record in counter["records"]:
            assert points.of(name, record["attrs"]) == [pytest.approx(record["value"])], name


def chat_spans(spans: Any, model: str) -> list[Any]:
    return [s for s in spans if s.name == f"chat {model}"]


def details_events(log_exporter: Any) -> list[Any]:
    return [
        r.log_record
        for r in log_exporter.get_finished_logs()
        if r.log_record.event_name == DETAILS_EVENT
    ]


def strings(value: object) -> Iterator[str]:
    """Every string inside structured content."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, Sequence):
        for item in value:
            yield from strings(item)


def content_strings(attributes: Mapping[str, Any]) -> list[str]:
    return [
        text for key in CONTENT_LIMITS if key in attributes for text in strings(attributes[key])
    ]


def run_agent(
    primary: ScriptedChatModel,
    fallback: ScriptedChatModel | None = None,
    question: str = "Hello",
    tools: Sequence[Any] = (),
) -> str:
    middleware = ResilienceMiddleware(
        primary_provider=primary.provider,
        primary_model=primary.model,
        fallback=fallback,
        fallback_provider=fallback.provider if fallback else None,
        fallback_model=fallback.model if fallback else None,
    )
    agent = create_agent(model=primary, tools=list(tools), middleware=[middleware], name=AGENT_NAME)
    return run_diagnosis(agent, question, conversation_id="conv-1")


def assert_token_histograms(points: Points, vector: dict[str, Any]) -> None:
    for metric in vector["expected_metrics"]:
        if not metric["name"].startswith("gen_ai.client.inference.operation."):
            continue
        for record in metric["records"]:
            assert points.of(metric["name"], record.get("attrs")) == [
                pytest.approx(record["value"])
            ], metric["name"]


class TestChatCompletionVector:
    """_shared/test-vectors/chat-completion.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-completion.json")

    def test_span_and_metrics(self, vector, span_exporter, log_exporter, delta_metrics):
        request = vector["input"]
        mock = vector["mock_response"]
        primary = ScriptedChatModel(
            provider="anthropic",
            model=request["model"],
            script=[answer(mock["content"], mock["input_tokens"], mock["output_tokens"])],
        )
        result = run_agent(primary, question=request["prompt"])

        assert result == mock["content"]
        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        assert span.status.status_code is not StatusCode.ERROR
        expected = vector["expected_span"]["attributes"]
        for key in (
            "gen_ai.operation.name",
            "gen_ai.provider.name",
            "gen_ai.request.model",
            "gen_ai.usage.input_tokens",
            "gen_ai.usage.output_tokens",
        ):
            assert span.attributes[key] == expected[key], key
        assert span.attributes[COST_ATTRIBUTE] == pytest.approx(expected[COST_ATTRIBUTE], rel=0.01)
        assert span.attributes["gen_ai.conversation.id"] == "conv-1"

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

    def test_capture_off_records_no_content(self, vector, span_exporter, log_exporter):
        mock = vector["mock_response"]
        primary = ScriptedChatModel(
            provider="anthropic",
            model=vector["input"]["model"],
            script=[answer("Mail ops@example.com", mock["input_tokens"], mock["output_tokens"])],
        )
        run_agent(primary, question="Node 10.0.0.7 is down")

        for span in span_exporter.get_finished_spans():
            assert content_strings(span.attributes or {}) == [], span.name
        assert details_events(log_exporter) == []
        for record in log_exporter.get_finished_logs():
            assert content_strings(record.log_record.attributes or {}) == []

    def test_content_is_captured_and_scrubbed(
        self, vector, span_exporter, log_exporter, capture_content
    ):
        request = vector["input"]
        mock = vector["mock_response"]
        primary = ScriptedChatModel(
            provider="anthropic",
            model=request["model"],
            script=[answer("Mail ops@example.com", mock["input_tokens"], mock["output_tokens"])],
        )
        run_agent(primary, question="Node 10.0.0.7 is down")

        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        (event,) = details_events(log_exporter)
        captured = [span.attributes]
        if capture_content == "SPAN_AND_EVENT":
            captured.append(event.attributes)
        for attributes in captured:
            (message,) = attributes["gen_ai.input.messages"]
            assert message["role"] == "user"
            assert message["parts"][0]["content"] == "Node [ip] is down"
            (reply,) = attributes["gen_ai.output.messages"]
            assert reply["parts"][0]["content"] == "Mail [email]"
            text = " ".join(content_strings(attributes))
            assert "10.0.0.7" not in text
            assert "ops@example.com" not in text

    def test_message_text_is_capped_per_value(
        self, vector, span_exporter, log_exporter, capture_content
    ):
        request = vector["input"]
        primary = ScriptedChatModel(
            provider="anthropic",
            model=request["model"],
            script=[answer("y" * 2500, 12, 5)],
        )
        run_agent(primary, question="x" * 1500)

        (span,) = chat_spans(span_exporter.get_finished_spans(), request["model"])
        (message,) = span.attributes["gen_ai.input.messages"]
        assert message["parts"][0]["content"] == "x" * CONTENT_LIMITS["gen_ai.input.messages"]
        (reply,) = span.attributes["gen_ai.output.messages"]
        assert reply["parts"][0]["content"] == "y" * CONTENT_LIMITS["gen_ai.output.messages"]


class TestToolCallContent:
    """A tool call whose arguments and result carry an IP and an email in nested parts."""

    def test_every_nested_string_is_scrubbed(self, span_exporter, log_exporter, capture_content):
        @tool
        def lookup_host(host: str, owner: dict[str, str]) -> str:
            """Look up who owns a host."""
            return f"{host} belongs to {owner['email']}, backup admin@example.com on 192.168.1.20"

        model = ScriptedChatModel(
            provider="anthropic",
            model="claude-sonnet-4-20250514",
            script=[
                call_tool(
                    "lookup_host",
                    {"host": "10.1.2.3", "owner": {"email": "oncall@example.com"}},
                    20,
                    8,
                ),
                answer("Page oncall@example.com about 10.1.2.3", 40, 9),
            ],
        )
        run_agent(model, question="Who owns 10.1.2.3?", tools=[lookup_host])

        spans = span_exporter.get_finished_spans()
        first, second = chat_spans(spans, model.model)
        (call,) = first.attributes["gen_ai.output.messages"]
        (tool_call,) = [p for p in call["parts"] if p["type"] == "tool_call"]
        assert tool_call["arguments"] == {"host": "[ip]", "owner": {"email": "[email]"}}
        response_parts = [
            part
            for message in second.attributes["gen_ai.input.messages"]
            for part in message["parts"]
            if part["type"] == "tool_call_response"
        ]
        assert response_parts, "the second call carries the tool result"

        captured = [s.attributes or {} for s in spans]
        if capture_content == "SPAN_AND_EVENT":
            captured += [e.attributes or {} for e in details_events(log_exporter)]
        text = " ".join(t for attributes in captured for t in content_strings(attributes))
        assert "[ip]" in text
        assert "[email]" in text
        for raw in ("10.1.2.3", "192.168.1.20", "oncall@example.com", "admin@example.com"):
            assert raw not in text, raw


class TestChatWithRetryVector:
    """_shared/test-vectors/chat-with-retry.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-retry.json")

    def test_retry_leaves_a_failed_attempt(self, vector, span_exporter, delta_metrics):
        setup = vector["setup"]
        second = vector["mock_behavior"]["attempt_2"]
        retry_metric = next(
            m for m in vector["expected_metrics"] if m["name"] == "base14.gen_ai.retry.count"
        )

        assert "raise Exception" in vector["mock_behavior"]["attempt_1"]
        primary = ScriptedChatModel(
            provider=setup["provider"],
            model=setup["model"],
            script=[
                Exception("Rate limit"),
                answer(second["content"], second["input_tokens"], second["output_tokens"]),
            ],
        )
        assert run_agent(primary) == second["content"]

        failed, succeeded = chat_spans(span_exporter.get_finished_spans(), setup["model"])
        assert failed.status.status_code is StatusCode.ERROR
        assert succeeded.status.status_code is not StatusCode.ERROR
        assert succeeded.attributes["gen_ai.usage.input_tokens"] == second["input_tokens"]
        assert succeeded.attributes["gen_ai.usage.output_tokens"] == second["output_tokens"]

        points = Points(delta_metrics)
        assert (
            points.total("base14.gen_ai.retry.count", retry_metric["attrs"])
            == (retry_metric["value"])
        )
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        ok = {"gen_ai.request.model": setup["model"]}
        assert (
            points.total("gen_ai.client.inference.operation.input_tokens", ok)
            == (second["input_tokens"])
        )
        assert_usage_counters(points, vector)


class TestChatWithFallbackVector:
    """_shared/test-vectors/chat-with-fallback.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-with-fallback.json")

    def test_primary_fails_and_fallback_answers(self, vector, span_exporter, delta_metrics):
        setup = vector["setup"]
        served = vector["mock_behavior"]["fallback"]
        by_name = {m["name"]: m for m in vector["expected_metrics"]}

        primary = ScriptedChatModel(
            provider=setup["primary_provider"],
            model=setup["primary_model"],
            script=[Exception("Service unavailable")] * 3,
        )
        fallback = ScriptedChatModel(
            provider=setup["fallback_provider"],
            model=setup["fallback_model"],
            script=[answer(served["content"], served["input_tokens"], served["output_tokens"])],
        )
        assert run_agent(primary, fallback) == served["content"]

        spans = span_exporter.get_finished_spans()
        primary_spans = chat_spans(spans, setup["primary_model"])
        assert len(primary_spans) == 3, "one span per attempt"
        assert all(s.status.status_code is StatusCode.ERROR for s in primary_spans)
        (fallback_span,) = chat_spans(spans, setup["fallback_model"])
        assert fallback_span.status.status_code is not StatusCode.ERROR
        assert fallback_span.attributes["gen_ai.provider.name"] == setup["fallback_provider"]
        assert fallback_span.attributes["gen_ai.usage.input_tokens"] == served["input_tokens"]

        agent_span = next(s for s in spans if s.name == f"invoke_agent {AGENT_NAME}")
        assert agent_span.status.status_code is not StatusCode.ERROR
        assert agent_span.attributes["gen_ai.fallback.triggered"] is True
        event = next(e for e in agent_span.events if e.name == "provider_fallback")
        assert event.attributes["base14.gen_ai.fallback.provider"] == setup["fallback_provider"]

        points = Points(delta_metrics)
        assert (
            points.total("base14.gen_ai.retry.count")
            == by_name["base14.gen_ai.retry.count"]["value"]
        )
        for name in ("base14.gen_ai.fallback.count", "base14.gen_ai.error.count"):
            assert points.total(name, by_name[name]["attrs"]) == by_name[name]["value"], name
        assert (
            points.total("base14.gen_ai.cost", {"gen_ai.request.model": setup["fallback_model"]})
            > 0
        )
        assert (
            points.of("base14.gen_ai.cost", {"gen_ai.request.model": setup["primary_model"]}) == []
        )
        failed = {"gen_ai.request.model": setup["primary_model"], "error.type": "Exception"}
        assert len(points.of("gen_ai.client.inference.duration", failed)) == 1
        assert points.of("gen_ai.client.inference.operation.input_tokens", failed) == [0]
        assert_usage_counters(points, vector)


class TestChatFailedVector:
    """_shared/test-vectors/chat-failed.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-failed.json")

    def test_failed_call_records_duration_and_no_usage(
        self, vector, span_exporter, log_exporter, delta_metrics
    ):
        setup = vector["setup"]
        assert setup["fallback_provider"] is None
        primary = ScriptedChatModel(
            provider=setup["provider"],
            model=setup["model"],
            script=[Exception("Service unavailable")] * 3,
        )
        with pytest.raises(Exception, match="Service unavailable"):
            run_agent(primary)

        spans = chat_spans(span_exporter.get_finished_spans(), setup["model"])
        assert len(spans) == 3, "one span per attempt"
        error_type = vector["expected_error"]["error.type"]
        for span in spans:
            assert span.status.status_code is StatusCode.ERROR
            assert span.attributes["error.type"] == error_type

        points = Points(delta_metrics)
        by_name = {m["name"]: m for m in vector["expected_metrics"]}
        for name in (
            "gen_ai.client.inference.duration",
            "gen_ai.client.inference.operation.input_tokens",
            "gen_ai.client.inference.operation.output_tokens",
        ):
            every = by_name[name]["every_record"]
            assert points.attributes(name), name
            for attrs in points.attributes(name):
                assert {k: attrs.get(k) for k in every["attrs"]} == every["attrs"], name
            if "value" in every:
                assert set(points.of(name)) == {every["value"]}, name
        assert all(value > 0 for value in points.of("gen_ai.client.inference.duration"))
        assert (
            points.total("base14.gen_ai.retry.count")
            == by_name["base14.gen_ai.retry.count"]["value"]
        )
        errors = by_name["base14.gen_ai.error.count"]
        assert points.total("base14.gen_ai.error.count", errors["attrs"]) == errors["value"]
        for absent in vector["not_expected"]:
            assert points.of(absent["metric"]) == [], absent["metric"]
        assert_usage_counters(points, vector)
        assert details_events(log_exporter) == [], "content capture is off"


class TestChatZeroOutputTokensVector:
    """_shared/test-vectors/chat-zero-output-tokens.json"""

    @pytest.fixture
    def vector(self) -> dict[str, Any]:
        return load_vector("chat-zero-output-tokens.json")

    def test_zero_count_records_no_counter_point(self, vector, span_exporter, delta_metrics):
        request = vector["input"]
        mock = vector["mock_response"]
        primary = ScriptedChatModel(
            provider=request["provider"],
            model=request["model"],
            script=[answer(mock["content"], mock["input_tokens"], mock["output_tokens"])],
        )
        run_agent(primary, question=request["prompt"])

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
