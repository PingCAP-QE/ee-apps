import { expect, test, type Page } from "@playwright/test";
import type { components } from "../src/api/schema";

// Adapted from the EE Portal DevBuild case to exercise the standalone routes.
const build = {
  id: 42,
  meta: { createdBy: "developer@pingcap.com", createdAt: "2026-09-02T06:00:00Z", updatedAt: "2026-09-02T06:05:00Z" },
  spec: { product: "tidb", edition: "community", platform: "linux/amd64", gitRef: "branch/master", gitHash: "0123456789abcdef0123456789abcdef01234567" },
  status: {
    status: "SUCCESS",
    pipelineViewURL: "https://tekton.example.com/build/42",
    tektonStatus: { pipelines: [{ name: "tidb-amd64", namespace: "ee-cd", platform: "linux/amd64", status: "Succeeded", url: "https://tekton.example.com/run/42" }] },
    buildReport: {
      images: [{ platform: "linux/amd64", url: "ghcr.io/pingcap/tidb:test" }],
      binaries: [{ component: "tidb", platform: "linux/amd64", url: "https://downloads.example.com/tidb.tar.gz", sha256URL: "https://downloads.example.com/tidb.sha256" }],
    },
  },
  permissions: { canRerun: true },
} satisfies components["schemas"]["DevBuild"];

async function mockAPI(page: Page, baseURL: string) {
  const devbuildURL = new URL("api/v2/devbuilds", baseURL);
  await page.route(`${devbuildURL.href}**`, async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path.endsWith("/capabilities")) {
      return route.fulfill({
        json: {
          products: [{ id: "tidb", label: "TiDB", editions: ["community"], platforms: ["linux", "linux/amd64"], defaultEdition: "community", defaultPlatform: "linux" }],
          pipelineEngines: ["tekton"],
          defaultPipelineEngine: "tekton",
        },
      });
    }
    if (path.endsWith("/42")) return route.fulfill({ json: build });
    if (path.endsWith("/404")) return route.fulfill({ status: 404, json: { code: 404, message: "build not found" } });
    if (url.searchParams.get("page") === "2") return route.fulfill({ json: [] });
    return route.fulfill({ json: url.searchParams.get("q") === "many"
      ? Array.from({ length: 30 }, (_, index) => ({ ...build, id: build.id + index }))
      : [build] });
  });
}

test.beforeEach(async ({ page, baseURL }) => {
  if (!baseURL) throw new Error("The TiBuild preview URL is required.");
  await mockAPI(page, baseURL);
});

test("opens the read-only list and detail, preserving search", async ({ page, baseURL }, testInfo) => {
  await page.goto("web");
  await expect(page).toHaveURL(`${baseURL}web`);
  const surface = page.locator(testInfo.project.name === "mobile" ? ".mobile-cards" : ".desktop-table");
  await expect(surface.getByText("branch/master")).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Search builds" });
  await search.fill("42");
  await search.press("Enter");
  await expect(page).toHaveURL(`${baseURL}web?q=42`);
  await page.getByRole("combobox", { name: "Product" }).click();
  await page.getByRole("option", { name: "TiDB" }).click();
  await expect(page).toHaveURL(`${baseURL}web?q=42&product=tidb`);
  await surface.getByRole("link", { name: "#42" }).click();
  await expect(page).toHaveURL(`${baseURL}web?q=42&product=tidb&build=42`);
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open pipeline" })).toHaveAttribute("href", "https://tekton.example.com/run/42");
  await expect(page.getByRole("link", { name: "Download" })).toHaveAttribute("href", "https://downloads.example.com/tidb.tar.gz");
  await expect(page.getByRole("link", { name: "SHA256" })).toHaveAttribute("href", "https://downloads.example.com/tidb.sha256");
  await expect(page.getByRole("button", { name: "Rerun build" })).toHaveCount(0);
  await page.reload();
  await page.getByRole("link", { name: "Development builds" }).click();
  await expect(page).toHaveURL(`${baseURL}web?q=42&product=tidb`);
  await expect(search).toHaveValue("42");
  await expect(page.getByRole("button", { name: "New build" })).toHaveCount(0);
});

test("opens a shared detail URL and handles a missing build", async ({ page }) => {
  await page.goto("web?build=42");
  await expect(page.getByText("ghcr.io/pingcap/tidb:test")).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await page.goto("web?build=404");
  await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
  await page.goto("web?build=invalid");
  await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
});

test("can return from an empty page and keeps the search filter", async ({ page }) => {
  await page.goto("web?q=many");
  await page.getByRole("button", { name: "Next" }).click();
  await expect(page).toHaveURL(/\?q=many&page=2$/);
  await expect(page.getByText("No builds found.")).toBeVisible();
  await page.getByRole("button", { name: "Previous" }).click();
  await expect(page).toHaveURL(/\?q=many$/);
});
