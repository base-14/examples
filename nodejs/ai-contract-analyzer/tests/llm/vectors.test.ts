/**
 * The shared LLM gateway test vectors, driven through this example's model
 * wrappers and asserted against the in-memory span and metric exporters.
 *
 * The vectors name the failure class `Exception`, which is Python's base class.
 * The error class below carries the same name so `error.type` matches the
 * vector verbatim in both languages.
 */
import { readFileSync } from "node:fs";
import { SpanKind, SpanStatusCode, trace } from "@opentelemetry/api";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import { withFallback, withSemconv } from "../../src/llm/middleware.ts";
import { modelPricing } from "../../src/llm/pricing.ts";
import {
  findSpan,
  metricCount,
  metricTotal,
  resetTelemetry,
  type SumMetric,
  shutdownTelemetry,
  startWindow,
  windowSums,
} from "../telemetry.ts";
import {
  ANTHROPIC_TARGET,
  generateParams,
  generateResult,
  type MockResponse,
  OPENAI_TARGET,
  stubModel,
} from "./model-stub.ts";

class Exception extends Error {}

const CAPTURE_ENV = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT";

// biome-ignore lint/suspicious/noExplicitAny: vector files are free-form JSON
function loadVector(name: string): any {
  const path = new URL(`../../../../_shared/test-vectors/${name}`, import.meta.url).pathname;
  return JSON.parse(readFileSync(path, "utf-8"));
}

function anthropicModel(modelId: string, doGenerate: () => Promise<unknown>) {
  return withSemconv(stubModel(modelId, doGenerate), ANTHROPIC_TARGET, modelPricing(modelId));
}

function openaiModel(modelId: string, doGenerate: () => Promise<unknown>) {
  return withSemconv(stubModel(modelId, doGenerate), OPENAI_TARGET, modelPricing(modelId));
}

/** Cumulative totals the assertions below compare before and after a call. */
// biome-ignore lint/suspicious/noExplicitAny: vector metrics are free-form JSON
async function absentTotals(notExpected: any[]): Promise<number[]> {
  return Promise.all(notExpected.map((m) => metricTotal(m.metric, {})));
}

async function metricSnapshot(
  modelAttrs: Record<string, string>,
  // biome-ignore lint/suspicious/noExplicitAny: vector metrics are free-form JSON
  notExpected: any[],
) {
  return {
    inputTokens: await metricTotal("gen_ai.client.inference.operation.input_tokens", modelAttrs),
    outputTokens: await metricTotal("gen_ai.client.inference.operation.output_tokens", modelAttrs),
    durationCount: await metricCount("gen_ai.client.inference.duration", modelAttrs),
    cost: await metricTotal("base14.gen_ai.cost", modelAttrs),
    absent: await absentTotals(notExpected),
  };
}

const USAGE_COUNTERS = [
  "gen_ai.client.inference.usage.input_tokens",
  "gen_ai.client.inference.usage.output_tokens",
];

/**
 * The vector's expected_usage_counters list the complete set of data points
 * a call leaves on each counter: an empty list means no data point.
 * Call `startWindow()` before the call under test.
 */
async function assertUsageCounters(
  // biome-ignore lint/suspicious/noExplicitAny: vector counters are free-form JSON
  expectedCounters: any[],
): Promise<void> {
  const sums = await windowSums();
  expect(expectedCounters.map((c) => c.name).sort()).toEqual([...USAGE_COUNTERS].sort());
  for (const counter of expectedCounters) {
    const metric: SumMetric = sums.get(counter.name) ?? {
      unit: "",
      monotonic: true,
      points: [],
    };
    expect(metric.points, counter.name).toHaveLength(counter.records.length);
    for (const point of metric.points) {
      expect(point.value).toBeGreaterThan(0);
      expect(point.attrs["error.type"]).toBeUndefined();
    }
    for (const record of counter.records) {
      const match = metric.points.find((point) =>
        Object.entries(record.attrs).every(([key, value]) => point.attrs[key] === value),
      );
      expect(match, `${counter.name} ${JSON.stringify(record.attrs)}`).toBeDefined();
      expect(match?.value).toBe(record.value);
    }
    if (counter.records.length > 0) {
      expect(metric.unit).toBe("{token}");
      expect(metric.monotonic).toBe(true);
    }
  }
}

