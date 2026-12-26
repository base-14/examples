import atexit
import logging
import os
from collections.abc import MutableMapping
from typing import Any

from fastapi.telemetry import TelemetryConfig
from opentelemetry import logs, metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from content_quality.genai_spans import (
    GenAIEventProcessor,
    GenAISpanExporter,
    LLMCallAttributesProcessor,
)


logger = logging.getLogger(__name__)


def setup_telemetry(
    service_name: str,
    otlp_endpoint: str,
) -> tuple[trace.Tracer, metrics.Meter]:
    """Initialize unified observability.

    Sets up:
    1. Trace provider with OTLP exporter (for spans)
    2. Meter provider with OTLP exporter (for metrics)
    3. Log provider with OTLP exporter (for logs with trace correlation)
    4. Auto-instrumentation for logging (trace_id/span_id correlation)

    5. The OpenTelemetry GenAI instrumentations for the OpenAI, Anthropic and Google
       Gen AI SDKs, which LlamaIndex's integrations call. They record a `chat {model}`
       span, the gen_ai.client.inference.* metrics and a details event per call.
       `genai_spans.py` adds the request context, the provider for Ollama, the cost and
       PII scrubbing to those spans, and handles the details event.

    Args:
        service_name: Service identifier for all telemetry
        otlp_endpoint: OTLP collector endpoint (e.g., "http://otel-collector:4318")

    Returns:
        Tuple of (tracer, meter) for custom instrumentation
    """
    if os.environ.get("OTEL_SDK_DISABLED") == "true":
        logger.info("OpenTelemetry disabled")
        return trace.get_tracer(service_name), metrics.get_meter(service_name)

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": "1.0.0",
            "deployment.environment.name": os.getenv("SCOUT_ENVIRONMENT", "development"),
            "environment": os.getenv("SCOUT_ENVIRONMENT", "development"),
        }
    )

    # Traces
    trace_provider = TracerProvider(resource=resource)
    trace_provider.add_span_processor(LLMCallAttributesProcessor())
    trace_provider.add_span_processor(
        BatchSpanProcessor(
            GenAISpanExporter(OTLPSpanExporter(endpoint=f"{otlp_endpoint}/v1/traces"))
        )
    )
    trace.set_tracer_provider(trace_provider)

    # Metrics
    metric_reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{otlp_endpoint}/v1/metrics"),
        export_interval_millis=10000,
    )
    metric_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    metrics.set_meter_provider(metric_provider)

    # Logs. GenAIEventProcessor handles the instrumentations' details event.
    log_provider = LoggerProvider(resource=resource)
    log_provider.add_log_record_processor(
        GenAIEventProcessor(
            BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{otlp_endpoint}/v1/logs"))
        )
    )
    logs.set_logger_provider(log_provider)
    logging.getLogger().addHandler(LoggingHandler(level=logging.INFO, logger_provider=log_provider))

    # Graceful shutdown: flush buffered telemetry on exit
    atexit.register(trace_provider.shutdown)
    atexit.register(metric_provider.shutdown)
    atexit.register(log_provider.shutdown)

    # Auto-instrumentation: logging (adds trace_id/span_id to log records)
    LoggingInstrumentor().instrument(set_logging_format=True)

    # GenAI: one `chat {model}` span per SDK call, plus the gen_ai.client.inference.* metrics.
    from opentelemetry.instrumentation.genai.anthropic import AnthropicInstrumentor
    from opentelemetry.instrumentation.genai.openai import OpenAIInstrumentor
    from opentelemetry.instrumentation.google_genai import GoogleGenAiSdkInstrumentor

    OpenAIInstrumentor().instrument()
    AnthropicInstrumentor().instrument()
    GoogleGenAiSdkInstrumentor().instrument()

    logger.info(
        "OpenTelemetry initialized",
        extra={"service": service_name, "endpoint": otlp_endpoint},
    )

    return trace.get_tracer(service_name), metrics.get_meter(service_name)


def skip_health_check(scope: MutableMapping[str, Any]) -> bool:
    """Keep the health check out of FastAPI's request spans and metrics."""
    return bool(scope.get("path") == "/health")


# Routes, and the spans they start, run directly under the server span rather than
# under FastAPI's operation spans, so trace.get_current_span() in a route is the request span.
FASTAPI_TELEMETRY: TelemetryConfig = {"exclude": skip_health_check, "operation_spans": False}
