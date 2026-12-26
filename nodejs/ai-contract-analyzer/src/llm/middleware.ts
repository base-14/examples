/**
 * OTel GenAI semantic convention middleware for AI SDK v7.
 *
 * `withSemconv` wraps a LanguageModelV4 so every call runs inside a CLIENT span
 * named `chat {model}`, retries all errors three times with exponential backoff,
 * and records the inference token histograms, inference duration, usage counters,
 * cost, retry and error instruments. Failed calls record zero tokens and their
 * duration with `error.type`. The usage counters take only strictly positive counts.
 *
 * `withFallback` wraps a wrapped model with a second provider. A switch is
 * recorded as a `provider_fallback` event on the calling span, which stays OK.
 *
 * Usage (providers.ts):
 *   const model = withSemconv(anthropic("claude-sonnet-4-6"), target, pricing);
 */
import type { LanguageModelV4, LanguageModelV4Middleware } from "@ai-sdk/provider";
import { type Span, SpanKind, SpanStatusCode, trace } from "@opentelemetry/api";
import { wrapLanguageModel } from "ai";
import {
  costCounter,
  errorCounter,
  fallbackCounter,
  inferenceDurationHistogram,
  inputTokensHistogram,
  outputTokensHistogram,
  retryCounter,
  usageCacheReadTokensCounter,
  usageCacheWriteTokensCounter,
  usageInputTokensCounter,
  usageOutputTokensCounter,
  usageReasoningTokensCounter,
} from "./instruments.ts";
import type { ModelPricing, ProviderTarget } from "./provider-target.ts";
import { scrubPii, scrubStrings } from "./scrub.ts";

const tracer = trace.getTracer("ai-contract-analyzer");

// Content capture limits per text value (LLM Gateway Contract §content_capture)
const TRUNCATE_PROMPT = 1_000;
const TRUNCATE_COMPLETION = 2_000;
const TRUNCATE_SYSTEM = 500;

// Retry config (LLM Gateway Contract §error_resilience)
const MAX_RETRIES = 2; // 3 total attempts
const MIN_BACKOFF_MS = 1_000;
const MAX_BACKOFF_MS = 10_000;

type GenerateParams = Parameters<LanguageModelV4["doGenerate"]>[0];
type GeneratePrompt = GenerateParams["prompt"];
type GenerateResult = Awaited<ReturnType<LanguageModelV4["doGenerate"]>>;
type MetricAttrs = Record<string, string>;

type MessagePart =
  | { type: "text"; content: string }
  | { type: "tool_call"; id: string; name: string; arguments: unknown }
  | { type: "tool_call_response"; id: string; response: unknown };

interface ChatMessage {
  role: string;
  parts: MessagePart[];
  finish_reason?: string;
}

function contentCaptureEnabled(): boolean {
  return process.env.OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT === "true";
}

function errorType(err: unknown): string {
  return (err as Error)?.constructor?.name ?? "UnknownError";
}

function textPart(text: string, max: number): MessagePart {
  return { type: "text", content: scrubPii(text).slice(0, max) };
}

function toolCallPart(id: string, name: string, args: unknown, max: number): MessagePart {
  return { type: "tool_call", id, name, arguments: scrubStrings(args, max) };
}

function parseToolInput(input: string): unknown {
  try {
    return JSON.parse(input);
  } catch {
    return input;
  }
}

function inputMessages(prompt: GeneratePrompt): ChatMessage[] {
  const messages: ChatMessage[] = [];
  for (const msg of prompt) {
    if (msg.role === "system") continue;
    const parts: MessagePart[] = [];
    for (const part of msg.content) {
      if (part.type === "text") {
        parts.push(textPart(part.text, TRUNCATE_PROMPT));
      } else if (part.type === "tool-call") {
        parts.push(toolCallPart(part.toolCallId, part.toolName, part.input, TRUNCATE_PROMPT));
      } else if (part.type === "tool-result") {
        const response = "value" in part.output ? part.output.value : part.output;
        parts.push({
          type: "tool_call_response",
          id: part.toolCallId,
          response: scrubStrings(response, TRUNCATE_PROMPT),
        });
      }
    }
    if (parts.length > 0) messages.push({ role: msg.role, parts });
  }
  return messages;
}