beforeEach(() => {
  resetTelemetry();
  delete process.env[CAPTURE_ENV];
});

afterAll(async () => {
  await shutdownTelemetry();
});

describe("_shared/test-vectors/chat-completion.json", () => {
  const vector = loadVector("chat-completion.json");
  const request = vector.input;
  const mock: MockResponse = vector.mock_response;
  const expected = vector.expected_span;

  it("records the span attributes and metrics the vector expects", async () => {
    const model = anthropicModel(request.model, async () => generateResult(mock));
    const modelAttrs = { "gen_ai.request.model": request.model };
    const before = await metricSnapshot(modelAttrs, vector.not_expected);
    await startWindow();

    await model.doGenerate(
      generateParams(request.prompt, request.system, {
        temperature: request.temperature,
        maxOutputTokens: request.max_tokens,
      }),
    );

    const span = findSpan(expected.name);
    expect(span.kind).toBe(SpanKind.CLIENT);
    expect(span.status.code).not.toBe(SpanStatusCode.ERROR);

    for (const [key, value] of Object.entries(expected.attributes)) {
      if (key === "base14.gen_ai.cost_usd") {
        expect(span.attributes[key]).toBeCloseTo(value as number, 8);
      } else {
        expect(span.attributes[key]).toEqual(value);
      }
    }

    // Content capture is off, so the inference event is not expected here.
    expect(span.events).toEqual([]);

    const after = await metricSnapshot(modelAttrs, vector.not_expected);
    expect(after.inputTokens - before.inputTokens).toBe(mock.input_tokens);
    expect(after.outputTokens - before.outputTokens).toBe(mock.output_tokens);
    expect(after.durationCount - before.durationCount).toBe(1);
    expect(after.cost - before.cost).toBeCloseTo(expected.attributes["base14.gen_ai.cost_usd"], 8);
    expect(after.absent).toEqual(before.absent);
    await assertUsageCounters(vector.expected_usage_counters);
  });

  it("emits the details event with structured JSON content when capture is on", async () => {
    process.env[CAPTURE_ENV] = "true";
    const model = anthropicModel(request.model, async () => generateResult(mock));

    await model.doGenerate(generateParams(request.prompt, request.system));

    const span = findSpan(expected.name);
    expect(span.events.map((e) => e.name)).toEqual([expected.events[0].name]);

    const attributes = span.events[0]?.attributes ?? {};
    expect(attributes["gen_ai.operation.name"]).toBe("chat");
    expect(attributes["gen_ai.provider.name"]).toBe(request.provider);
    expect(attributes["gen_ai.request.model"]).toBe(request.model);
    expect(attributes["error.type"]).toBeUndefined();
    expect(JSON.parse(attributes["gen_ai.input.messages"] as string)).toEqual([
      { role: "user", parts: [{ type: "text", content: request.prompt }] },
    ]);
    expect(JSON.parse(attributes["gen_ai.system_instructions"] as string)).toEqual([
      { type: "text", content: request.system },
    ]);
    expect(JSON.parse(attributes["gen_ai.output.messages"] as string)).toEqual([
      {
        role: "assistant",
        parts: [{ type: "text", content: mock.content }],
        finish_reason: mock.finish_reason,
      },
    ]);
  });
});

