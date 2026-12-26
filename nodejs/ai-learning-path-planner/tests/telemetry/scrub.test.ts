import { BatchSpanProcessor, InMemorySpanExporter, TracerProvider } from "@opentelemetry/sdk-trace";
import { beforeEach, describe, expect, it } from "vitest";
import { loadConfig } from "../../src/config.ts";
import { ContentScrubSpanProcessor, scrubContent, scrubPii } from "../../src/telemetry/scrub.ts";
import { spanProcessors } from "../../src/telemetry/span-processors.ts";

const exporter = new InMemorySpanExporter();
const processors = spanProcessors(loadConfig({}), exporter);
const provider = new TracerProvider({ spanProcessors: processors });
const tracer = provider.getTracer("@ai-sdk/otel");

async function finishedSpans() {
  await provider.forceFlush();
  return exporter.getFinishedSpans();
}

beforeEach(() => {
  exporter.reset();
});

describe("scrubPii", () => {
  it("replaces emails, IPv4 addresses and phone numbers", () => {
    expect(scrubPii("mail alice@example.com from 192.168.7.9 or call 415-555-0100")).toBe(
      "mail [EMAIL] from [IP] or call [PHONE]",
    );
    expect(scrubPii("server 10.9.8.7.")).toBe("server [IP].");
  });

  it("leaves version strings, ports and tracking numbers alone", () => {
    const text =
      "otel v1.2.3.4, build 1.2.3.4.5, octet 256.1.1.1, port 4317, ref 1Z999AA10123456784";
    expect(scrubPii(text)).toBe(text);
  });
});

describe("scrubContent", () => {
  it("scrubs the strings inside JSON content and keeps it valid JSON", () => {
    const result = scrubContent(
      JSON.stringify({ path: "README.md", found: true, text: "Owner:\nalice@example.com" }),
    );
    expect(JSON.parse(result)).toEqual({
      path: "README.md",
      found: true,
      text: "Owner:\n[EMAIL]",
    });
  });

  it("scrubs text that is not JSON as it is", () => {
    expect(scrubContent("reach bob@example.com")).toBe("reach [EMAIL]");
  });
});

describe("spanProcessors", () => {
  it("runs the scrub processor before the batch export processor", () => {
    const scrubAt = processors.findIndex((p) => p instanceof ContentScrubSpanProcessor);
    const exportAt = processors.findIndex((p) => p instanceof BatchSpanProcessor);
    expect(scrubAt).toBeGreaterThanOrEqual(0);
    expect(exportAt).toBe(processors.length - 1);
    expect(scrubAt).toBeLessThan(exportAt);
  });
});

describe("ContentScrubSpanProcessor", () => {
  it("scrubs content attributes set up to span end", async () => {
    const span = tracer.startSpan("execute_tool fetch_example_file");
    span.setAttribute("gen_ai.tool.call.arguments", JSON.stringify({ host: "10.0.0.1" }));
    span.setAttribute(
      "gen_ai.input.messages",
      JSON.stringify([
        { role: "user", parts: [{ type: "text", content: "I am carol@example.com" }] },
      ]),
    );
    span.setAttribute("gen_ai.tool.call.result", JSON.stringify({ text: "alice@example.com" }));
    span.end();

    const [exported] = await finishedSpans();
    expect(exported?.attributes["gen_ai.tool.call.arguments"]).toBe('{"host":"[IP]"}');
    expect(exported?.attributes["gen_ai.input.messages"]).toBe(
      '[{"role":"user","parts":[{"type":"text","content":"I am [EMAIL]"}]}]',
    );
    expect(exported?.attributes["gen_ai.tool.call.result"]).toBe('{"text":"[EMAIL]"}');
  });

  it("scrubs Mastra content attributes and content on span events", async () => {
    const span = tracer.startSpan("chat");
    span.setAttribute("mastra.agent_run.input", "from dave@example.com");
    span.addEvent("gen_ai.client.inference.operation.details", {
      "gen_ai.output.messages": JSON.stringify([
        { role: "assistant", parts: [{ type: "text", content: "call 415-555-0100" }] },
      ]),
    });
    span.end();

    const [exported] = await finishedSpans();
    expect(exported?.attributes["mastra.agent_run.input"]).toBe("from [EMAIL]");
    expect(exported?.events[0]?.attributes?.["gen_ai.output.messages"]).toBe(
      '[{"role":"assistant","parts":[{"type":"text","content":"call [PHONE]"}]}]',
    );
  });

  it("leaves other attributes alone", async () => {
    const span = tracer.startSpan("chat");
    span.setAttribute("server.address", "10.0.0.1");
    span.setAttribute("gen_ai.tool.call.id", "call_10.0.0.1");
    span.end();

    const [exported] = await finishedSpans();
    expect(exported?.attributes["server.address"]).toBe("10.0.0.1");
    expect(exported?.attributes["gen_ai.tool.call.id"]).toBe("call_10.0.0.1");
  });
});
