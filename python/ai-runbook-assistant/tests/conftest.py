import pytest
from opentelemetry import logs, metrics, trace
from opentelemetry.instrumentation.genai.langchain import LangChainInstrumentor
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from runbook_assistant.telemetry.genai_spans import (
    DataSource,
    GenAIEventProcessor,
    GenAISpanExporter,
    RunAttributesProcessor,
)


# Registered at import, before any test module builds an agent or a metric
# instrument, so the global tracer, meter and logger write into these collectors,
# through the same processors and exporter the app uses. DELTA_METRIC_READER
# reports only what was recorded since its last collection, so a test can see
# whether a data point was written at all.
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
_tracer_provider.add_span_processor(
    RunAttributesProcessor(DataSource(id="runbooks", address="postgres", port=5432))
)
_tracer_provider.add_span_processor(SimpleSpanProcessor(GenAISpanExporter(SPAN_EXPORTER)))
trace.set_tracer_provider(_tracer_provider)
metrics.set_meter_provider(MeterProvider(metric_readers=[METRIC_READER, DELTA_METRIC_READER]))
_logger_provider = LoggerProvider()
_logger_provider.add_log_record_processor(
    GenAIEventProcessor(SimpleLogRecordProcessor(LOG_EXPORTER))
)
logs.set_logger_provider(_logger_provider)
LangChainInstrumentor().instrument()


def _settings_env_names() -> set[str]:
    """Env var names that map to Settings fields (so unit tests can isolate
    from a developer's ambient shell, e.g. an exported SCOUT_ENVIRONMENT)."""
    from runbook_assistant.config import Settings

    names: set[str] = set()
    for name, field in Settings.model_fields.items():
        names.add(name.upper())
        alias = getattr(field, "alias", None)
        if alias:
            names.add(alias)
            names.add(alias.upper())
    return names


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch):
    from runbook_assistant.config import Settings, get_settings

    for env_name in _settings_env_names():
        monkeypatch.delenv(env_name, raising=False)
    # ignore a local .env so unit tests assert code defaults
    monkeypatch.setitem(Settings.model_config, "env_file", None)

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def span_exporter() -> InMemorySpanExporter:
    SPAN_EXPORTER.clear()
    return SPAN_EXPORTER


@pytest.fixture
def log_exporter() -> InMemoryLogRecordExporter:
    LOG_EXPORTER.clear()
    return LOG_EXPORTER


@pytest.fixture
def delta_metrics() -> InMemoryMetricReader:
    """The delta reader, with everything recorded before the test already collected."""
    DELTA_METRIC_READER.get_metrics_data()
    return DELTA_METRIC_READER


@pytest.fixture(params=["SPAN_ONLY", "SPAN_AND_EVENT"])
def capture_content(request, monkeypatch) -> str:
    """Re-instruments with content capture on, returning the mode. The instrumentation
    reads the variable once, when it is instrumented, so setting it inside a test
    changes nothing on its own."""
    mode: str = request.param
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", mode)
    LangChainInstrumentor().uninstrument()
    LangChainInstrumentor().instrument()
    yield mode
    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT")
    LangChainInstrumentor().uninstrument()
    LangChainInstrumentor().instrument()


@pytest.fixture
def anthropic_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
