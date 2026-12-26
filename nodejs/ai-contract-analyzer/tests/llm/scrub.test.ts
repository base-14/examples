import { describe, expect, it } from "vitest";
import { scrubPii, scrubStrings } from "../../src/llm/scrub.ts";

describe("scrubPii", () => {
  it("replaces emails, phone numbers and IPv4 addresses", () => {
    expect(scrubPii("contact ops@example.com or 415-555-0100")).toBe("contact [EMAIL] or [PHONE]");
    expect(scrubPii("host 192.168.7.9 failed")).toBe("host [IP] failed");
    expect(scrubPii("(contact: a@b.io, server 10.9.8.7).")).toBe(
      "(contact: [EMAIL], server [IP]).",
    );
  });

  it("leaves IPv4 lookalikes alone", () => {
    expect(scrubPii("value 256.1.1.1 stays")).toBe("value 256.1.1.1 stays");
    expect(scrubPii("release v1.2.3.4 and 1.2.3.4.5")).toBe("release v1.2.3.4 and 1.2.3.4.5");
    expect(scrubPii("clause 4.2 applies")).toBe("clause 4.2 applies");
  });
});

describe("scrubStrings", () => {
  it("scrubs IPv4 addresses inside structured values", () => {
    expect(scrubStrings({ hosts: ["10.0.0.1", "db"], note: "on 172.16.4.5" }, 100)).toEqual({
      hosts: ["[IP]", "db"],
      note: "on [IP]",
    });
  });
});
