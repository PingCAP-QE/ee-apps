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
      images: [{
        platform: "linux/amd64",
        url: "ghcr.io/pingcap/tidb:test",
        syncURL: "https://sync.example.com/tasks?sourceImage=ghcr.io%2Fpingcap%2Ftidb%3Atest",
      }],
      binaries: [{
        component: "tidb", platform: "linux/amd64",
        url: "https://downloads.example.com/tidb.tar.gz",
        sha256URL: "https://downloads.example.com/tidb.sha256",
        approvalURL: "https://approvals.example.com/grants?repository=registry.example.com%2Ftidb&tag=v8.5.4&file=tidb.tar.gz",
      }],
    },
  },
  permissions: { canRerun: true },
} satisfies components["schemas"]["DevBuild"];

async function mockAPI(page: Page, baseURL: string) {
  await page.route(new URL("api/v2/me", baseURL).href, (route) => route.fulfill({
    json: { name: "Alex Lin", email: build.meta.createdBy },
  }));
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
    if (url.searchParams.get("q") === "outcomes") {
      if (url.searchParams.get("page") === "2") return route.fulfill({
        json: [{ ...build, status: { status: "PROCESSING" } }],
      });
      const statuses = ["SUCCESS", "FAILURE", "ERROR", "ABORTED", ...Array<string>(26).fill("PENDING")];
      return route.fulfill({ json: statuses.map((status, index) => ({ ...build, id: build.id + index, status: { status } })) });
    }
    if (url.searchParams.get("page") === "2") return route.fulfill({ json: [] });
    if (url.searchParams.get("createdBy") === "sam@example.com") return route.fulfill({
      json: [{ ...build, meta: { ...build.meta, createdBy: "sam@example.com" } }],
    });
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
  await page.getByRole("button", { name: "Filter by Product" }).click();
  const product = page.getByRole("dialog", { name: "Filter by Product" });
  await product.getByRole("textbox", { name: "Search options" }).fill("tIDB");
  await product.getByRole("radio", { name: "TiDB" }).click();
  await expect(page).toHaveURL(`${baseURL}web?q=42&product=tidb`);
  await surface.getByRole("link", { name: "#42" }).click();
  await expect(page).toHaveURL(`${baseURL}web?q=42&product=tidb&build=42`);
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open pipeline" })).toHaveAttribute("href", "https://tekton.example.com/run/42");
  await expect(page.getByRole("link", { name: "Download for employees" })).toHaveAttribute("href", "https://downloads.example.com/tidb.tar.gz");
  await expect(page.getByRole("link", { name: "SHA256" })).toHaveAttribute("href", "https://downloads.example.com/tidb.sha256");
  const syncImage = page.getByRole("link", { name: "[🧪] Sync image", exact: true });
  await expect(syncImage).toHaveAttribute("href", build.status.buildReport.images[0].syncURL);
  await expect(syncImage).toHaveAccessibleDescription("Sync image to cloud registry for testing");
  await expect(page.getByRole("link", { name: "Request customer download" })).toHaveAttribute("href", build.status.buildReport.binaries[0].approvalURL);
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

test("shows the current account and filters by creator on the server", async ({ page, baseURL }) => {
  const mine = page.waitForRequest((request) => new URL(request.url()).searchParams.get("scope") === "mine");
  await page.goto("web");
  await mine;
  await expect(page.getByRole("button", { name: "My builds" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Account: Alex Lin" }).click();
  const account = page.getByRole("menu");
  await expect(account.getByText(build.meta.createdBy)).toBeVisible();
  await expect(account.getByRole("menuitem", { name: "Sign out" })).toHaveAttribute("href", new URL("logout", baseURL).pathname);
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "All builds" }).click();
  const creatorFilter = page.getByRole("button", { name: "Filter by Created by" });
  await creatorFilter.click();
  const creator = page.getByRole("textbox", { name: "Creator email" });
  await creator.fill("sam@example.com");
  const filtered = page.waitForRequest((request) => {
    const params = new URL(request.url()).searchParams;
    return params.get("scope") === "all" && params.get("createdBy") === "sam@example.com";
  });
  await creator.press("Enter");
  await filtered;
  await expect(page.getByRole("button", { name: "sam@example.com" }).filter({ visible: true })).toBeVisible();
  await page.getByRole("link", { name: "#42" }).filter({ visible: true }).click();
  await page.getByRole("link", { name: "Development builds" }).click();
  await expect(creatorFilter).toHaveAccessibleName("Filter by Created by (active)");
  await creatorFilter.click();
  await expect(creator).toHaveValue("sam@example.com");
});

test("calculates success rate from the current page of builds", async ({ page, baseURL }) => {
  const apiPrefix = new URL("api/v2/", baseURL).href;
  const requested = new Set<string>();
  page.on("request", (request) => {
    if (request.url().startsWith(apiPrefix)) requested.add(new URL(request.url()).pathname);
  });
  await page.goto("web?q=outcomes");
  const summary = page.getByRole("region", { name: "Current page success rate" });
  await expect(summary.getByText("33.3%")).toBeVisible();
  await expect(summary.getByText("1 of 3 completed")).toBeVisible();
  await page.getByRole("button", { name: "Next" }).click();
  await expect(summary.getByText("No completed builds")).toBeVisible();
  await expect(summary.getByText("—", { exact: true })).toBeVisible();
  expect(Array.from(requested).sort()).toEqual(["devbuilds", "devbuilds/capabilities", "me"].map((path) => new URL(path, apiPrefix).pathname));
});


test("reveals page numbers as they load and reuses the current list API to sort", async ({ page }, testInfo) => {
  await page.goto("web?q=outcomes");
  const pagination = page.getByRole("navigation", { name: "Build pages" });
  await expect(pagination.getByRole("button", { name: "Current page 1" })).toHaveAttribute("aria-current", "page");
  await expect(pagination.getByRole("button", { name: "Go to page 2" })).toHaveCount(0);
  await expect(page.getByText("Showing 1–30")).toBeVisible();
  await pagination.getByRole("button", { name: "Next page" }).click();
  await expect(page.getByText("Showing 31–31")).toBeVisible();
  await expect(pagination.getByRole("button", { name: "Next page" })).toBeDisabled();
  await pagination.getByRole("button", { name: "Go to page 1" }).click();
  await expect(page.getByText("Showing 1–30")).toBeVisible();
  await pagination.getByRole("button", { name: "Go to page 2" }).click();
  await expect(page.getByText("Showing 31–31")).toBeVisible();

  const sorted = page.waitForRequest((request) => {
    const params = new URL(request.url()).searchParams;
    return params.get("sort") === "createdAt" && params.get("direction") === "asc" && params.get("q") === "outcomes" && params.get("page") === "1";
  });
  if (testInfo.project.name === "mobile") {
    await page.getByRole("combobox", { name: "Sort by created" }).click();
    await page.getByRole("option", { name: "Oldest first" }).click();
  } else {
    await page.getByRole("button", { name: "Created column menu" }).click();
    await page.getByRole("menuitemradio", { name: "Sort ascending" }).click();
    await expect(page.getByRole("columnheader", { name: /Created Created column menu/ })).toHaveAttribute("aria-sort", "ascending");
  }
  await sorted;
  await expect(page).toHaveURL(/\?q=outcomes&direction=asc$/);
  await expect(page.getByText("Showing 1–30")).toBeVisible();
});

test("applies a single status filter and can clear it with Any status", async ({ page }) => {
  await page.goto("web?q=outcomes&page=2");
  await expect(page.getByText("Showing 31–31")).toBeVisible();
  const trigger = page.getByRole("button", { name: "Filter by Status" });
  await trigger.click();
  const menu = page.getByRole("dialog", { name: "Filter by Status" });
  await menu.getByRole("textbox", { name: "Search options" }).fill("succ");
  await expect(menu.getByRole("radio", { name: "Failed" })).toHaveCount(0);
  await menu.getByRole("radio", { name: "Succeeded" }).click();
  await expect(page).toHaveURL(/\?q=outcomes&status=SUCCESS$/);
  await expect(trigger).toHaveAccessibleName("Filter by Status (active)");
  await trigger.click();
  await expect(menu.getByRole("radio", { name: "Succeeded" })).toBeChecked();
  await menu.getByRole("radio", { name: "Any status" }).click();
  await expect(page).toHaveURL(/\?q=outcomes$/);
});

test("column menus pin, size, hide and restore columns", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name === "mobile", "Column layout applies to the desktop table");
  await page.setViewportSize({ width: 980, height: 850 });
  await page.goto("web");
  const table = page.locator(".desktop-table");
  const productMenu = page.getByRole("button", { name: "Product column menu" });
  const product = table.locator('th[data-build-column="product"]');
  await productMenu.click();
  const actions = page.getByRole("menu", { name: "Product column actions" });
  await expect(actions.getByRole("menuitemradio")).toHaveCount(0);
  await expect(actions.getByRole("menuitem")).toHaveCount(5);

  await actions.getByRole("menuitem", { name: "Pin column" }).click();
  await page.getByRole("menuitemradio", { name: "Pin left" }).click();
  await expect(table.locator("th").first()).toHaveAttribute("data-build-column", "product");
  const viewport = page.getByRole("region", { name: "Development builds table" });
  await viewport.evaluate((element) => { element.scrollLeft = 110; });
  await expect.poll(async () => {
    const viewportBox = await viewport.boundingBox();
    const productBox = await product.boundingBox();
    return Math.abs((productBox?.x ?? 0) - (viewportBox?.x ?? 0));
  }).toBeLessThan(2);
  await viewport.evaluate((element) => { element.scrollLeft = 0; });

  const productWidth = table.locator("col").first();
  const defaultWidth = await productWidth.evaluate((element) => (element as HTMLElement).style.width);
  await productMenu.click();
  await actions.getByRole("menuitem", { name: "Autosize this column" }).click();
  await expect.poll(() => productWidth.evaluate((element) => (element as HTMLElement).style.width)).not.toBe(defaultWidth);

  await productMenu.click();
  await actions.getByRole("menuitem", { name: "Autosize all columns" }).click();
  await expect(table.locator("col").nth(1)).not.toHaveAttribute("style", "width: 230px;");
  await productMenu.click();
  await actions.getByRole("menuitem", { name: "Choose columns" }).click();
  const chooser = page.getByRole("dialog", { name: "Choose columns" });
  await expect(chooser.getByRole("checkbox", { name: "Build / Git ref" })).toBeDisabled();
  await chooser.getByRole("checkbox", { name: "Status" }).uncheck();
  await page.keyboard.press("Escape");
  await expect(table.locator('th[data-build-column="status"]')).toHaveCount(0);

  await page.reload();
  await expect(table.locator("th").first()).toHaveAttribute("data-build-column", "product");
  await expect(table.locator('th[data-build-column="status"]')).toHaveCount(0);
  await productMenu.click();
  await actions.getByRole("menuitem", { name: "Reset columns" }).click();
  await expect(table.locator("th").first()).toHaveAttribute("data-build-column", "build");
  await expect(table.locator('th[data-build-column="status"]')).toBeVisible();
  await expect(table.locator("col").nth(1)).toHaveAttribute("style", "width: 150px;");
});