describe("_shared/test-vectors/chat-with-retry.json", () => {
  const vector = loadVector("chat-with-retry.json");
  const setup = vector.setup;
  const success: MockResponse = vector.mock_behavior.attempt_2;
  const expected = vector.expected_span;
  const retryMetric = vector.expected_metrics.find(
    // biome-ignore lint/suspicious/noExplicitAny: vector metrics are free-form JSON
    (m: any) => m.name === "base14.gen_ai.retry.count",
  );

  it("keeps the span OK and counts one retry", async () => {
    const retriesBefore = await metricTotal("base14.gen_ai.retry.count", retryMetric.attrs);
    const absentBefore = await absentTotals(vector.not_expected);
    await startWindow();

    vi.useFakeTimers();
    const doGenerate = vi
      .fn()
      .mockRejectedValueOnce(new Exception("Rate limit"))
      .mockResolvedValueOnce(generateResult(success));
    const model = anthropicModel(setup.model, doGenerate);

    const promise = model.doGenerate(generateParams("Hello", "You are helpful."));
    await vi.runAllTimersAsync();
    await promise;
    vi.useRealTimers();

    const span = findSpan(expected.name);
    expect(span.status.code).not.toBe(SpanStatusCode.ERROR);
    for (const [key, value] of Object.entries(expected.attributes)) {
      expect(span.attributes[key]).toEqual(value);
    }

    expect(
      (await metricTotal("base14.gen_ai.retry.count", retryMetric.attrs)) - retriesBefore,
    ).toBe(retryMetric.value);
    expect(await absentTotals(vector.not_expected)).toEqual(absentBefore);
    await assertUsageCounters(vector.expected_usage_counters);
  });
});

describe("_shared/test-vectors/chat-with-fallback.json", () => {
  const vector = loadVector("chat-with-fallback.json");
  const setup = vector.setup;
  const fallbackMock: MockResponse = vector.mock_behavior.fallback;
  const [primaryExpected, fallbackExpected] = vector.expected_spans;
  const metricsByName = Object.fromEntries(
    // biome-ignore lint/suspicious/noExplicitAny: vector metrics are free-form JSON
    vector.expected_metrics.map((m: any) => [m.name, m]),
  );

  it("fails the primary span, succeeds on the fallback and records the switch", async () => {
    const retriesBefore = await metricTotal("base14.gen_ai.retry.count", {});
    const fallbacksBefore = await metricTotal(
      "base14.gen_ai.fallback.count",
      metricsByName["base14.gen_ai.fallback.count"].attrs,
    );
    const errorsBefore = await metricTotal(
      "base14.gen_ai.error.count",
      metricsByName["base14.gen_ai.error.count"].attrs,
    );
    const primaryAttrs = { "gen_ai.request.model": setup.primary_model };
    const primaryFailedAttrs = { ...primaryAttrs, "error.type": "Exception" };
    const primaryTokensBefore = await metricTotal(
      "gen_ai.client.inference.operation.input_tokens",
      primaryAttrs,
    );
    const primaryTokenCountBefore = await metricCount(
      "gen_ai.client.inference.operation.input_tokens",
      primaryFailedAttrs,
    );
    const primaryDurationCountBefore = await metricCount(
      "gen_ai.client.inference.duration",
      primaryFailedAttrs,
    );
    await startWindow();

    vi.useFakeTimers();
    const primaryDoGenerate = vi.fn().mockRejectedValue(new Exception("Service unavailable"));
    const fallbackDoGenerate = vi.fn().mockResolvedValue(generateResult(fallbackMock));

    const model = withFallback(
      anthropicModel(setup.primary_model, primaryDoGenerate),
      ANTHROPIC_TARGET,
      openaiModel(setup.fallback_model, fallbackDoGenerate),
      OPENAI_TARGET,
    );

    const tracer = trace.getTracer("vectors-test");
    const promise = tracer.startActiveSpan("pipeline.run", async (parent) => {
      const result = await model.doGenerate(generateParams("Hello", "You are helpful."));
      parent.end();
      return result;
    });
    await vi.runAllTimersAsync();
    await promise;
    vi.useRealTimers();

    const primarySpan = findSpan(primaryExpected.name);
    expect(primarySpan.status.code).toBe(SpanStatusCode.ERROR);
    for (const [key, value] of Object.entries(primaryExpected.attributes)) {
      expect(primarySpan.attributes[key]).toEqual(value);
    }

    const fallbackSpan = findSpan(fallbackExpected.name);
    expect(fallbackSpan.status.code).not.toBe(SpanStatusCode.ERROR);
    for (const [key, value] of Object.entries(fallbackExpected.attributes)) {
      expect(fallbackSpan.attributes[key]).toEqual(value);
    }

    const parentSpan = findSpan("pipeline.run");
    expect(parentSpan.status.code).not.toBe(SpanStatusCode.ERROR);
    expect(parentSpan.attributes["gen_ai.fallback.triggered"]).toBe(true);
    const fallbackEvent = parentSpan.events.find((e) => e.name === "provider_fallback");
    expect(fallbackEvent?.attributes?.["base14.gen_ai.fallback.provider"]).toBe(
      setup.fallback_provider,
    );

    expect((await metricTotal("base14.gen_ai.retry.count", {})) - retriesBefore).toBe(
      metricsByName["base14.gen_ai.retry.count"].value,
    );
    expect(
      (await metricTotal(
        "base14.gen_ai.fallback.count",
        metricsByName["base14.gen_ai.fallback.count"].attrs,
      )) - fallbacksBefore,
    ).toBe(metricsByName["base14.gen_ai.fallback.count"].value);
    expect(
      (await metricTotal(
        "base14.gen_ai.error.count",
        metricsByName["base14.gen_ai.error.count"].attrs,
      )) - errorsBefore,
    ).toBe(metricsByName["base14.gen_ai.error.count"].value);

    // Token usage and cost belong to the provider that answered.
    expect(
      await metricTotal("gen_ai.client.inference.operation.input_tokens", {
        "gen_ai.request.model": setup.fallback_model,
      }),
    ).toBe(fallbackMock.input_tokens);
    expect(
      await metricTotal("gen_ai.client.inference.operation.output_tokens", {
        "gen_ai.request.model": setup.fallback_model,
      }),
    ).toBe(fallbackMock.output_tokens);
    expect(
      await metricTotal("base14.gen_ai.cost", { "gen_ai.request.model": setup.fallback_model }),
    ).toBeGreaterThan(0);
    expect(await metricTotal("gen_ai.client.inference.operation.input_tokens", primaryAttrs)).toBe(
      primaryTokensBefore,
    );

    expect(
      (await metricCount("gen_ai.client.inference.operation.input_tokens", primaryFailedAttrs)) -
        primaryTokenCountBefore,
    ).toBe(1);
    expect(
      (await metricCount("gen_ai.client.inference.duration", primaryFailedAttrs)) -
        primaryDurationCountBefore,
    ).toBe(1);
    await assertUsageCounters(vector.expected_usage_counters);
  });
});

