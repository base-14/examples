import { describe, expect, it, vi } from "vitest";

vi.mock("ai", () => ({
  embedMany: vi.fn().mockResolvedValue({
    embeddings: [[0.1, 0.2, 0.3]],
    usage: { tokens: 10 },
  }),
}));

vi.mock("../../src/providers.ts", () => ({
  getEmbeddingModel: vi.fn().mockReturnValue({
    modelId: "mock-embedding-model",
    model: "mock-embedding-model",
    dimensions: 768,
    costPerMToken: 0.02,
    target: { semconvName: "openai", serverAddress: "api.openai.com", serverPort: 443 },
  }),
}));

import { embedMany } from "ai";
import { embedValues } from "../../src/llm/embeddings.ts";
import { findSpan, histogramBoundaries, metricCount, metricTotal } from "../telemetry.ts";

const ATTRS = {
  "gen_ai.operation.name": "embeddings",
  "gen_ai.provider.name": "openai",
  "gen_ai.request.model": "mock-embedding-model",
};

const DURATION_BUCKETS = [
  0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92,
];
const TOKEN_BUCKETS = [
  1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864,
];

describe("embedValues", () => {
  it("records embeddings duration and input tokens, not the inference or operation metrics", async () => {
    await embedValues(["hello"]);

    expect(
      findSpan("embeddings mock-embedding-model").attributes["gen_ai.usage.input_tokens"],
    ).toBe(10);
    expect(await metricCount("gen_ai.client.embeddings.duration", ATTRS)).toBe(1);
    expect(await metricCount("gen_ai.client.embeddings.operation.input_tokens", ATTRS)).toBe(1);
    expect(await metricTotal("gen_ai.client.embeddings.operation.input_tokens", ATTRS)).toBe(10);
    expect(await metricCount("gen_ai.client.operation.duration", {})).toBe(0);
    expect(await metricCount("gen_ai.client.inference.duration", {})).toBe(0);
    expect(await metricCount("gen_ai.client.inference.operation.input_tokens", {})).toBe(0);
    expect(await metricTotal("gen_ai.client.inference.usage.input_tokens", {})).toBe(0);
    expect(await metricCount("gen_ai.client.token.usage", {})).toBe(0);
    expect(await histogramBoundaries("gen_ai.client.embeddings.duration")).toEqual(
      DURATION_BUCKETS,
    );
    expect(await histogramBoundaries("gen_ai.client.embeddings.operation.input_tokens")).toEqual(
      TOKEN_BUCKETS,
    );
  });

  it("records the failed call's duration and 0 input tokens with error.type", async () => {
    vi.mocked(embedMany).mockRejectedValueOnce(new TypeError("boom"));

    await expect(embedValues(["hello"])).rejects.toThrow("boom");

    const failedAttrs = { ...ATTRS, "error.type": "TypeError" };
    expect(await metricCount("gen_ai.client.embeddings.duration", failedAttrs)).toBe(1);
    expect(await metricCount("gen_ai.client.embeddings.operation.input_tokens", failedAttrs)).toBe(
      1,
    );
    expect(await metricTotal("gen_ai.client.embeddings.operation.input_tokens", failedAttrs)).toBe(
      0,
    );
    expect(await metricCount("gen_ai.client.operation.duration", {})).toBe(0);
  });
});
