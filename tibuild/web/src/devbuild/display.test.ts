import { describe, expect, it } from "vitest";
import { externalURL, isActiveBuild, parseBuildStatus } from "./display";

describe("build status", () => {
  it("polls only queued or running builds", () => {
    for (const status of ["PENDING", "PROCESSING"]) expect(isActiveBuild(parseBuildStatus(status))).toBe(true);
    for (const status of ["SUCCESS", "FAILURE", "ERROR", "ABORTED", "unknown", "constructor", null]) {
      expect(isActiveBuild(parseBuildStatus(status))).toBe(false);
    }
  });
});

describe("external build links", () => {
  it("uses only absolute HTTP and HTTPS URLs", () => {
    expect(externalURL("https://tekton.example.com/run/42")).toBe("https://tekton.example.com/run/42");
    for (const url of ["/local", "//example.com/run", "javascript:void(0)", "data:,example", undefined]) {
      expect(externalURL(url)).toBeUndefined();
    }
  });
});