describe("_shared/test-vectors/chat-failed.json", () => {
  const vector = loadVector("chat-failed.json");
  const setup = vector.setup;
  const expected = vector.expected_span;
  const metricsByName = Object.fromEntries(
    // biome-ignore lint/suspicious/noExplicitAny: vector metrics are free-form JSON
    vector.expected_metrics.map((m: any) => [m.name, m]),
  );
  const HISTOGRAMS = [
    "gen_ai.client.inference.duration",
    "gen_ai.client.inference.operation.input_tokens",
    "gen_ai.client.inference.operation.output_tokens",
  ];

  it("raises, records the histograms with error.type and adds nothing to the counters", async () => {
    process.env[CAPTURE_ENV] = "true";
    const modelAttrs = { "gen_ai.request.model": setup.model };
    const histogramsBefore = await Promise.all(
      HISTOGRAMS.map(async (name) => ({
        count: await metricCount(name, metricsByName[name].every_record.attrs),
        sum: await metricTotal(name, metricsByName[name].every_record.attrs),
        all: await metricCount(name, modelAttrs),
      })),
    );
    const retriesBefore = await metricTotal("base14.gen_ai.retry.count", {});
    const errorMetric = metricsByName["base14.gen_ai.error.count"];
    const errorsBefore = await metricTotal("base14.gen_ai.error.count", errorMetric.attrs);
    const absentBefore = await absentTotals(vector.not_expected);
    await startWindow();

    vi.useFakeTimers();
    const doGenerate = vi.fn().mockRejectedValue(new Exception("Service unavailable"));
    const model = anthropicModel(setup.model, doGenerate);

    const promise = model.doGenerate(generateParams("Hello", "You are helpful."));
    const rejects = expect(promise).rejects.toThrow("Service unavailable");
    await vi.runAllTimersAsync();
    await rejects;
    vi.useRealTimers();

    expect(doGenerate).toHaveBeenCalledTimes(3);

    const span = findSpan(expected.name);
    expect(span.status.code).toBe(SpanStatusCode.ERROR);
    for (const [key, value] of Object.entries(expected.attributes)) {
      expect(span.attributes[key]).toEqual(value);
    }

    for (const [index, name] of HISTOGRAMS.entries()) {
      const { attrs, value } = metricsByName[name].every_record;
      const before = histogramsBefore[index] as { count: number; sum: number; all: number };
      const added = (await metricCount(name, attrs)) - before.count;
      expect(added, name).toBe(1);
      expect((await metricCount(name, modelAttrs)) - before.all, name).toBe(added);
      if (value !== undefined) {
        expect((await metricTotal(name, attrs)) - before.sum).toBe(value);
      } else {
        expect((await metricTotal(name, attrs)) - before.sum).toBeGreaterThan(0);
      }
    }

    expect((await metricTotal("base14.gen_ai.retry.count", {})) - retriesBefore).toBe(
      metricsByName["base14.gen_ai.retry.count"].value,
    );
    expect((await metricTotal("base14.gen_ai.error.count", errorMetric.attrs)) - errorsBefore).toBe(
      errorMetric.value,
    );
    expect(await absentTotals(vector.not_expected)).toEqual(absentBefore);
    await assertUsageCounters(vector.expected_usage_counters);

    const details = span.events.filter((e) => e.name === expected.events[0].name);
    expect(details).toHaveLength(1);
    const attributes = details[0]?.attributes ?? {};
    expect(attributes["error.type"]).toBe(vector.expected_error["error.type"]);
    expect(JSON.parse(attributes["gen_ai.input.messages"] as string)).toEqual([
      { role: "user", parts: [{ type: "text", content: "Hello" }] },
    ]);
    expect(attributes["gen_ai.output.messages"]).toBeUndefined();
  });
});

