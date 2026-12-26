"""Agent and retrieval metrics for the spans this example writes itself.

The pipeline's `invoke_agent {name}` spans and the research agent's retrieval span
are hand-written, so no instrumentation records their metrics. This module records
`gen_ai.invoke_agent.duration`, `gen_ai.invoke_agent.inference_calls`,
`gen_ai.invoke_agent.tool_calls` and `gen_ai.retrieval.duration`, with the names,
units and bucket boundaries in `_shared/llm-gateway-contract.yaml`. Inference calls
are counted as the GenAI instrumentations start their model call spans, so every
attempt counts, failed ones included. The agents call no tools, so tool calls are 0.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from opentelemetry import metrics


DURATION_BUCKETS = [
    0.01,
    0.02,
    0.04,
    0.08,
    0.16,
    0.32,
    0.64,
    1.28,
    2.56,
    5.12,
    10.24,
    20.48,
    40.96,
    81.92,
]
AGENT_DURATION_BUCKETS = [
    0.1,
    0.2,
    0.4,
    0.8,
    1.6,
    3.2,
    6.4,
    12.8,
    25.6,
    51.2,
    102.4,
    204.8,
    409.6,
    900,
    1800,
    3600,
    7200,
    14400,
    43200,
    86400,
]
CALL_COUNT_BUCKETS = [1, 2, 4, 8, 16, 32, 64, 128]

_meter = metrics.get_meter("gen_ai.agent")
_agent_duration = _meter.create_histogram(
    "gen_ai.invoke_agent.duration",
    unit="s",
    description="End-to-end duration of one in-process agent invocation",
    explicit_bucket_boundaries_advisory=AGENT_DURATION_BUCKETS,
)
_inference_calls = _meter.create_histogram(
    "gen_ai.invoke_agent.inference_calls",
    unit="{inference_call}",
    description="Inference calls issued by one agent invocation, failed ones included",
    explicit_bucket_boundaries_advisory=CALL_COUNT_BUCKETS,
)
_tool_calls = _meter.create_histogram(
    "gen_ai.invoke_agent.tool_calls",
    unit="{tool_call}",
    description="Client-side tool calls issued by one agent invocation",
    explicit_bucket_boundaries_advisory=CALL_COUNT_BUCKETS,
)
_retrieval_duration = _meter.create_histogram(
    "gen_ai.retrieval.duration",
    unit="s",
    description="Duration of a retrieval operation, from query to returned documents",
    explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
)


@dataclass
class AgentRun:
    """Counts what one agent invocation issues."""

    name: str
    inference_calls: int = 0


_agent_run: ContextVar[AgentRun | None] = ContextVar("agent_run", default=None)


def count_inference_call() -> None:
    """Counts a model call against the agent invocation it runs in, if any."""
    run = _agent_run.get()
    if run is not None:
        run.inference_calls += 1


@contextmanager
def agent_run_metrics(name: str) -> Iterator[AgentRun]:
    """Records the agent metrics for the invocation inside, failed ones included."""
    run = AgentRun(name=name)
    token = _agent_run.set(run)
    start = time.perf_counter()
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": name,
    }
    try:
        yield run
    except Exception as exc:
        attributes["error.type"] = type(exc).__qualname__
        raise
    finally:
        _agent_run.reset(token)
        _agent_duration.record(time.perf_counter() - start, attributes)
        counts = {k: v for k, v in attributes.items() if k != "error.type"}
        _inference_calls.record(run.inference_calls, counts)
        _tool_calls.record(0, counts)


@contextmanager
def retrieval_metrics() -> Iterator[None]:
    """Records `gen_ai.retrieval.duration` for the retrieval inside, failed ones included."""
    start = time.perf_counter()
    attributes: dict[str, Any] = {"gen_ai.operation.name": "retrieval"}
    try:
        yield
    except Exception as exc:
        attributes["error.type"] = type(exc).__qualname__
        raise
    finally:
        _retrieval_duration.record(time.perf_counter() - start, attributes)