function systemInstructions(prompt: GeneratePrompt): MessagePart[] {
  return prompt
    .filter((msg) => msg.role === "system" && msg.content)
    .map((msg) => textPart(msg.content as string, TRUNCATE_SYSTEM));
}

function outputMessages(result: GenerateResult): ChatMessage[] {
  const parts: MessagePart[] = [];
  for (const item of result.content) {
    if (item.type === "text" && item.text) {
      parts.push(textPart(item.text, TRUNCATE_COMPLETION));
    } else if (item.type === "tool-call") {
      parts.push(
        toolCallPart(
          item.toolCallId,
          item.toolName,
          parseToolInput(item.input),
          TRUNCATE_COMPLETION,
        ),
      );
    }
  }
  return [{ role: "assistant", parts, finish_reason: result.finishReason.unified }];
}

/**
 * The single details event per call. Emitted only when content capture is on.
 * Message content is structured per the semconv schemas and recorded as a JSON
 * string, since span event attributes take only simple values in OTel JS.
 */
function emitDetailsEvent(
  span: Span,
  metricAttrs: MetricAttrs,
  prompt: GeneratePrompt,
  outcome: { result: GenerateResult } | { errorType: string },
): void {
  if (!contentCaptureEnabled()) return;

  const attributes: Record<string, string> = {
    ...metricAttrs,
    "gen_ai.input.messages": JSON.stringify(inputMessages(prompt)),
  };
  const system = systemInstructions(prompt);
  if (system.length > 0) attributes["gen_ai.system_instructions"] = JSON.stringify(system);
  if ("result" in outcome) {
    attributes["gen_ai.output.messages"] = JSON.stringify(outputMessages(outcome.result));
  } else {
    attributes["error.type"] = outcome.errorType;
  }

  span.addEvent("gen_ai.client.inference.operation.details", attributes);
}

function addPositive(
  counter: { add: (value: number, attrs: MetricAttrs) => void },
  value: number | undefined,
  attrs: MetricAttrs,
): void {
  if (value !== undefined && value > 0) counter.add(value, attrs);
}

/** Add the reported token counts to the usage counters, skipping zero or missing counts. */
function recordUsage(usage: GenerateResult["usage"], metricAttrs: MetricAttrs): void {
  const withModality = { ...metricAttrs, "gen_ai.token.modality": "unknown" };
  addPositive(usageInputTokensCounter, usage.inputTokens.total, withModality);
  addPositive(usageOutputTokensCounter, usage.outputTokens.total, withModality);
  addPositive(usageCacheReadTokensCounter, usage.inputTokens.cacheRead, withModality);
  addPositive(usageCacheWriteTokensCounter, usage.inputTokens.cacheWrite, withModality);
  addPositive(usageReasoningTokensCounter, usage.outputTokens.reasoning, metricAttrs);
}

