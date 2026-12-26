"""The agent and retrieval metrics recorded for the example's hand-written spans."""

import pytest
from tenacity import wait_none

from sales_intelligence.genai_metrics import agent_run_metrics, retrieval_metrics
from sales_intelligence.llm import AnthropicProvider
from tests.sdk_transports import anthropic_message, anthropic_responses
from tests.telemetry_capture import Points
from tests.test_llm_vectors import client_for


REPLY = {
    "content": "ok",
    "input_tokens": 5,
    "output_tokens": 2,
    "model": "claude-sonnet-4-20250514",
    "response_id": "msg_1",
    "finish_reason": "end_turn",
}
SETUP = {
    "provider": "anthropic",
    "model": "claude-sonnet-4-20250514",
    "fallback_provider": "anthropic",
    "fallback_model": "claude-sonnet-4-20250514",
}
AGENT = {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "enrich"}


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(AnthropicProvider.generate.retry, "wait", wait_none())


async def test_agent_run_counts_every_inference_attempt(delta_metrics):
    with (
        anthropic_responses([429, anthropic_message(REPLY), anthropic_message(REPLY)]),
        agent_run_metrics("enrich"),
    ):
        client = client_for(SETUP)
        await client.generate(prompt="a", system="s")
        await client.generate(prompt="b", system="s")

    points = Points(delta_metrics)
    assert points.count("gen_ai.invoke_agent.duration", AGENT) == 1
    assert points.of("gen_ai.invoke_agent.duration", {"error.type": "RuntimeError"}) == []
    assert points.of("gen_ai.invoke_agent.inference_calls", AGENT) == [3]
    assert points.of("gen_ai.invoke_agent.tool_calls", AGENT) == [0]


async def test_failed_agent_run_records_error_type(delta_metrics):
    with pytest.raises(RuntimeError), agent_run_metrics("enrich"):
        raise RuntimeError("boom")

    points = Points(delta_metrics)
    assert (
        points.count("gen_ai.invoke_agent.duration", {**AGENT, "error.type": "RuntimeError"}) == 1
    )
    assert points.of("gen_ai.invoke_agent.inference_calls", AGENT) == [0]


async def test_model_calls_outside_an_agent_run_are_not_counted(delta_metrics):
    with anthropic_responses([anthropic_message(REPLY)]):
        await client_for(SETUP).generate(prompt="a", system="s")

    assert Points(delta_metrics).of("gen_ai.invoke_agent.inference_calls") == []


def test_retrieval_records_duration(delta_metrics):
    with retrieval_metrics():
        pass
    with pytest.raises(LookupError), retrieval_metrics():
        raise LookupError("no index")

    points = Points(delta_metrics)
    retrieval = {"gen_ai.operation.name": "retrieval"}
    assert points.count("gen_ai.retrieval.duration", retrieval) == 2
    assert (
        points.count("gen_ai.retrieval.duration", {**retrieval, "error.type": "LookupError"}) == 1
    )
