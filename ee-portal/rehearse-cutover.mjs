// Exercise production bundles with every browser request intercepted locally.
import assert from "node:assert/strict";
import { basename, join } from "node:path";
import { chromium, expect } from "@playwright/test";

const [legacy, enabled, rollout] = process.argv.slice(2);
assert(legacy && enabled && rollout, "Expected legacy dist, redirect-enabled dist and rollout directory");
const browser = await chromium.launch();
try {
  for (const [scenario, bundle, status, switchPage] of [
    ["pilot", legacy, 200, false],
    ["cutover", enabled, 200, true],
    ["login", enabled, 302, false],
    ["denied", enabled, 403, false],
    ["unavailable", enabled, 503, false],
    ["manual bypass", enabled, 200, false],
    ["rollback", legacy, 200, false],
  ]) {
    const page = await browser.newPage({ serviceWorkers: "block" });
    const requests = [];
    const origin = "https://prow.pingcap.net";
    const oldPath = "/tibuild/web?build=42&q=branch" + (scenario === "manual bypass" ? "&legacy=1" : "");
    const target = "/web/tibuild/42?q=branch";
    const restoring = scenario === "rollback";
    const portal = join(rollout, restoring ? "stage" : "switch");
    // Model a rolling update where the HTML and chunks hit different replicas.
    const assets = join(rollout, restoring ? "switch" : "stage");
    await page.route("**/*", route => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      requests.push([request.method(), path + url.search]);
      if (url.origin !== origin) return route.abort();
      if (path === "/tibuild/web") return route.fulfill({ path: join(bundle, "index.html") });
      if (path.startsWith("/tibuild/assets/") || path.startsWith("/web/assets/")) {
        return route.fulfill({ path: join(path.startsWith("/web/") ? assets : bundle, "assets", basename(path)) });
      }
      if (path === "/web/tibuild/42") {
        if (request.method() === "HEAD") return route.fulfill({
          status, headers: status === 302 ? { location: "/login" } : { "X-EE-Portal": "tibuild-v1" },
        });
        return route.fulfill({ path: join(portal, "index.html") });
      }
      if (path === "/tibuild/api/v2/me") return route.fulfill({ json: { email: "pilot@example.org" } });
      return route.fulfill({ status: 404, json: {} });
    });
    await page.goto(origin + oldPath);
    await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
    await expect(page).toHaveURL(origin + (switchPage ? target : oldPath));
    assert.deepEqual(requests.filter(([method]) => method !== "GET"),
      bundle === enabled && scenario !== "manual bypass" ? [["HEAD", target]] : []);
    assert(!requests.some(([, path]) => path === "/login"));
    if (restoring) {
      await page.goto(origin + target);
      await expect(page.getByRole("link", { name: "EE Portal" })).toBeVisible();
      await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
      assert(requests.every(([method]) => method === "GET"));
    }
    await page.close();
    console.log("PASS", scenario);
  }
} finally {
  await browser.close();
}
