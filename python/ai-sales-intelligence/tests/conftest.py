"""Pytest fixtures for AI Sales Intelligence tests."""

import os
from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest
from opentelemetry import metrics, trace
from opentelemetry.instrumentation.genai.anthropic import AnthropicInstrumentor
from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from sales_intelligence.database import Base
from sales_intelligence.genai_spans import GenAISpanExporter, LLMCallAttributesProcessor


os.environ["OTEL_ENABLED"] = "false"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"

# Registered here, before any test module imports sales_intelligence.llm, so the
# tracer and the metric instruments that module creates at import time write into
# these in-memory collectors. DELTA_METRIC_READER reports only what was recorded
# since its last collection, so a test can see whether a data point was written at all.
SPAN_EXPORTER = InMemorySpanExporter()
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

# The same GenAI instrumentations the app enables, so the tests see the spans and
# metrics they create when the real SDKs run against the mock transports.
AnthropicInstrumentor().instrument()
OpenAIInstrumentor().instrument()


@pytest.fixture
def capture_content(monkeypatch):
    """Re-instruments with `SPAN_ONLY` capture. The instrumentations read the variable once,
    when they are instrumented, so setting it inside a test changes nothing on its own."""

    def reinstrument() -> None:
        for instrumentor in (AnthropicInstrumentor(), OpenAIInstrumentor()):
            instrumentor.uninstrument()
            instrumentor.instrument()

    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "SPAN_ONLY")
    reinstrument()
    yield
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
    reinstrument()


@pytest.fixture
def delta_metrics() -> InMemoryMetricReader:
    """The delta reader, with everything recorded before the test already collected."""
    DELTA_METRIC_READER.get_metrics_data()
    return DELTA_METRIC_READER


@pytest.fixture
def span_exporter() -> InMemorySpanExporter:
    """In-memory span exporter, cleared before each test that uses it."""
    SPAN_EXPORTER.clear()
    return SPAN_EXPORTER


@pytest.fixture
async def async_engine():
    """Create async SQLite engine for testing."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(async_engine) -> AsyncGenerator[AsyncSession]:
    """Create async session for testing."""
    async_session = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with async_session() as session:
        yield session


@pytest.fixture
def mock_anthropic_response():
    """Mock Anthropic API response."""
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text='{"key": "value"}')]
    mock_response.usage = MagicMock(input_tokens=100, output_tokens=50)
    return mock_response


@pytest.fixture
def mock_llm_client(mock_anthropic_response):
    """Mock LLM client."""
    client = AsyncMock()
    client.generate = AsyncMock(return_value='{"industry": "tech", "company_size": "startup"}')
    return client
