import { afterEach, describe, expect, it, vi } from "vitest";
import { accessiblePortalTarget, portalTarget } from "./portal";

describe("legacy web entry", () => {
  const url = new URL("https://prow.pingcap.net/tibuild/web?build=123&q=tag%2Fv1&scope=all&next=https://example.org");
  it("keeps the legacy app by default", () => {
    expect(portalTarget(url)).toBeUndefined();
    expect(portalTarget(url, "false")).toBeUndefined();
  });
  it("maps supported filters and build IDs to the Portal only when enabled", () => {
    expect(portalTarget(url, "true")).toBe("/web/tibuild/123?q=tag%2Fv1&scope=all");
    const list = new URL("?page=3&status=SUCCESS&direction=asc&product=tidb&createdBy=a", url);
    expect(portalTarget(list, "true")).toBe("/web/tibuild?page=3&status=SUCCESS&direction=asc&product=tidb&createdBy=a");
  });
  it("leaves other hosts, APIs, ambiguous IDs and invalid IDs alone", () => {
    for (const path of ["https://prow.tidb.net/tibuild/web", "/tibuild/api/v2/devbuilds",
      "?build=0", "?build=1&build=2", "?build=9999999999999999999", "?build=//example.org", "?build=1e3"]) {
      expect(portalTarget(new URL(path, url), "true")).toBeUndefined();
    }
  });
});

describe("Portal availability before cutover", () => {
  const url = new URL("https://prow.pingcap.net/tibuild/web?build=42&q=branch&next=elsewhere");
  afterEach(() => { vi.unstubAllGlobals(); });

  it("does not probe during the pilot, on the other host or during manual rollback", async () => {
    const probe = vi.fn();
    vi.stubGlobal("fetch", probe);
    expect(await accessiblePortalTarget(url)).toBeUndefined();
    expect(await accessiblePortalTarget(new URL("?legacy=1&build=42", url), "true")).toBeUndefined();
    expect(await accessiblePortalTarget(new URL("https://prow.tidb.net/tibuild/web"), "true")).toBeUndefined();
    expect(probe).not.toHaveBeenCalled();
  });

  it("checks only the mapped destination without following login redirects", async () => {
    const probe = vi.fn().mockResolvedValue(new Response(null, { headers: { "X-EE-Portal": "tibuild-v1" } }));
    vi.stubGlobal("fetch", probe);
    expect(await accessiblePortalTarget(url, "true")).toBe("/web/tibuild/42?q=branch");
    expect(probe).toHaveBeenCalledWith("/web/tibuild/42?q=branch", expect.objectContaining({
      method: "HEAD", redirect: "manual", cache: "no-store", mode: "same-origin", credentials: "same-origin",
      signal: expect.any(AbortSignal),
    }));
  });

  it.each([200, 302, 401, 403, 404, 503])("keeps the legacy page on an unverified %i", async status => {
    const headers = status === 200 ? undefined : { "X-EE-Portal": "tibuild-v1" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status, headers })));
    expect(await accessiblePortalTarget(url, "true")).toBeUndefined();
  });

  it("falls back on timeout", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("Timeout", "TimeoutError")));
    expect(await accessiblePortalTarget(url, "true")).toBeUndefined();
  });
});
