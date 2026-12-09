import { describe, expect, it } from "vitest";
import { decodeCustomerName, decodeHtmlEntities } from "../html-entities";
import { formatCustomerName } from "../chat-script";

describe("decodeHtmlEntities", () => {
  it("is a general decoder, not a replace of &#039; alone", () => {
    expect(decodeHtmlEntities("&quot;")).toBe('"');
    expect(decodeHtmlEntities("&amp;")).toBe("&");
    expect(decodeHtmlEntities("&#39;")).toBe("'");
    expect(decodeHtmlEntities("&#039;")).toBe("'");
    expect(decodeHtmlEntities("&#x27;")).toBe("'");
    expect(decodeHtmlEntities("&apos;")).toBe("'");
    expect(decodeHtmlEntities("A &amp; B &quot;C&quot;")).toBe('A & B "C"');
  });

  it("leaves a name without entities unchanged", () => {
    expect(decodeHtmlEntities("MUHAMMAD SAHINU BIN INSANU")).toBe(
      "MUHAMMAD SAHINU BIN INSANU",
    );
  });

  it("leaves unknown named entities intact", () => {
    expect(decodeHtmlEntities("&notanentity;")).toBe("&notanentity;");
  });
});

describe("decodeCustomerName / formatCustomerName", () => {
  // Golden case 02634395 — portal stored YA&#039;ASAK via Laravel htmlspecialchars.
  it("prints SITI AYESAH BINTI YA'ASAK from the crawled entity form", () => {
    const stored = "SITI AYESAH BINTI YA&#039;ASAK";
    expect(decodeCustomerName(stored)).toBe("SITI AYESAH BINTI YA'ASAK");
    expect(formatCustomerName(stored)).toBe("SITI AYESAH BINTI YA'ASAK");
    expect(formatCustomerName(stored)).not.toMatch(/&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);/);
  });

  it("dashes a blank name for chat scripts", () => {
    expect(formatCustomerName("")).toBe("—");
    expect(formatCustomerName("   ")).toBe("—");
    expect(formatCustomerName(null)).toBe("—");
  });
});

describe("package names with an inch mark (2026-12-09)", () => {
  it("decodes every string field of a row and keeps the rest", async () => {
    const { decodeStringFields } = await import("../html-entities");
    const row = { package: "RM189 (TV 55&quot;)", email: "a&amp;b@x.com", director_name: null, n: 3 };
    expect(decodeStringFields(row)).toEqual({ package: 'RM189 (TV 55")', email: "a&b@x.com", director_name: null, n: 3 });
  });

  it("the crawl stores the real quote", async () => {
    const { extractCases } = await import("../crawler/scraper");
    const [c] = extractCases(
      [{ prefix_with_no: "202600001", customer_name: "YA&#039;ASAK", application_item: { item_name: "Unifi Business Premium 2.0 500M with Device (MESH6) RM189 (TV 55&quot;)" } }],
      "https://wifibizz.com",
    );
    expect(c.package).toBe('Unifi Business Premium 2.0 500M with Device (MESH6) RM189 (TV 55")');
    expect(c.full_name).toBe("YA'ASAK");
  });

  it("the consent chat prints a stored, still-escaped package with a real quote", async () => {
    const { formatPackage } = await import("../chat-script");
    expect(formatPackage("Unifi Business 500M RM189 (TV 55&quot;)")).toBe('Unifi Business 500M RM189 (TV 55")');
  });
});
