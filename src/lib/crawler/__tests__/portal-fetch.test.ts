import { afterEach, describe, expect, it, vi } from "vitest";
import { portalFetch } from "@/lib/crawler/scraper";

function timeoutError() {
  return new DOMException("The operation was aborted due to timeout", "TimeoutError");
}

afterEach(() => vi.unstubAllGlobals());

describe("portalFetch", () => {
  it("retries once after a timeout and returns the second answer", async () => {
    const ok = new Response("ok");
    const fetchMock = vi.fn().mockRejectedValueOnce(timeoutError()).mockResolvedValueOnce(ok);
    vi.stubGlobal("fetch", fetchMock);
    await expect(portalFetch("logging in", "https://x.test", {}, 1000)).resolves.toBe(ok);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("names the step when every try times out", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(timeoutError()));
    await expect(portalFetch("logging in", "https://x.test", {}, 30000)).rejects.toThrow(
      /WifiBizz did not answer in time while logging in \(2 tries, 30s each\)/,
    );
  });

  it("does not retry other errors", async () => {
    const fetchMock = vi.fn().mockRejectedValue(new TypeError("fetch failed"));
    vi.stubGlobal("fetch", fetchMock);
    await expect(portalFetch("logging in", "https://x.test", {}, 1000)).rejects.toThrow("fetch failed");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
