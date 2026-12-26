import {
  BatchSpanProcessor,
  type SpanExporter,
  type SpanProcessor,
} from "@opentelemetry/sdk-trace";
import type { Config } from "../config.js";
import { PlanCostSpanProcessor } from "./enrich.js";
import { MastraPlanSpanProcessor } from "./plan-context.js";
import { ContentScrubSpanProcessor } from "./scrub.js";

// Span processors run in list order, and the batch processor hands each span to the exporter
// as it ends, so every processor that rewrites a span comes before it.
export function spanProcessors(config: Config, exporter: SpanExporter): SpanProcessor[] {
  return [
    // Acts on Mastra's spans only, so it is inert under PLANNER_FRAMEWORK=ai-sdk.
    new MastraPlanSpanProcessor(config.captureMessageContent),
    // Scrubs captured content before the export processor reads the span.
    new ContentScrubSpanProcessor(),
    new PlanCostSpanProcessor(config),
    new BatchSpanProcessor({ exporter }),
  ];
}
