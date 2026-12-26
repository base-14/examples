import type { Attributes, AttributeValue } from "@opentelemetry/api";
import type { ReadableSpan, SpanProcessor } from "@opentelemetry/sdk-trace";

const OCTET = "(?:25[0-5]|2[0-4]\\d|1\\d\\d|[1-9]?\\d)";

const PATTERNS: Array<{ pattern: RegExp; replacement: string }> = [
  { pattern: /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, replacement: "[EMAIL]" },
  {
    // A dotted quad inside a longer dotted number, such as a five-part version, is left alone.
    pattern: new RegExp(`(?<!\\d\\.)\\b(?:${OCTET}\\.){3}${OCTET}\\b(?!\\.\\d)`, "g"),
    replacement: "[IP]",
  },
  {
    pattern: /(?<!\w)(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}\b/g,
    replacement: "[PHONE]",
  },
];

export function scrubPii(text: string): string {
  let result = text;
  for (const { pattern, replacement } of PATTERNS) {
    result = result.replace(pattern, replacement);
  }
  return result;
}

function scrubStrings(value: unknown): unknown {
  if (typeof value === "string") return scrubPii(value);
  if (Array.isArray(value)) return value.map(scrubStrings);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, scrubStrings(item)]),
    );
  }
  return value;
}

// @ai-sdk/otel and the Mastra bridge record content as JSON text. Scrubbing the parsed strings
// rather than the raw text keeps an escape such as `\n` from being read as part of an address
// and keeps the result valid JSON.
export function scrubContent(value: string): string {
  try {
    return JSON.stringify(scrubStrings(JSON.parse(value)));
  } catch {
    return scrubPii(value);
  }
}

// What @ai-sdk/otel and Mastra record as content. Mastra puts these on a span whether or not
// content capture is on, so MastraPlanSpanProcessor drops them when capture is off.
export const CONTENT_ATTRIBUTES = [
  "gen_ai.input.messages",
  "gen_ai.output.messages",
  "gen_ai.system_instructions",
  "gen_ai.tool.call.arguments",
  "gen_ai.tool.call.result",
];
export const MASTRA_CONTENT_ATTRIBUTE_PATTERN = /^mastra\.[a-z_]+\.(input|output)$/;

function isContentAttribute(key: string): boolean {
  return CONTENT_ATTRIBUTES.includes(key) || MASTRA_CONTENT_ATTRIBUTE_PATTERN.test(key);
}

function scrubAttributeValue(value: AttributeValue | undefined): AttributeValue | undefined {
  if (typeof value === "string") return scrubContent(value);
  if (Array.isArray(value)) {
    return value.map((item) =>
      typeof item === "string" ? scrubContent(item) : item,
    ) as AttributeValue;
  }
  return value;
}

function scrubContentAttributes(attributes: Attributes): void {
  for (const key of Object.keys(attributes)) {
    if (isContentAttribute(key)) {
      attributes[key] = scrubAttributeValue(attributes[key]);
    }
  }
}

// The libraries set content attributes up to span end, so the scrub runs in onEnd, after the
// last attribute is written. Registered ahead of the export processor, which sees the result.
export class ContentScrubSpanProcessor implements SpanProcessor {
  onStart(): void {}

  onEnd(span: ReadableSpan): void {
    scrubContentAttributes(span.attributes);
    for (const event of span.events) {
      if (event.attributes !== undefined) {
        scrubContentAttributes(event.attributes);
      }
    }
  }

  forceFlush(): Promise<void> {
    return Promise.resolve();
  }

  shutdown(): Promise<void> {
    return Promise.resolve();
  }
}
