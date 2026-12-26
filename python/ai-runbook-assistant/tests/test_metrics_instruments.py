from runbook_assistant.telemetry.metrics import GenAIMetrics


def test_instruments_record_without_error():
    m = GenAIMetrics()
    attrs = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": "anthropic"}
    m.record_embeddings({**attrs, "gen_ai.operation.name": "embeddings"}, 0.5, input_tokens=0)
    m.add_cost(attrs, 0.0001)
    m.add_retry({**attrs, "error.type": "Timeout", "base14.retry.attempt": 1})
    m.add_fallback({**attrs, "base14.gen_ai.fallback.provider": "ollama"})
    m.add_error({**attrs, "error.type": "Timeout"})
