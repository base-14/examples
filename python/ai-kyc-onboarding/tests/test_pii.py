import json

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.instrumented import InstrumentationSettings, instrument_model

from kyc_onboarding.pii import scrub, scrub_attribute, scrubbed_content_attributes
from kyc_onboarding.telemetry import CostAndErrorAttributingSpanExporter


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mail jane@example.com now", "mail [EMAIL] now"),
        ("login from 192.168.7.9 failed", "login from [IP] failed"),
        ("server 10.9.8.7.", "server [IP]."),
        ("call 415-555-0100 or (415) 555-0101.", "call [PHONE] or [PHONE]."),
    ],
)
def test_scrubs_emails_ipv4_addresses_and_phone_numbers(text: str, expected: str) -> None:
    assert scrub(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "case KYC-2026-0042 for company 09446231",
        "release v1.2.3.4, build 1.2.3.4.5, octet 256.1.1.1",
        "epoch 1735084800 and 415-555-01000",
    ],
)
def test_leaves_ids_versions_and_bare_digit_runs_alone(text: str) -> None:
    assert scrub(text) == text


def test_json_content_is_scrubbed_value_by_value_and_stays_json() -> None:
    content = json.dumps([{"role": "user", "parts": [{"content": "Contact:\njane@example.com"}]}])

    scrubbed = scrub_attribute(content)

    assert isinstance(scrubbed, str)
    assert json.loads(scrubbed) == [{"role": "user", "parts": [{"content": "Contact:\n[EMAIL]"}]}]


def test_clean_content_is_left_out_of_the_changed_attributes() -> None:
    attributes = {
        "gen_ai.input.messages": json.dumps([{"content": "nothing to scrub"}]),
        "gen_ai.tool.call.result": json.dumps({"ip": "10.0.0.1"}),
        "server.address": "10.0.0.1",
    }

    assert scrubbed_content_attributes(attributes) == {
        "gen_ai.tool.call.result": json.dumps({"ip": "[IP]"}),
    }


PROMPT = "Applicant jane@example.com, phone 415-555-0100, registered from 172.16.4.5"
RESPONSE = "Reached jane@example.com"


def _respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart(RESPONSE)])


def test_exported_agent_spans_carry_no_raw_pii() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "test"}))
    provider.add_span_processor(SimpleSpanProcessor(CostAndErrorAttributingSpanExporter(exporter)))
    settings = InstrumentationSettings(tracer_provider=provider, include_content=True)
    agent = Agent(instrument_model(FunctionModel(_respond, model_name="probe"), settings))

    agent.run_sync(PROMPT)

    (chat_span,) = [s for s in exporter.get_finished_spans() if s.name.startswith("chat ")]
    attributes = dict(chat_span.attributes or {})
    exported = str(attributes)
    for raw in ("jane@example.com", "415-555-0100", "172.16.4.5"):
        assert raw not in exported
    assert "[EMAIL]" in str(attributes["gen_ai.input.messages"])
    assert "[PHONE]" in str(attributes["gen_ai.input.messages"])
    assert "[IP]" in str(attributes["gen_ai.input.messages"])
    assert "[EMAIL]" in str(attributes["gen_ai.output.messages"])


def _fail_with_pii(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    raise ValueError(f"model rejected: {PROMPT}")


def test_exception_events_and_status_description_carry_no_raw_pii() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "test"}))
    provider.add_span_processor(SimpleSpanProcessor(CostAndErrorAttributingSpanExporter(exporter)))
    settings = InstrumentationSettings(tracer_provider=provider, include_content=True)
    agent = Agent(instrument_model(FunctionModel(_fail_with_pii, model_name="probe"), settings))

    with pytest.raises(ValueError, match="model rejected"):
        agent.run_sync(PROMPT)

    spans = exporter.get_finished_spans()
    exception_events = [e for s in spans for e in s.events if e.name == "exception"]
    assert exception_events
    assert any(s.status.description for s in spans)
    for span in spans:
        exported = str([dict(e.attributes or {}) for e in span.events]) + str(
            span.status.description
        )
        for raw in ("jane@example.com", "415-555-0100", "172.16.4.5"):
            assert raw not in exported, span.name
    assert "[EMAIL]" in str(exception_events[0].attributes)


def test_any_event_attribute_is_scrubbed_and_clean_events_are_kept() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "test"}))
    provider.add_span_processor(SimpleSpanProcessor(CostAndErrorAttributingSpanExporter(exporter)))
    with provider.get_tracer("test").start_as_current_span("chat probe") as span:
        span.add_event("ollama.input_transformations", {"before": PROMPT, "count": 1})
        span.add_event("clean", {"note": "nothing to scrub"})
    provider.shutdown()

    (exported,) = exporter.get_finished_spans()
    transformed, clean = exported.events
    assert dict(transformed.attributes or {}) == {
        "before": "Applicant [EMAIL], phone [PHONE], registered from [IP]",
        "count": 1,
    }
    assert dict(clean.attributes or {}) == {"note": "nothing to scrub"}
