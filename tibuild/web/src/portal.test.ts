import { describe, expect, it } from "vitest";
import { portalTarget } from "./portal";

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
