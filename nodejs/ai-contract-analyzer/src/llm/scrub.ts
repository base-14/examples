/**
 * PII scrubbing for prompt and completion text before it reaches telemetry.
 *
 * Contracts carry signatory emails, phone numbers, server addresses and
 * account identifiers.
 * Every string that goes onto a span event passes through here first.
 */

const PATTERNS: Array<{ pattern: RegExp; replacement: string }> = [
  { pattern: /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g, replacement: "[EMAIL]" },
  { pattern: /\b(?:\d{4}[-\s]?){3}\d{4}\b/g, replacement: "[CREDIT_CARD]" },
  { pattern: /\b\d{3}-\d{2}-\d{4}\b/g, replacement: "[SSN]" },
  {
    // Every octet 0-255; a dotted quad inside a longer dotted number, such as a
    // five-part version string, is left alone.
    pattern:
      /(?<!\d\.)\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b(?!\.\d)/g,
    replacement: "[IP]",
  },
  {
    pattern: /(?:\+?1[-.\s]?)?\(?[0-9]{3}\)?[-.\s]?[0-9]{3}[-.\s]?[0-9]{4}\b/g,
    replacement: "[PHONE]",
  },
  {
    pattern: /https?:\/\/(?:www\.)?linkedin\.com\/in\/[A-Za-z0-9_-]+\/?/g,
    replacement: "[LINKEDIN_URL]",
  },
];

export function scrubPii(text: string): string {
  if (!text) return text;
  let result = text;
  for (const { pattern, replacement } of PATTERNS) {
    result = result.replace(pattern, replacement);
  }
  return result;
}

/**
 * Scrub and cap every string inside a structured value: message parts, tool
 * call arguments and tool responses. Object keys are left as they are.
 */
export function scrubStrings(value: unknown, maxLength: number): unknown {
  if (typeof value === "string") return scrubPii(value).slice(0, maxLength);
  if (Array.isArray(value)) return value.map((item) => scrubStrings(item, maxLength));
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, scrubStrings(item, maxLength)]),
    );
  }
  return value;
}
