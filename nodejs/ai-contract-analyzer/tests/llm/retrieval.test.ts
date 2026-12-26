import { describe, expect, it, vi } from "vitest";

vi.mock("../../src/db/chunks.ts", () => ({
  similaritySearch: vi.fn().mockResolvedValue([{ similarity: 0.9 }, { similarity: 0.7 }]),
}));

import type { Pool } from "pg";
import { similaritySearch } from "../../src/db/chunks.ts";
import { retrieveChunks } from "../../src/llm/retrieval.ts";
import { findSpan, histogramBoundaries, metricCount } from "../telemetry.ts";

const pool = {} as Pool;

describe("retrieveChunks", () => {
  it("records gen_ai.retrieval.duration for each lookup", async () => {
    await retrieveChunks(pool, [0.1, 0.2], 5);

    expect(findSpan("retrieval contract_chunks").attributes["gen_ai.operation.name"]).toBe(
      "retrieval",
    );
    expect(
      await metricCount("gen_ai.retrieval.duration", { "gen_ai.operation.name": "retrieval" }),
    ).toBe(1);
    expect(await metricCount("gen_ai.client.operation.duration", {})).toBe(0);
    expect(await histogramBoundaries("gen_ai.retrieval.duration")).toEqual([
      0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92,
    ]);
  });

  it("records the failed lookup's duration with error.type", async () => {
    vi.mocked(similaritySearch).mockRejectedValueOnce(new RangeError("db down"));

    await expect(retrieveChunks(pool, [0.1, 0.2], 5)).rejects.toThrow("db down");

    expect(
      await metricCount("gen_ai.retrieval.duration", {
        "gen_ai.operation.name": "retrieval",
        "error.type": "RangeError",
      }),
    ).toBe(1);
  });
});
