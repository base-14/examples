from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from opentelemetry import logs, metrics, trace
from opentelemetry.instrumentation.genai.anthropic import AnthropicInstrumentor
from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import content_quality.telemetry as telemetry_mod
from content_quality.genai_spans import (
    GenAIEventProcessor,
    GenAISpanExporter,
    LLMCallAttributesProcessor,
)


# Registered here, before any test module imports content_quality.main, so the
# tracer and the metric instruments that content_quality.services.llm and
# content_quality.services.analyzer create at import time write into these
# in-memory collectors. OTEL_SDK_DISABLED is left unset: that flag makes the
# OTel API return no-op tracers/meters regardless of which provider is
# registered, which would defeat these in-memory collectors. The logger provider
# runs the details event through the same processor the app uses.
# DELTA_METRIC_READER reports only what was recorded since its last collection,
# so a test can see whether a data point was written at all.
SPAN_EXPORTER = InMemorySpanExporter()
LOG_EXPORTER = InMemoryLogRecordExporter()
METRIC_READER = InMemoryMetricReader()
DELTA_METRIC_READER = InMemoryMetricReader(
    preferred_temporality={
        Counter: AggregationTemporality.DELTA,
        Histogram: AggregationTemporality.DELTA,
    }
)

_tracer_provider = TracerProvider()
_tracer_provider.add_span_processor(LLMCallAttributesProcessor())
_tracer_provider.add_span_processor(SimpleSpanProcessor(GenAISpanExporter(SPAN_EXPORTER)))
trace.set_tracer_provider(_tracer_provider)
metrics.set_meter_provider(MeterProvider(metric_readers=[METRIC_READER, DELTA_METRIC_READER]))
_logger_provider = LoggerProvider()
_logger_provider.add_log_record_processor(
    GenAIEventProcessor(SimpleLogRecordProcessor(LOG_EXPORTER))
)
logs.set_logger_provider(_logger_provider)
OpenAIInstrumentor().instrument()
AnthropicInstrumentor().instrument()


# content_quality.main calls setup_telemetry(...) at import time, which would
# otherwise build real OTLP exporters pointed at a collector that isn't
# running. Stub it out only for that one import: main.py binds the name via
# `from content_quality.telemetry import setup_telemetry`, so the patch only
# needs to be active while that import statement executes.
def _noop_setup_telemetry(*_args: object, **_kwargs: object) -> tuple[trace.Tracer, metrics.Meter]:
    return trace.get_tracer("test"), metrics.get_meter("test")


with patch.object(telemetry_mod, "setup_telemetry", _noop_setup_telemetry):
    from content_quality.main import app

from content_quality.models.responses import (  # noqa: E402
    ContentIssue,
    ImprovementSuggestion,
    ImproveResult,
    ReviewResult,
    ScoreBreakdown,
    ScoreResult,
)


@pytest.fixture
def span_exporter() -> InMemorySpanExporter:
    """In-memory span exporter, cleared before each test that uses it."""
    SPAN_EXPORTER.clear()
    return SPAN_EXPORTER


@pytest.fixture
def log_exporter() -> InMemoryLogRecordExporter:
    """In-memory log record exporter, cleared before each test that uses it."""
    LOG_EXPORTER.clear()
    return LOG_EXPORTER


@pytest.fixture
def delta_metrics() -> InMemoryMetricReader:
    """The delta reader, with everything recorded before the test already collected."""
    DELTA_METRIC_READER.get_metrics_data()
    return DELTA_METRIC_READER


def _reinstrument() -> None:
    for instrumentor in (OpenAIInstrumentor(), AnthropicInstrumentor()):
        instrumentor.uninstrument()
        instrumentor.instrument()


@pytest.fixture(params=["SPAN_ONLY", "SPAN_AND_EVENT"])
def capture_content(request, monkeypatch):
    """Re-instruments with content capture on, returning the mode. The instrumentations
    read the variable once, when they are instrumented, so setting it inside a test
    changes nothing on its own."""
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", request.param)
    _reinstrument()
    yield request.param
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
    _reinstrument()


@pytest.fixture
def metric_reader() -> InMemoryMetricReader:
    """In-memory metric reader for tests that assert on recorded metrics."""
    return METRIC_READER


@pytest.fixture
def mock_analyzer() -> AsyncMock:
    analyzer = AsyncMock()
    analyzer.review.return_value = ReviewResult(
        issues=[
            ContentIssue(
                type="grammar",
                description="Missing comma after introductory phrase",
                location="sentence 1",
                severity="low",
            )
        ],
        summary="Minor grammar issue found",
        overall_quality="good",
    )
    analyzer.improve.return_value = ImproveResult(
        suggestions=[
            ImprovementSuggestion(
                original="This is very good",
                improved="This is effective",
                reason="Avoid vague qualifiers",
            )
        ],
        summary="One suggestion for clarity",
    )
    analyzer.score.return_value = ScoreResult(
        score=82,
        breakdown=ScoreBreakdown(clarity=85, accuracy=80, engagement=82, originality=78),
        summary="Good quality content overall",
    )
    return analyzer


@pytest.fixture
def client(mock_analyzer: AsyncMock) -> TestClient:
    app.state.analyzer = mock_analyzer
    return TestClient(app)
