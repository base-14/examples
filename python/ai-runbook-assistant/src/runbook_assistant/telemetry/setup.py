"""OpenTelemetry bootstrap: providers, exporters and instrumentation.

`setup_telemetry()` runs in the FastAPI lifespan, before the agent is built. FastAPI
traces requests itself, configured by `FASTAPI_TELEMETRY`. LangChain is traced by the
OpenTelemetry GenAI LangChain instrumentation, and the spans it creates are enriched
by `telemetry/genai_spans.py`.
"""

import logging
from collections.abc import MutableMapping
from typing import Any

from fastapi.telemetry import TelemetryConfig
from opentelemetry import logs, metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.genai.langchain import LangChainInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from runbook_assistant.config import get_settings
from runbook_assistant.db import database_endpoint
from runbook_assistant.telemetry.genai_spans import (
    DataSource,
    GenAIEventProcessor,
    GenAISpanExporter,
    RunAttributesProcessor,
)


logger = logging.getLogger(__name__)
_APP_VERSION = "1.0.0"


def build_resource() -> Resource:
    """Resource with the dual-key environment convention."""
    s = get_settings()
    return Resource.create(
        {
            "service.name": s.otel_service_name,
            "service.version": _APP_VERSION,
            # Dual-key: Scout UI filters on lowercase `environment`.
            "deployment.environment.name": s.scout_environment,
            "environment": s.scout_environment,
        }
    )


def setup_telemetry(engine: Any = None) -> tuple[trace.Tracer, metrics.Meter]:
    s = get_settings()
    if not s.otel_enabled:
        logger.info("OpenTelemetry disabled")
        return (
            trace.get_tracer(s.otel_service_name),
            metrics.get_meter(s.otel_service_name),
        )

    resource = build_resource()

    address, port = database_endpoint(s.database_url)
    trace_provider = TracerProvider(resource=resource)
    trace_provider.add_span_processor(
        RunAttributesProcessor(DataSource(id=s.data_source_id, address=address, port=port))
    )
    trace_provider.add_span_processor(
        BatchSpanProcessor(
            GenAISpanExporter(
                OTLPSpanExporter(endpoint=f"{s.otel_exporter_otlp_endpoint}/v1/traces")
            )
        )
    )
    trace.set_tracer_provider(trace_provider)

    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{s.otel_exporter_otlp_endpoint}/v1/metrics"),
        export_interval_millis=10000,
    )
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))

    # OTLP logs carry the active trace_id/span_id for trace<>log correlation.
    # GenAIEventProcessor handles the instrumentation's details event.
    log_provider = LoggerProvider(resource=resource)
    log_provider.add_log_record_processor(
        GenAIEventProcessor(
            BatchLogRecordProcessor(
                OTLPLogExporter(endpoint=f"{s.otel_exporter_otlp_endpoint}/v1/logs")
            )
        )
    )
    logs.set_logger_provider(log_provider)
    level = logging.getLevelNamesMapping().get(s.log_level, logging.INFO)
    logging.getLogger().setLevel(level)
    logging.getLogger().addHandler(LoggingHandler(level=level, logger_provider=log_provider))

    HTTPXClientInstrumentor().instrument()
    LoggingInstrumentor().instrument(set_logging_format=True)
    if engine is not None:
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)

    # LangChain: invoke_agent, chat, execute_tool and retrieval spans, their
    # gen_ai.* metrics and the details event, from LangChain's callbacks.
    LangChainInstrumentor().instrument()

    return (
        trace.get_tracer(s.otel_service_name),
        metrics.get_meter(s.otel_service_name),
    )


HEALTH_CHECK_PATHS = frozenset({"/healthz", "/readyz"})


def skip_health_checks(scope: MutableMapping[str, Any]) -> bool:
    """Keep the health checks out of FastAPI's request spans and metrics."""
    return scope.get("path") in HEALTH_CHECK_PATHS


# Routes, and the spans they start, run directly under the server span rather than
# under FastAPI's operation spans, so trace.get_current_span() in a route is the request span.
FASTAPI_TELEMETRY: TelemetryConfig = {"exclude": skip_health_checks, "operation_spans": False}
