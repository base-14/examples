/**
 * The GenAI metric instruments shared by every instrumented model call.
 *
 * Names follow `_shared/llm-gateway-contract.yaml`: the semconv metrics keep
 * their `gen_ai.` names, the four application metrics sit under `base14.`.
 * Inference calls record the token histograms, the inference duration and the usage
 * counters. Embeddings and retrieval record their own duration metrics.
 */
import { metrics } from "@opentelemetry/api";

const meter = metrics.getMeter("ai-contract-analyzer");

const TOKEN_BUCKETS = [
  1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864,
];

const DURATION_BUCKETS = [
  0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92,
];

export const inputTokensHistogram = meter.createHistogram(
  "gen_ai.client.inference.operation.input_tokens",
  {
    description:
      "Input tokens per inference call; 0 when no response was received or it had no usage",
    unit: "{token}",
    advice: { explicitBucketBoundaries: TOKEN_BUCKETS },
  },
);

export const outputTokensHistogram = meter.createHistogram(
  "gen_ai.client.inference.operation.output_tokens",
  {
    description:
      "Output tokens per inference call; 0 when no response was received or it had no usage",
    unit: "{token}",
    advice: { explicitBucketBoundaries: TOKEN_BUCKETS },
  },
);

export const inferenceDurationHistogram = meter.createHistogram(
  "gen_ai.client.inference.duration",
  {
    description: "End-to-end duration of an inference call",
    unit: "s",
    advice: { explicitBucketBoundaries: DURATION_BUCKETS },
  },
);

export const usageInputTokensCounter = meter.createCounter(
  "gen_ai.client.inference.usage.input_tokens",
  { description: "Input tokens used, including cached tokens", unit: "{token}" },
);

export const usageOutputTokensCounter = meter.createCounter(
  "gen_ai.client.inference.usage.output_tokens",
  { description: "Output tokens used, including reasoning tokens", unit: "{token}" },
);

export const usageCacheReadTokensCounter = meter.createCounter(
  "gen_ai.client.inference.usage.cache_read.input_tokens",
  {
    description:
      "Input tokens served from a provider-managed cache, a subset of usage.input_tokens",
    unit: "{token}",
  },
);

export const usageCacheWriteTokensCounter = meter.createCounter(
  "gen_ai.client.inference.usage.cache_write.input_tokens",
  {
    description: "Input tokens written to a provider-managed cache, a subset of usage.input_tokens",
    unit: "{token}",
  },
);

export const usageReasoningTokensCounter = meter.createCounter(
  "gen_ai.client.inference.usage.reasoning.output_tokens",
  {
    description:
      "Output tokens used for reasoning, a subset of usage.output_tokens; no modality attribute",
    unit: "{token}",
  },
);

export const embeddingsDurationHistogram = meter.createHistogram(
  "gen_ai.client.embeddings.duration",
  {
    description: "End-to-end duration of an embeddings call",
    unit: "s",
    advice: { explicitBucketBoundaries: DURATION_BUCKETS },
  },
);

export const embeddingsInputTokensHistogram = meter.createHistogram(
  "gen_ai.client.embeddings.operation.input_tokens",
  {
    description:
      "Input tokens per embeddings call; 0 when no response was received or it had no usage",
    unit: "{token}",
    advice: { explicitBucketBoundaries: TOKEN_BUCKETS },
  },
);

export const retrievalDurationHistogram = meter.createHistogram("gen_ai.retrieval.duration", {
  description: "Duration of a retrieval operation, from query to returned documents",
  unit: "s",
  advice: { explicitBucketBoundaries: DURATION_BUCKETS },
});

export const costCounter = meter.createCounter("base14.gen_ai.cost", {
  description: "Cumulative cost of GenAI operations in USD",
  unit: "usd",
});

export const retryCounter = meter.createCounter("base14.gen_ai.retry.count", {
  description: "Retry attempts, excluding the initial attempt",
  unit: "{retry}",
});

export const fallbackCounter = meter.createCounter("base14.gen_ai.fallback.count", {
  description: "Times the fallback provider was triggered",
  unit: "{fallback}",
});

export const errorCounter = meter.createCounter("base14.gen_ai.error.count", {
  description: "GenAI call errors by provider and type",
  unit: "{error}",
});