describe("_shared/test-vectors/chat-zero-output-tokens.json", () => {
  const vector = loadVector("chat-zero-output-tokens.json");
  const request = vector.input;
  const mock: MockResponse = vector.mock_response;
  const expected = vector.expected_span;

  it("records 0 on the output histogram and no output counter point", async () => {
    const model = anthropicModel(request.model, async () => generateResult(mock));
    const modelAttrs = { "gen_ai.request.model": request.model };
    const before = await metricSnapshot(modelAttrs, vector.not_expected);
    const outputCountBefore = await metricCount(
      "gen_ai.client.inference.operation.output_tokens",
      modelAttrs,
    );
    await startWindow();

    await model.doGenerate(
      generateParams(request.prompt, request.system, {
        temperature: request.temperature,
        maxOutputTokens: request.max_tokens,
      }),
    );

    const span = findSpan(expected.name);
    expect(span.status.code).not.toBe(SpanStatusCode.ERROR);
    for (const [key, value] of Object.entries(expected.attributes)) {
      if (key === "base14.gen_ai.cost_usd") {
        expect(span.attributes[key]).toBeCloseTo(value as number, 8);
      } else {
        expect(span.attributes[key]).toEqual(value);
      }
    }

    const after = await metricSnapshot(modelAttrs, vector.not_expected);
    expect(after.inputTokens - before.inputTokens).toBe(mock.input_tokens);
    expect(after.outputTokens - before.outputTokens).toBe(0);
    expect(
      (await metricCount("gen_ai.client.inference.operation.output_tokens", modelAttrs)) -
        outputCountBefore,
    ).toBe(1);
    expect(after.durationCount - before.durationCount).toBe(1);
    expect(after.absent).toEqual(before.absent);
    await assertUsageCounters(vector.expected_usage_counters);
  });
});
