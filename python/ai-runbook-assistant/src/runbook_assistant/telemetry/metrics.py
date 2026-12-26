"""GenAI metric instruments the example records itself.

The LangChain instrumentation records the inference, agent, tool and retrieval
metrics. This module records the embeddings metrics, since the instrumentation
does not trace embeddings calls, and four application counters, which carry the
`base14.` prefix per the naming rule in `_shared/llm-gateway-contract.yaml`.
Names, units and bucket boundaries follow that contract.
"""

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
TOKEN_BUCKETS = [
    1,
    4,
    16,
    64,
    256,
    1024,
    4096,
    16384,
    65536,
    262144,
    1048576,
    4194304,
    16777216,
    67108864,
]


class GenAIMetrics:
    def __init__(self) -> None:
        meter = metrics.get_meter("gen_ai.client")
        self._embeddings_duration = meter.create_histogram(
            "gen_ai.client.embeddings.duration",
            unit="s",
            description="End-to-end duration of an embeddings call",
            explicit_bucket_boundaries_advisory=DURATION_BUCKETS,
        )
        self._embeddings_input_tokens = meter.create_histogram(
            "gen_ai.client.embeddings.operation.input_tokens",
            unit="{token}",
            description="Input tokens per embeddings call; 0 when no response was received or it had no usage",
            explicit_bucket_boundaries_advisory=TOKEN_BUCKETS,
        )
        self._cost = meter.create_counter(
            "base14.gen_ai.cost",
            unit="usd",
            description="Cost of GenAI operations in USD",
        )
        self._retries = meter.create_counter(
            "base14.gen_ai.retry.count",
            unit="{retry}",
            description="Retry attempts, excluding the initial attempt",
        )
        self._fallbacks = meter.create_counter(
            "base14.gen_ai.fallback.count",
            unit="{fallback}",
            description="Fallback provider switches",
        )
        self._errors = meter.create_counter(
            "base14.gen_ai.error.count",
            unit="{error}",
            description="GenAI errors by type",
        )

    def record_embeddings(self, attrs: dict[str, Any], seconds: float, input_tokens: int) -> None:
        self._embeddings_duration.record(seconds, attrs)
        self._embeddings_input_tokens.record(input_tokens, attrs)

    def add_cost(self, attrs: dict[str, Any], usd: float) -> None:
        self._cost.add(usd, attrs)

    def add_retry(self, attrs: dict[str, Any]) -> None:
        self._retries.add(1, attrs)

    def add_fallback(self, attrs: dict[str, Any]) -> None:
        self._fallbacks.add(1, attrs)

    def add_error(self, attrs: dict[str, Any]) -> None:
        self._errors.add(1, attrs)


_metrics: GenAIMetrics | None = None


def get_metrics() -> GenAIMetrics:
    global _metrics
    if _metrics is None:
        _metrics = GenAIMetrics()
    return _metrics
