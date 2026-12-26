"""Enrichment of the model call spans the OpenTelemetry GenAI instrumentations create.

LlamaIndex's OpenAI, OpenAI-compatible, Anthropic and Google Gen AI integrations call
those SDKs, and the SDKs' instrumentations open one `chat {model}` span per call. They
do not know which endpoint the call served or what content it reviewed, and the OpenAI
instrumentation names the provider `openai` for any OpenAI-compatible endpoint, Ollama's
included. `LLMCallAttributesProcessor` adds the request context and the real provider
when the span starts. `GenAISpanExporter` adds the cost and scrubs PII from captured
content when the span is exported, because both need values that exist only once the
call has finished.

The instrumentations also emit a `gen_ai.client.inference.operation.details` log record
per call whenever a logger is enabled. `GenAIEventProcessor` drops it when content
capture is off and scrubs PII from the content it carries otherwise. Captured content
is structured (messages, parts, tool call arguments), so every string inside it is
scrubbed, and message text is capped per text value at the limits in
`_shared/llm-gateway-contract.yaml`.
"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry.sdk.logs import LogRecordProcessor, ReadWriteLogRecord
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.util import BoundedList
from opentelemetry.util.genai.types import ContentCapturingMode
from opentelemetry.util.genai.utils import get_content_capturing_mode

from content_quality.pii import scrub_content
from content_quality.pricing import calculate_cost


GENAI_INSTRUMENTATION_SCOPES = (
    "opentelemetry.instrumentation.genai.",
    "opentelemetry.instrumentation.google_genai",
)
MODEL_CALL_OPERATIONS = frozenset({"chat", "generate_content", "text_completion"})
# Content attributes and the cap on each text value inside them. None keeps the length.
CONTENT_LIMITS: dict[str, int | None] = {
    "gen_ai.input.messages": 1000,
    "gen_ai.output.messages": 2000,
    "gen_ai.system_instructions": 500,
    "gen_ai.tool.definitions": None,
}
COST_ATTRIBUTE = "base14.gen_ai.cost_usd"
DETAILS_EVENT = "gen_ai.client.inference.operation.details"

type AttributeValue = str | bool | int | float


@dataclass(frozen=True)
class LLMCallAttributes:
    """What the application knows about one model call that the instrumentation does not."""

    provider: str
    endpoint: str = ""
    content_type: str = ""
    content_length: int = 0


_llm_call: ContextVar[LLMCallAttributes | None] = ContextVar("llm_call", default=None)


@contextmanager
def llm_call_attributes(call: LLMCallAttributes) -> Iterator[None]:
    """Model call spans started inside carry the call's endpoint, content and provider."""
    token = _llm_call.set(call)
    try:
        yield
    finally:
        _llm_call.reset(token)


def _is_genai_instrumentation_span(span: ReadableSpan) -> bool:
    scope = span.instrumentation_scope.name if span.instrumentation_scope else ""
    return scope.startswith(GENAI_INSTRUMENTATION_SCOPES)


class LLMCallAttributesProcessor(SpanProcessor):
    """Adds the request context and the provider to model call spans as they start."""

    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        call = _llm_call.get()
        if call is None or not _is_genai_instrumentation_span(span):
            return
        attributes: dict[str, AttributeValue] = {
            "gen_ai.provider.name": call.provider,
            "base14.content.type": call.content_type,
            "base14.content.length": call.content_length,
        }
        if call.endpoint:
            attributes["base14.endpoint"] = call.endpoint
        span.set_attributes(attributes)


def _as_token_count(value: object) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def scrubbed_content(attributes: Mapping[str, Any]) -> dict[str, Any]:
    """The content attributes present, with every string scrubbed and message text capped."""
    return {
        key: scrub_content(attributes[key], limit)
        for key, limit in CONTENT_LIMITS.items()
        if key in attributes
    }


def _derived_attributes(span: ReadableSpan) -> dict[str, Any]:
    attributes = span.attributes or {}
    if attributes.get("gen_ai.operation.name") not in MODEL_CALL_OPERATIONS:
        return {}
    derived: dict[str, Any] = {}
    model = attributes.get("gen_ai.response.model") or attributes.get("gen_ai.request.model")
    if model is not None:
        derived[COST_ATTRIBUTE] = calculate_cost(
            str(model),
            _as_token_count(attributes.get("gen_ai.usage.input_tokens")),
            _as_token_count(attributes.get("gen_ai.usage.output_tokens")),
        )
    derived.update(scrubbed_content(attributes))
    return derived


def _with_attributes(span: ReadableSpan, derived: dict[str, Any]) -> ReadableSpan:
    """A finished span's attributes are frozen, so the span is rebuilt with the additions."""
    events = BoundedList.from_seq(None, span.events)
    events.dropped = span.dropped_events
    links = BoundedList.from_seq(None, span.links)
    links.dropped = span.dropped_links
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes={**(span.attributes or {}), **derived},
        events=events,
        links=links,
        kind=span.kind,
        instrumentation_scope=span.instrumentation_scope,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
    )


class GenAISpanExporter(SpanExporter):
    """Adds the cost to model call spans and scrubs PII from their captured content."""

    def __init__(self, wrapped: SpanExporter) -> None:
        self._wrapped = wrapped

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        exported = []
        for span in spans:
            derived = _derived_attributes(span) if _is_genai_instrumentation_span(span) else {}
            exported.append(_with_attributes(span, derived) if derived else span)
        return self._wrapped.export(exported)

    def shutdown(self) -> None:
        self._wrapped.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._wrapped.force_flush(timeout_millis)


def _captures_content() -> bool:
    return get_content_capturing_mode() is not ContentCapturingMode.NO_CONTENT


class GenAIEventProcessor(LogRecordProcessor):
    """Drops the details event when content capture is off and scrubs its content otherwise."""

    def __init__(self, wrapped: LogRecordProcessor) -> None:
        self._wrapped = wrapped

    def enabled(self, *, event_name: str | None = None, **kwargs: Any) -> bool:
        if event_name == DETAILS_EVENT and not _captures_content():
            return False
        return self._wrapped.enabled(event_name=event_name, **kwargs)

    def on_emit(self, log_record: ReadWriteLogRecord) -> None:
        record = log_record.log_record
        if record.event_name == DETAILS_EVENT:
            if not _captures_content():
                return
            attributes = record.attributes or {}
            record.attributes = {**attributes, **scrubbed_content(attributes)}
        self._wrapped.on_emit(log_record)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        self._wrapped.shutdown(timeout_millis=timeout_millis, **kwargs)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._wrapped.force_flush(timeout_millis)