async function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function createSemconvMiddleware(
  target: ProviderTarget,
  pricing?: ModelPricing,
): LanguageModelV4Middleware {
  return {
    specificationVersion: "v4",
    async wrapGenerate({ doGenerate, params, model }) {
      const modelId = model.modelId;

      // Sampling-relevant attributes are set at span creation.
      const metricAttrs: MetricAttrs = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": target.semconvName,
        "gen_ai.request.model": modelId,
      };
      const spanAttrs: Record<string, string | number> = {
        ...metricAttrs,
        "server.address": target.serverAddress,
        "server.port": target.serverPort,
      };
      if (params.maxOutputTokens !== undefined)
        spanAttrs["gen_ai.request.max_tokens"] = params.maxOutputTokens;
      if (params.temperature !== undefined)
        spanAttrs["gen_ai.request.temperature"] = params.temperature;

      return tracer.startActiveSpan(
        `chat ${modelId}`,
        { kind: SpanKind.CLIENT, attributes: spanAttrs },
        async (span) => {
          const startMs = Date.now();
          let lastError: Error | undefined;

          for (let attempt = 0; attempt <= MAX_RETRIES; attempt++) {
            try {
              const result = await doGenerate();

              const inputTokens = result.usage.inputTokens.total ?? 0;
              const outputTokens = result.usage.outputTokens.total ?? 0;

              if (result.response?.modelId)
                span.setAttribute("gen_ai.response.model", result.response.modelId);
              if (result.response?.id) span.setAttribute("gen_ai.response.id", result.response.id);
              if (result.finishReason)
                span.setAttribute("gen_ai.response.finish_reasons", [result.finishReason.unified]);
              span.setAttribute("gen_ai.usage.input_tokens", inputTokens);
              span.setAttribute("gen_ai.usage.output_tokens", outputTokens);

              inputTokensHistogram.record(inputTokens, metricAttrs);
              outputTokensHistogram.record(outputTokens, metricAttrs);
              recordUsage(result.usage, metricAttrs);

              const costUsd = pricing
                ? (inputTokens * pricing.inputCostPerMToken +
                    outputTokens * pricing.outputCostPerMToken) /
                  1_000_000
                : 0;
              span.setAttribute("base14.gen_ai.cost_usd", costUsd);
              costCounter.add(costUsd, metricAttrs);

              inferenceDurationHistogram.record((Date.now() - startMs) / 1000, metricAttrs);

              emitDetailsEvent(span, metricAttrs, params.prompt, { result });

              span.end();
              return result;
            } catch (err) {
              lastError = err as Error;

              if (attempt < MAX_RETRIES) {
                const backoffMs = Math.min(MIN_BACKOFF_MS * 2 ** attempt, MAX_BACKOFF_MS);
                retryCounter.add(1, {
                  "gen_ai.provider.name": target.semconvName,
                  "gen_ai.request.model": modelId,
                  "error.type": errorType(err),
                  "base14.retry.attempt": attempt + 1,
                });
                span.addEvent("base14.gen_ai.retry", {
                  "base14.retry.attempt": attempt + 1,
                  "base14.retry.backoff_ms": backoffMs,
                  "error.type": errorType(err),
                });
                await sleep(backoffMs);
              }
            }
          }

          const failure = lastError as Error;
          const type = errorType(failure);

          span.recordException(failure);
          span.setAttribute("error.type", type);
          span.setStatus({ code: SpanStatusCode.ERROR, message: failure.message });

          errorCounter.add(1, {
            "gen_ai.provider.name": target.semconvName,
            "gen_ai.request.model": modelId,
            "error.type": type,
          });
          const failedAttrs = { ...metricAttrs, "error.type": type };
          inputTokensHistogram.record(0, failedAttrs);
          outputTokensHistogram.record(0, failedAttrs);
          inferenceDurationHistogram.record((Date.now() - startMs) / 1000, failedAttrs);

          emitDetailsEvent(span, metricAttrs, params.prompt, { errorType: type });

          span.end();
          throw failure;
        },
      );
    },
  };
}

/** Wrap a raw model with the GenAI semconv span, retry and metrics. */
export function withSemconv(
  model: LanguageModelV4,
  target: ProviderTarget,
  pricing?: ModelPricing,
): LanguageModelV4 {
  return wrapLanguageModel({ model, middleware: createSemconvMiddleware(target, pricing) });
}

/**
 * Switch to a second provider when the primary has exhausted its retries.
 *
 * The switch is non-fatal: the calling span records the exception and a
 * `provider_fallback` event, and keeps its OK status if the fallback succeeds.
 */
export function withFallback(
  primary: LanguageModelV4,
  primaryTarget: ProviderTarget,
  fallback: LanguageModelV4,
  fallbackTarget: ProviderTarget,
): LanguageModelV4 {
  const fallbackMiddleware: LanguageModelV4Middleware = {
    specificationVersion: "v4",
    async wrapGenerate({ doGenerate, params }) {
      try {
        return await doGenerate();
      } catch (err) {
        const attrs = {
          "gen_ai.provider.name": primaryTarget.semconvName,
          "base14.gen_ai.fallback.provider": fallbackTarget.semconvName,
          "error.type": errorType(err),
        };

        const span = trace.getActiveSpan();
        if (span) {
          span.recordException(err as Error);
          span.addEvent("provider_fallback", attrs);
          span.setAttribute("gen_ai.fallback.triggered", true);
        }
        fallbackCounter.add(1, attrs);

        return await fallback.doGenerate(params);
      }
    },
  };

  return wrapLanguageModel({ model: primary, middleware: fallbackMiddleware });
}
