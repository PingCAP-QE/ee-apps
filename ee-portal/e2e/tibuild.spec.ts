import { expect, test, type Locator, type Page, type Route } from "@playwright/test";
import type { components } from "../src/features/tibuild/api/schema";

// Exercise Portal navigation against the existing TiBuild API.
const build = {
  id: 42,
  meta: { createdBy: "developer@pingcap.com", createdAt: "2026-09-02T06:00:00Z", updatedAt: "2026-09-02T06:05:00Z" },
  spec: { product: "tidb", edition: "community", platform: "linux/amd64", gitRef: "branch/master", gitHash: "0123456789abcdef0123456789abcdef01234567" },
  status: {
    status: "SUCCESS",
    pipelineViewURLs: ["https://tekton.example.com/build/42"],
    tektonStatus: { pipelines: [{ name: "tidb-amd64", namespace: "ee-cd", platform: "linux/amd64", status: "Succeeded", url: "https://tekton.example.com/run/42" }] },
    buildReport: {
      images: [{
        platform: "linux/amd64",
        url: "ghcr.io/pingcap/tidb:test",
        syncURL: "https://sync.example.com/tasks?sourceImage=ghcr.io%2Fpingcap%2Ftidb%3Atest",
      }],
      binaries: [{
        component: "tidb", platform: "linux/amd64",
        ociFile: { repo: "registry.example.com/tidb", tag: "v8.5.4", file: "tidb.tar.gz" },
        url: "https://downloads.example.com/tidb.tar.gz",
        sha256URL: "https://downloads.example.com/tidb.sha256",
        approvalURL: "https://approvals.example.com/grants?repository=registry.example.com%2Ftidb&tag=v8.5.4&file=tidb.tar.gz",
      }],
    },
  },
  permissions: { canRerun: true },
} satisfies components["schemas"]["DevBuild"];

const gsaBuild = {
  ...build,
  id: 2042,
  spec: { ...build.spec, scenario: "gsa", githubRepo: "pingcap/tidb-ghsa-aaaa-bbbb-cccc", gitRef: "pull/7" },
} satisfies components["schemas"]["DevBuild"];

async function mockAPI(page: Page, baseURL: string) {
  await page.route(new URL("/tibuild/api/v2/me", baseURL).href, (route) => route.fulfill({
    json: { name: "Alex Lin", email: build.meta.createdBy },
  }));
  const apiURL = new URL("/tibuild/api/v2/", baseURL);
  await page.route((url) => url.origin === apiURL.origin &&
    (url.pathname === apiURL.pathname + "devbuilds/capabilities" || url.pathname.startsWith(apiURL.pathname + "builds/")), async (route) => {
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
    if (path.endsWith(`/${gsaBuild.id}`)) return path.includes("/gsa/")
      ? route.fulfill({ json: gsaBuild }) : route.fulfill({ status: 404, json: {} });
    if (path.endsWith("/42")) return route.fulfill({ json: build });
    if (path.endsWith("/404")) return route.fulfill({ status: 404, json: { code: 404, message: "build not found" } });
    if (path.endsWith("/builds/gsa")) return route.fulfill({ json: [gsaBuild] });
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

test("groups images by platform, tag and repository while copying the full reference", async ({ page, context }) => {
  const repo = "registry.example.org:5000/team";
  const version = "v8.5.6-20260929-90b507c-2-g88d099730b";
  const image = { platform: "multi-arch", url: `${repo}/br:${version}`, internalURL: "internal.example.org/br:stable" };
  const images = [
    image,
    { platform: "multi-arch", url: repo + "/tidb:pull-1-88d0997" },
    { platform: "linux/arm64", url: repo + "/br@sha256:" + "a".repeat(64) },
    { platform: "multi-arch", url: repo + "/tidb:" + version },
    { ...image, internalURL: "mirror.example.org/br:stable" },
    { platform: "multi-arch", url: repo + "/tidb:pull-1" },
    { platform: "linux/arm64", url: repo + "/tidb" },
  ];
  await page.route("**/api/v2/builds/dev/42", route => route.fulfill({
    json: { ...build, status: { ...build.status, buildReport: { images } } },
  }));
  await page.goto("web/tibuild/42");
  const section = page.getByRole("region", { name: "Container images" });
  const platforms = section.locator(":scope > details");
  await expect(platforms.locator(":scope > summary code")).toHaveText(["multi-arch", "linux/arm64"]);
  const tags = platforms.first().locator("details");
  await expect(tags.locator("summary code")).toHaveText([version, "pull-1-88d0997", "pull-1"]);
  await expect(tags.first().getByRole("listitem")).toHaveCount(2);
  await expect(tags.first().getByText(repo + "/tidb", { exact: true })).toBeVisible();
  await expect(tags.first().getByText(image.internalURL)).toBeVisible();
  await expect(tags.first().getByText("mirror.example.org/br:stable")).toBeVisible();
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await tags.first().getByRole("button", { name: "Copy image reference" }).first().click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(image.url);
  await expect(tags.nth(1).locator("ul")).toBeHidden();
  await tags.nth(1).locator("summary").click();
  await expect(tags.nth(1).locator("ul")).toBeVisible();
  await platforms.last().locator(":scope > summary").click();
  await expect(platforms.last().locator("details summary code")).toHaveText(["@sha256:" + "a".repeat(64), "Untagged"]);
  await expect(platforms.last().getByText(repo + "/br", { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("groups binary filenames under the right platform and tag without dropping download targets", async ({ page }) => {
  const original = build.status.buildReport.binaries[0];
  const other = { ...original.ociFile, repo: "registry.example.org/other" };
  const binaries = [
    original,
    { ...original, ociFile: { ...original.ociFile, tag: "master" } },
    { ...original, platform: "linux/arm64" },
    { ...original, ociFile: { ...original.ociFile, file: "br.tar.gz" } },
    { ...original, ociFile: other, url: "https://downloads.example.com/other.tar.gz" },
    { component: "legacy", url: "https://downloads.example.com/legacy" },
  ];
  await page.route("**/api/v2/builds/dev/42", route => route.fulfill({
    json: { ...build, status: { ...build.status, buildReport: { binaries } } },
  }));
  await page.goto("web/tibuild/42");
  const section = page.getByRole("region", { name: "Binary downloads" });
  const platforms = section.locator(":scope > details");
  await expect(platforms.locator(":scope > summary code")).toHaveText(["linux/amd64", "linux/arm64", "Unknown platform"]);
  const tags = platforms.first().locator("details");
  await expect(tags.locator("summary code")).toHaveText(["v8.5.4", "master"]);
  const files = tags.first().getByRole("listitem");
  await expect(files).toHaveCount(2);
  await expect(files.last().getByText("br.tar.gz")).toBeVisible();
  await expect(files.first().getByText(other.repo)).toBeVisible();
  const links = files.first().getByRole("link", { name: "tidb.tar.gz", exact: true });
  await expect(links).toHaveCount(2);
  await expect(links.last()).toHaveAttribute("href", binaries[4].url);
  await platforms.last().locator(":scope > summary").click();
  await expect(platforms.last().getByText("Untagged")).toBeVisible();
  await expect(platforms.last().getByText("legacy", { exact: true })).toBeVisible();
});

test("keeps the binary download and its two icon actions on one line with tooltips", async ({ page }) => {
  const original = build.status.buildReport.binaries[0];
  const file = "tidb-lightning-ctl-v8.5.6-20260929-90b507c-2-g88d099730b-linux-amd64.tar.gz";
  const binaries = [
    { ...original, ociFile: { ...original.ociFile, file } },
    { ...original, url: "javascript:void(0)", sha256URL: "file:///bad", approvalURL: undefined },
  ];
  await page.route("**/api/v2/builds/dev/42", route => route.fulfill({
    json: { ...build, status: { ...build.status, buildReport: { binaries } } },
  }));
  await page.goto("web/tibuild/42");
  const files = page.getByRole("region", { name: "Binary downloads" }).getByRole("listitem");
  const row = files.first();
  const download = row.getByRole("link", { name: file, exact: true });
  const checksum = row.getByRole("link", { name: "SHA256 for " + file });
  const approval = row.getByRole("link", { name: "Request customer download for " + file });
  await expect(download).toHaveAttribute("href", original.url);
  await expect(checksum).toHaveAttribute("href", original.sha256URL);
  await expect(approval).toHaveAttribute("href", original.approvalURL);
  await expect(download).toHaveText(file);
  await expect(checksum).toHaveText("SHA256");
  await expect(approval.locator("svg")).toBeVisible();
  await expect(approval).toHaveText("");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect(files.last().getByText("tidb.tar.gz")).toBeVisible();
  await expect(files.last().getByRole("link")).toHaveCount(0);
  const positions = await row.getByRole("link").evaluateAll(links => links.map(link => {
    const { left, right, y, height } = link.getBoundingClientRect();
    return { left, right, center: y + height / 2 };
  }));
  const [first, second, third] = positions;
  expect(first.right).toBeLessThan(second.left);
  expect(second.right).toBeLessThan(third.left);
  expect(Math.abs(first.center - third.center)).toBeLessThan(2);
  expect(Math.abs(second.center - third.center)).toBeLessThan(2);
  expect(third.right).toBeCloseTo(await row.evaluate(el => el.getBoundingClientRect().right), 0);
  for (const [link, hint] of [
    [download, "Download for PingCAP employees · " + file],
    [checksum, "Download the SHA256 checksum for this file"],
    [approval, "Request approval for a customer to download this file"],
  ] as const) {
    await link.focus();
    await expect(page.getByRole("tooltip")).toHaveText(hint);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  }
});

test("shows distinct pipeline links when run details are unavailable", async ({ page }) => {
  const urls = ["https://tekton.example.com/amd64", "https://tekton.example.com/arm64"];
  await page.route("**/api/v2/builds/dev/42", route => route.fulfill({
    json: { ...build, status: { status: "SUCCESS", pipelineViewURLs: [...urls, urls[0]] } },
  }));
  await page.goto("web/tibuild/42");
  const links = page.getByRole("link", { name: /^Open pipeline/ });
  await expect(links).toHaveCount(2);
  await expect(links.first()).toHaveAttribute("href", urls[0]);
  await expect(links.last()).toHaveAttribute("href", urls[1]);
});

const holdBuilds = process.env.VITE_HOLD_GSA_BUILDS === "true";

test("the read-only rollout can exclude GSA builds independently", async ({ page }) => {
  test.skip(!holdBuilds);
  const requests: string[] = [];
  page.on("request", r => {
    if (/\/gsa\/api\/|\/builds\/gsa/.test(r.url())) requests.push(r.url());
  });
  await page.goto("web/tibuild");
  await expect(page.getByRole("link", { name: "#42", exact: true }).first()).toBeVisible();
  await expect(page.getByRole("link", { name: "GSA builds" })).toHaveCount(0);
  for (const path of ["gsa", "gsa/new"]) {
    await page.goto("web/tibuild/" + path);
    await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
    await expect(page.getByText("New GSA build")).toHaveCount(0);
  }
  expect(requests).toEqual([]);
});

test("keeps ordinary and GSA build lists separate and returns to GSA from a shared detail URL", async ({ page }) => {
  test.skip(holdBuilds);
  await page.goto("web/tibuild");
  const buildResults = page.getByRole("region", { name: "Build results" });
  const scenarios = page.getByRole("navigation", { name: "Build scenario" });
  const ordinary = buildResults.getByRole("link", { name: "#42", exact: true });
  const gsa = buildResults.getByRole("link", { name: `#${gsaBuild.id}`, exact: true });
  await expect(ordinary).toBeVisible();
  await expect(gsa).toHaveCount(0);

  const list = page.waitForRequest((request) => {
    const url = new URL(request.url());
    return url.pathname === "/tibuild/api/v2/builds/gsa" && url.searchParams.get("scope") === "mine";
  });
  await scenarios.getByRole("link", { name: "GSA builds" }).click();
  await list;
  await expect(page).toHaveURL(/\/web\/tibuild\/gsa$/);
  await expect(scenarios.getByRole("link", { name: "GSA builds" })).toHaveAttribute("aria-current", "page");
  await expect(gsa).toBeVisible();
  await expect(ordinary).toHaveCount(0);
  await expect(buildResults.getByText(gsaBuild.spec.githubRepo, { exact: true }).filter({ visible: true })).toBeVisible();

  const search = page.getByRole("searchbox", { name: "Search builds" });
  await search.fill("pull/7");
  await search.press("Enter");
  await gsa.click();
  await expect(page).toHaveURL(/\/web\/tibuild\/gsa\/2042\?q=pull%2F7$/);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Build #2042" })).toBeVisible();
  await expect(page.getByRole("main").getByText("GSA", { exact: true })).toBeVisible();
  await page.getByRole("link", { name: "GSA builds" }).click();
  await expect(page).toHaveURL(/\/web\/tibuild\/gsa\?q=pull%2F7$/);
  await expect(search).toHaveValue("pull/7");
  await scenarios.getByRole("link", { name: "Development builds" }).click();
  await expect(ordinary).toBeVisible();
  await expect(gsa).toHaveCount(0);
});

test("opens the list and detail, preserving search", async ({ page, baseURL }, testInfo) => {
  await page.goto("web/tibuild");
  await expect(page).toHaveURL(`${baseURL}web/tibuild`);
  const surface = page.locator(testInfo.project.name === "mobile" ? ".mobile-cards" : ".desktop-table");
  await expect(surface.getByText("branch/master")).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Search builds" });
  await search.fill("42");
  await search.press("Enter");
  await expect(page).toHaveURL(`${baseURL}web/tibuild?q=42`);
  await page.getByRole("button", { name: "Filter by Product" }).click();
  const product = page.getByRole("dialog", { name: "Filter by Product" });
  await product.getByRole("textbox", { name: "Search options" }).fill("tIDB");
  await product.getByRole("radio", { name: "TiDB" }).click();
  await expect(page).toHaveURL(`${baseURL}web/tibuild?q=42&product=tidb`);
  await surface.getByRole("link", { name: "#42" }).click();
  await expect(page).toHaveURL(`${baseURL}web/tibuild/42?q=42&product=tidb`);
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open pipeline" })).toHaveAttribute("href", "https://tekton.example.com/run/42");
  await expect(page.getByText("v8.5.4", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "tidb.tar.gz", exact: true })).toHaveAttribute("href", "https://downloads.example.com/tidb.tar.gz");
  await expect(page.getByRole("link", { name: "SHA256" })).toHaveAttribute("href", "https://downloads.example.com/tidb.sha256");
  const syncImage = page.getByRole("link", { name: "[🧪] Sync image", exact: true });
  await expect(syncImage).toHaveAttribute("href", build.status.buildReport.images[0].syncURL);
  await expect(syncImage).toHaveAccessibleDescription("Sync image to cloud registry for testing");
  await expect(page.getByRole("link", { name: "Request customer download" })).toHaveAttribute("href", build.status.buildReport.binaries[0].approvalURL);
  await expect(page.getByRole("button", { name: "Rerun build" })).toBeVisible();
  await page.reload();
  await page.getByRole("link", { name: "Development builds" }).click();
  await expect(page).toHaveURL(`${baseURL}web/tibuild?q=42&product=tidb`);
  await expect(search).toHaveValue("42");
  await expect(page.getByRole("button", { name: "New build" })).toBeVisible();
});

test("clearing build filters also clears an unsubmitted search", async ({ page, baseURL }) => {
  await page.goto("web/tibuild?product=tidb");
  const search = page.getByRole("searchbox", { name: "Search builds" });
  await search.fill("not submitted");
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(page).toHaveURL(`${baseURL}web/tibuild`);
  await expect(search).toHaveValue("");
});

test("opens a shared detail URL and handles a missing build", async ({ page }) => {
  await page.goto("web/tibuild/42");
  await expect(page.getByText("ghcr.io/pingcap/tidb")).toBeVisible();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await page.goto("web/tibuild/404");
  await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
  if (process.env.PORTAL_URL) {
    expect((await page.goto("web/tibuild/invalid"))?.status()).toBe(404);
  } else {
    await page.goto("web/tibuild/invalid");
    await expect(page.getByRole("heading", { name: "Build not found" })).toBeVisible();
  }
});

test("can return from an empty page and keeps the search filter", async ({ page }) => {
  await page.goto("web/tibuild?q=many");
  await page.getByRole("button", { name: "Next" }).click();
  await expect(page).toHaveURL(/\?q=many&page=2$/);
  await expect(page.getByText("No builds found.")).toBeVisible();
  await page.getByRole("button", { name: "Previous" }).click();
  await expect(page).toHaveURL(/\?q=many$/);
});

test("shows the current account and filters by creator on the server", async ({ page, baseURL }) => {
  const mine = page.waitForRequest((request) => new URL(request.url()).searchParams.get("scope") === "mine");
  await page.goto("web/tibuild");
  await mine;
  await expect(page.getByRole("button", { name: "My builds" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "Account: Alex Lin" }).click();
  const account = page.getByRole("menu");
  await expect(account.getByRole("menuitem")).toHaveCount(1);
  await expect(account.getByText(build.meta.createdBy)).toBeVisible();
  const signOut = account.getByRole("menuitem", { name: "Sign out", exact: true });
  await expect(signOut).toBeVisible();
  await expect(signOut).toHaveAttribute("href", new URL("/web/logout", baseURL).pathname);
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
  const apiPrefix = new URL("/tibuild/api/v2/", baseURL).href;
  const requested = new Set<string>();
  page.on("request", (request) => {
    if (request.url().startsWith(apiPrefix)) requested.add(new URL(request.url()).pathname);
  });
  await page.goto("web/tibuild?q=outcomes");
  const summary = page.getByRole("region", { name: "Current page success rate" });
  await expect(summary.getByText("33.3%")).toBeVisible();
  await expect(summary.getByText("1 of 3 completed")).toBeVisible();
  await page.getByRole("button", { name: "Next" }).click();
  await expect(summary.getByText("No completed builds")).toBeVisible();
  await expect(summary.getByText("—", { exact: true })).toBeVisible();
  expect(Array.from(requested).sort()).toEqual(["builds/dev", "devbuilds/capabilities", "me"].map((path) => new URL(path, apiPrefix).pathname));
});


test("reveals page numbers as they load and reuses the current list API to sort", async ({ page }, testInfo) => {
  await page.goto("web/tibuild?q=outcomes");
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
  await page.goto("web/tibuild?q=outcomes&page=2");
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
  await page.goto("web/tibuild");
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

const approvedBuilder = `ghcr.io/pingcap-qe/ci/builder@sha256:${"a".repeat(64)}`;
const createCapabilities = {
  products: [{
    id: "tidb", label: "TiDB", editions: ["community", "enterprise", "enterprise-without-plugins", "nextgen", "failpoint"],
    editionLabels: {
      community: "Community", enterprise: "Enterprise", "enterprise-without-plugins": "Enterprise build without plugins",
      nextgen: "NextGen", failpoint: "Failpoint",
    },
    editionRepositories: { nextgen: ["pingcap-qe/tidb"] },
    platforms: ["linux", "linux/amd64"],
    defaultEdition: "community", defaultPlatform: "linux", defaultRepository: "pingcap/tidb",
    repositories: ["pingcap/tidb", "pingcap-qe/tidb"], pluginEditions: ["enterprise"],
    builderImages: [{ image: approvedBuilder, platforms: ["linux/amd64"] }],
  }, {
    id: "tiflash", label: "TiFlash", editions: ["community", "enterprise", "nextgen", "failpoint"],
    editionLabels: { community: "Community", enterprise: "Enterprise", nextgen: "NextGen", failpoint: "Failpoint" },
    platforms: ["linux", "darwin/arm64"], editionPlatforms: { enterprise: ["linux"], failpoint: ["linux"] },
    defaultEdition: "community", defaultPlatform: "linux",
  }],
  pipelineEngines: ["tekton"], defaultPipelineEngine: "tekton",
};

async function mockCreate(page: Page, respond: (route: Route) => Promise<void>) {
  await page.route("**/api/v2/devbuilds/capabilities", (route) => route.fulfill({ json: createCapabilities }));
  await page.route("**/api/v2/builds/dev", (route) => {
    if (route.request().method() === "POST") return respond(route);
    return route.fallback();
  });
  await page.goto("web/tibuild");
  await page.getByRole("button", { name: "New build" }).click();
  return page.getByRole("dialog", { name: "New development build" });
}

async function chooseTiDB(dialog: Locator) {
  await dialog.getByRole("combobox", { name: /Product/ }).fill("TiDB");
  await dialog.page().getByRole("option", { name: "TiDB", exact: true }).click();
}

for (const scenario of ["dev", "gsa", "hotfix"] as const) {
  test(`reruns a ${scenario} build using the original scenario and no request body`, async ({ page, baseURL }) => {
    test.skip(scenario === "gsa" && holdBuilds);
    const original = scenario === "gsa" ? gsaBuild : scenario === "dev" ? build : {
      ...build, spec: { ...build.spec, scenario, gitRef: "tag/v8.5.4", gitHash: undefined },
    };
    const details = scenario === "dev" ? "web/tibuild" : `web/tibuild/${scenario}`;
    const api = `**/tibuild/api/v2/builds/${scenario}`;
    const requests: unknown[] = [];
    await page.route(`${api}/${original.id}`, route => route.fulfill({ json: original }));
    await page.route(`${api}/${original.id}/rerun`, async route => {
      const request = route.request();
      const { origin, referer } = await request.allHeaders();
      requests.push([request.method(), request.postData(), origin, referer]);
      await route.fulfill({ json: { ...original, id: 71 } });
    });
    await page.route(`${api}/71`, route => route.fulfill({
      json: { ...original, id: 71, status: { status: "PENDING" } },
    }));

    await page.goto(`${details}/${original.id}?q=foo`);
    await page.getByRole("button", { name: "Rerun build" }).click();
    const dialog = page.getByRole("dialog", { name: /Rerun .* build/ });
    await expect(dialog.getByText(original.spec.gitRef, { exact: true })).toBeVisible();
    await expect(dialog.getByText(/overwrite official branch tags/)).toHaveCount(0);
    if (original.spec.gitHash) await expect(dialog.getByText(original.spec.gitHash)).toBeVisible();
    else await expect(dialog.getByText(/No commit was recorded/)).toBeVisible();
    expect(requests).toHaveLength(0);
    await dialog.getByRole("button", { name: "Confirm rerun" }).click();
    await expect(page).toHaveURL(`${baseURL}${details}/71?q=foo`);
    await expect(page.getByText("Queued", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Rerun build" })).toHaveCount(0);
    const origin = new URL(baseURL!).origin;
    expect(requests).toEqual([["POST", null, origin, origin + "/"]]);
  });
}

test("switching accounts before confirming a rerun blocks the POST", async ({ page }) => {
  let posts = 0;
  await page.route("**/api/v2/builds/dev/42/rerun", route => {
    posts++;
    return route.fulfill({ json: build });
  });
  await page.goto("web/tibuild/42");
  await page.getByRole("button", { name: "Rerun build" }).click();
  await page.route("**/tibuild/api/v2/me", route => route.fulfill({ json: { email: "other@example.org" } }));
  await page.getByRole("button", { name: "Confirm rerun" }).click();
  await expect(page.getByRole("button", { name: "Sign in again" })).toBeVisible();
  expect(posts).toBe(0);
});

const refreshBuild = {
  ...build, id: 57, spec: { ...build.spec, scenario: "refresh", githubRepo: "pingcap-qe/tidb" },
} satisfies components["schemas"]["DevBuild"];

test("creates a branch-only refresh build and reruns the original SHA after confirmation", async ({ page }) => {
  const requests: unknown[] = [];
  await page.route("**/api/v2/devbuilds/capabilities", route => route.fulfill({ json: createCapabilities }));
  await page.route("**/api/v2/builds/refresh?*", route => route.fulfill({ json: [refreshBuild] }));
  await page.route("**/api/v2/builds/refresh", route => {
    requests.push(route.request().postDataJSON());
    return route.fulfill({ json: refreshBuild });
  });
  await page.route("**/api/v2/builds/refresh/57", route => route.fulfill({ json: refreshBuild }));
  await page.route("**/api/v2/builds/refresh/57/rerun", route => {
    requests.push([route.request().method(), route.request().postData()]);
    return route.fulfill({ json: { ...refreshBuild, id: 58 } });
  });
  await page.route("**/api/v2/builds/refresh/58", route => route.fulfill({
    json: { ...refreshBuild, id: 58, status: { status: "PROCESSING" } },
  }));
  await page.goto("web/tibuild");
  await page.getByRole("link", { name: "Refresh Build" }).click();
  await expect(page.getByRole("link", { name: "#57" })).toBeVisible();
  await expect(page.getByRole("link", { name: "#42" })).toHaveCount(0);
  await page.getByRole("button", { name: "New build" }).click();
  const dialog = page.getByRole("dialog", { name: "New refresh build" });
  await chooseTiDB(dialog);
  await expect(dialog.getByText("linux/amd64", { exact: true })).toBeVisible();
  await expect(dialog.getByText("linux/arm64", { exact: true })).toBeVisible();
  await expect(dialog.getByText("Advanced options")).toHaveCount(0);
  await expect(dialog.getByRole("combobox", { name: "Ref type" })).toHaveCount(0);
  await dialog.getByRole("combobox", { name: /Platform/ }).click();
  await page.getByRole("option", { name: "Linux · amd64" }).click();
  await dialog.getByRole("combobox", { name: /GitHub repository/ }).click();
  await page.getByRole("option", { name: "pingcap-qe/tidb" }).click();
  await dialog.getByRole("textbox", { name: /Branch/ }).fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect(page).toHaveURL(/\/web\/tibuild\/refresh\/57$/);
  await expect(page.getByRole("region", { name: "Container images" })).toBeVisible();
  await page.getByRole("button", { name: "Rerun build" }).click();
  const confirm = page.getByRole("dialog", { name: /Rerun refresh build/ });
  await expect(confirm.getByText(build.spec.gitHash)).toBeVisible();
  await expect(confirm.getByText(/overwrite official branch tags/)).toBeVisible();
  expect(requests).toEqual([{ request: {
    product: "tidb", edition: "community", platform: "linux/amd64", gitRef: "branch/master", githubRepo: "pingcap-qe/tidb",
  } }]);
  await confirm.getByRole("button", { name: "Confirm rerun" }).click();
  await expect(page).toHaveURL(/\/web\/tibuild\/refresh\/58$/);
  await expect(page.getByText("Running", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Rerun build" })).toHaveCount(0);
  expect(requests[1]).toEqual(["POST", null]);
});

test("shows refresh write denials and the missing PipelineRun diagnostic", async ({ page }) => {
  const denied = { status: 403, json: { message: "Forbidden" } };
  await page.route("**/api/v2/builds/refresh", route => route.fulfill(denied));
  await page.route("**/api/v2/builds/refresh/57", route => route.fulfill({
    json: { ...refreshBuild, status: {
      status: "ERROR", errMsg: "No PipelineRun observed for linux/amd64. Check branch eligibility and Tekton trigger health.",
    } },
  }));
  await page.route("**/api/v2/builds/refresh/57/rerun", route => route.fulfill(denied));
  await page.goto("web/tibuild/refresh/new");
  const dialog = page.getByRole("dialog", { name: "New refresh build" });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", { name: /Branch/ }).fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect(dialog.getByText("You do not have permission to create a refresh build.")).toBeVisible();
  await page.goto("web/tibuild/refresh/57");
  await expect(page.getByText(/No PipelineRun observed/)).toBeVisible();
  await page.getByRole("button", { name: "Rerun build" }).click();
  await page.getByRole("button", { name: "Confirm rerun" }).click();
  await expect(page.getByText("You do not have permission to rerun this refresh build.")).toBeVisible();
});

test("refresh build details honor rerun permissions and hide artifacts on denial", async ({ page }) => {
  await page.route("**/api/v2/builds/refresh/57", route => route.fulfill({
    json: { ...refreshBuild, permissions: { canRerun: false } },
  }));
  await page.goto("web/tibuild/refresh/57");
  const images = page.getByRole("region", { name: "Container images" });
  await expect(images).toBeVisible();
  await expect(page.getByRole("button", { name: "Rerun build" })).toHaveCount(0);
  await page.route("**/api/v2/builds/refresh/57", route => route.fulfill({ status: 403 }));
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(page.getByText("You don’t have access to build data.")).toBeVisible();
  await expect(images).toHaveCount(0);
});

test("uses the hotfix endpoint and reports a denied write", async ({ page }) => {
  await page.route("**/api/v2/devbuilds/capabilities", (route) => route.fulfill({ json: createCapabilities }));
  await page.route("**/api/v2/builds/hotfix", (route) => route.request().method() === "POST"
    ? route.fulfill({ status: 403, json: {} })
    : route.fallback());
  await page.goto("web/tibuild/hotfix");
  await expect(page.getByRole("heading", { name: "Hotfix builds" })).toBeVisible();
  await page.getByRole("button", { name: "New build" }).click();
  const dialog = page.getByRole("dialog", { name: "New hotfix build" });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", { name: /Git ref/ }).fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect(dialog.getByText("You do not have permission to create a hotfix build.")).toBeVisible();
});

test("submits a GSA build from an advisory and rechecks that its PR is open", async ({ page }) => {
  test.skip(holdBuilds);
  const otherRepo = "pingcap/tidb-ghsa-dddd-eeee-ffff";
  const submitted: unknown[] = [];
  let denyCatalog = true;
  let pullOpen = true;
  await page.route("**/gsa-broker/api/v1/me", (route) => route.fulfill({ status: 403 }));
  await page.route("**/gsa/api/v1/upstreams/*/advisory-forks", (route) => denyCatalog ||
    !route.request().url().endsWith("/pingcap~tidb/advisory-forks")
    ? route.fulfill({ status: 403 })
    : route.fulfill({ json: { forks: [
      { repository: gsaBuild.spec.githubRepo, advisoryId: "GHSA-aaaa-bbbb-cccc", openPullRequestNumbers: pullOpen ? [7, 8] : [8] },
      { repository: otherRepo, advisoryId: "GHSA-dddd-eeee-ffff", openPullRequestNumbers: [15] },
      { repository: "pingcap/custom-fork", advisoryId: "GHSA-gggg-hhhh-iiii", openPullRequestNumbers: [2] },
      { repository: "pingcap/tidb-ghsa-jjjj-kkkk-llll", advisoryId: "GHSA-jjjj-kkkk-llll", openPullRequestNumbers: [] },
    ] } }));
  await page.route("**/api/v2/devbuilds/capabilities", (route) => route.fulfill({ json: createCapabilities }));
  await page.route("**/api/v2/builds/gsa", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    const body = route.request().postDataJSON();
    submitted.push(body);
    await route.fulfill({ status: 201, json: { ...gsaBuild, spec: { ...gsaBuild.spec, ...body.request } } });
  });

  await page.goto("web/tibuild/gsa");
  await page.getByRole("link", { name: "Browse GSA advisories" }).click();
  await expect(page).toHaveURL(/\/web\/gsa$/);
  await expect(page.getByText("You don’t have access to build data.")).toBeVisible();
  await expect(page.getByRole("button", { name: /Build PR/ })).toHaveCount(0);

  denyCatalog = false;
  await page.getByRole("button", { name: "Retry" }).click();
  const advisory = page.getByRole("group", { name: "GHSA-aaaa-bbbb-cccc" });
  const other = page.getByRole("group", { name: "GHSA-dddd-eeee-ffff" });
  await expect(advisory.getByText(gsaBuild.spec.githubRepo)).toBeVisible();
  await expect(page.getByRole("link", { name: "Controller snapshots" })).toHaveCount(0);
  await expect(advisory.getByRole("button", { name: "Build PR #8" })).toBeVisible();
  await expect(other.getByRole("button", { name: "Build PR #15" })).toBeVisible();
  await expect(advisory.getByRole("button", { name: "Build PR #15" })).toHaveCount(0);
  await expect(page.getByText("pingcap/custom-fork")).toHaveCount(0);
  await expect(page.getByText("pingcap/tidb-ghsa-jjjj-kkkk-llll")).toHaveCount(0);

  await advisory.getByRole("button", { name: "Build PR #7" }).click();
  const dialog = page.getByRole("dialog", { name: "New GSA build" });
  const create = dialog.getByRole("button", { name: "Create build", exact: true });
  await expect(dialog.getByText(gsaBuild.spec.githubRepo)).toBeVisible();
  await expect(dialog.getByText("#7", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("combobox", { name: /GSA repository|Pull request|Ref type/ })).toHaveCount(0);
  expect(submitted).toHaveLength(0);

  await chooseTiDB(dialog);
  await dialog.getByRole("combobox", { name: /Edition/ }).click();
  await expect(page.getByRole("option", { name: "NextGen" })).toHaveCount(0);
  await page.getByRole("option", { name: "Community" }).click();
  pullOpen = false;
  await create.click();
  await expect(dialog.getByText(/This pull request is no longer available/)).toBeVisible();
  expect(submitted).toHaveLength(0);
  pullOpen = true;
  await create.click();

  await expect(page).toHaveURL(/\/web\/tibuild\/gsa\/2042$/);
  await expect(page.getByText("Build request submitted.")).toBeVisible();
  await expect(page.getByRole("link", { name: "GSA builds" })).toHaveAttribute("href", "/web/tibuild/gsa");
  expect(submitted).toEqual([{ request: {
    product: "tidb", edition: "community", platform: "linux",
    githubRepo: gsaBuild.spec.githubRepo, gitRef: "pull/7",
  } }]);
});

test("validates dependent create inputs before submitting and opens the new build", async ({ page, baseURL }) => {
  const submitted: unknown[] = [];
  const dialog = await mockCreate(page, async (route) => {
    expect(new URL(route.request().url()).pathname).toBe(new URL("/tibuild/api/v2/builds/dev", baseURL).pathname);
    expect(route.request().headers()["x-tibuild-client"]).toBeUndefined();
    const body = route.request().postDataJSON();
    submitted.push(body);
    const created = { ...build, id: 1042, spec: { ...build.spec, ...body.request }, status: { status: "PENDING" } };
    await page.route("**/api/v2/builds/dev/1042", (detail) => detail.fulfill({ json: created }));
    await route.fulfill({ status: 201, json: created });
  });
  const create = dialog.getByRole("button", { name: "Create build", exact: true });
  const ref = dialog.getByRole("textbox", { name: /Git ref/ });
  await create.click();
  await expect(dialog.getByText("Choose a product.")).toBeVisible();
  await expect(ref).toHaveAttribute("aria-invalid", "true");
  await chooseTiDB(dialog);

  await dialog.getByRole("combobox", { name: "Ref type" }).click();
  await page.getByRole("option", { name: "Pull request" }).click();
  await ref.fill("0");
  await create.click();
  await expect(dialog.getByText("Enter a valid positive pull request number.")).toBeVisible();
  await ref.fill("11851");
  await dialog.getByRole("button", { name: "Advanced options" }).click();
  const repository = dialog.getByRole("combobox", { name: "GitHub repository" });
  await expect(repository).toHaveText("pingcap/tidb · Default");
  await repository.click();
  await page.getByRole("option", { name: "pingcap-qe/tidb" }).click();
  await expect(ref).toHaveValue("");
  await ref.fill("pull/11851");

  const version = dialog.getByRole("textbox", { name: /Requested version/ });
  await version.fill("a".repeat(129));
  await create.click();
  await expect(dialog.getByText("Use at most 128 characters with no control characters.")).toBeVisible();
  await expect(version).toBeFocused();
  expect(submitted).toHaveLength(0);
  await version.fill("  v8.5.0-test.1  ");
  await dialog.getByRole("combobox", { name: /Edition/ }).click();
  await expect(page.getByRole("option", { name: "NextGen", exact: true })).toBeEnabled();
  await page.getByRole("option", { name: "Enterprise", exact: true }).click();
  const plugin = dialog.getByRole("textbox", { name: /Enterprise plugin/ });
  await plugin.fill("pull/42");
  await create.click();
  await expect(plugin).toHaveAttribute("aria-invalid", "true");
  await plugin.fill("branch/master");

  const builder = dialog.getByRole("combobox", { name: "Builder image" });
  await expect(builder).toHaveText("Automatic (product default)");
  await builder.click();
  await expect(page.getByRole("option", { name: approvedBuilder })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await dialog.getByRole("combobox", { name: /Platform/ }).click();
  await page.getByRole("option", { name: "Linux · amd64", exact: true }).click();
  await builder.click();
  await page.getByRole("option", { name: approvedBuilder }).click();
  await create.click();

  await expect(page).toHaveURL(/\/web\/tibuild\/1042$/);
  await expect(page.getByRole("heading", { name: "Build #1042" })).toBeVisible();
  await expect(page.getByText("Build request submitted.")).toBeVisible();
  await expect(page.getByText("v8.5.0-test.1", { exact: true })).toBeVisible();
  expect(submitted).toEqual([{ request: {
    product: "tidb", edition: "enterprise", platform: "linux/amd64", gitRef: "pull/11851",
    githubRepo: "pingcap-qe/tidb", version: "v8.5.0-test.1", pluginGitRef: "branch/master", builderImg: approvedBuilder,
  } }]);
});

test("offers editions by product and switches to a supported platform", async ({ page }) => {
  const submitted: unknown[] = [];
  const dialog = await mockCreate(page, async (route) => {
    submitted.push(route.request().postDataJSON());
    await route.fulfill({ status: 201, json: build });
  });
  const edition = dialog.getByRole("combobox", { name: /Edition/ });
  const platform = dialog.getByRole("combobox", { name: /Platform/ });
  const product = dialog.getByRole("combobox", { name: /Product/ });
  const plugin = dialog.getByRole("textbox", { name: /Enterprise plugin/ });

  await product.fill("TiFlash");
  await page.getByRole("option", { name: "TiFlash", exact: true }).click();
  await platform.click();
  await page.getByRole("option", { name: "macOS · arm64", exact: true }).click();
  await edition.click();
  await expect(page.getByRole("option", { name: "Enterprise build without plugins", exact: true })).toHaveCount(0);
  await page.getByRole("option", { name: "Failpoint", exact: true }).click();
  await expect(platform).toHaveText("Linux · both architectures");
  await platform.click();
  await expect(page.getByRole("option", { name: "macOS · arm64", exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");

  await chooseTiDB(dialog);
  await expect(edition).toHaveText("Community");
  await dialog.getByRole("button", { name: "Advanced options" }).click();
  const repository = dialog.getByRole("combobox", { name: "GitHub repository" });
  const ref = dialog.getByRole("textbox", { name: "Git ref", exact: true });
  await repository.click();
  await page.getByRole("option", { name: "pingcap-qe/tidb", exact: true }).click();
  await ref.fill("nextgen-branch");
  await edition.click();
  await page.getByRole("option", { name: "NextGen", exact: true }).click();
  await expect(repository).toHaveText("pingcap-qe/tidb · Default");
  await expect(ref).toHaveValue("nextgen-branch");
  await edition.click();
  await page.getByRole("option", { name: "Enterprise", exact: true }).click();
  await expect(repository).toHaveText("pingcap/tidb · Default");
  await expect(ref).toHaveValue("");
  await plugin.fill("branch/master");
  await edition.click();
  await page.getByRole("option", { name: "Enterprise build without plugins", exact: true }).click();
  await expect(plugin).toHaveCount(0);
  await dialog.getByRole("textbox", { name: /Git ref/ }).fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect.poll(() => submitted).toEqual([{ request: {
    product: "tidb", edition: "enterprise-without-plugins", platform: "linux", gitRef: "branch/master",
  } }]);
});

test("retains input for a field error and blocks duplicate submissions on an uncertain response", async ({ page }) => {
  let submissions = 0;
  const dialog = await mockCreate(page, async (route) => {
    submissions++;
    await route.fulfill(submissions === 1
      ? { status: 400, json: { code: 400, field: "gitRef", message: "This branch does not exist." } }
      : { status: 502, body: "Bad Gateway" });
  });
  await chooseTiDB(dialog);
  const ref = dialog.getByRole("textbox", { name: /Git ref/ });
  const create = dialog.getByRole("button", { name: "Create build", exact: true });
  await ref.fill("missing-branch");
  await create.click();
  await expect(dialog.getByText("This branch does not exist.")).toBeVisible();
  await expect(ref).toHaveValue("missing-branch");
  await ref.fill("master");
  await create.click();
  await expect(dialog.getByText("The build may have been created.", { exact: false })).toBeVisible();
  await expect(dialog.getByRole("link", { name: "Check My builds" })).toBeVisible();
  await expect(create).toBeDisabled();
  await ref.press("Enter");
  expect(submissions).toBe(2);
});

test("shows a permission error when the Gateway rejects creation", async ({ page }) => {
  const dialog = await mockCreate(page, (route) => route.fulfill({ status: 403, body: "Forbidden" }));
  await chooseTiDB(dialog);
  const ref = dialog.getByRole("textbox", { name: /Git ref/ });
  const create = dialog.getByRole("button", { name: "Create build", exact: true });
  await ref.fill("master");
  await create.click();
  await expect(dialog.getByText("You do not have permission to create a development build.")).toBeVisible();
  await expect(ref).toHaveValue("master");
  await expect(create).toBeEnabled();
  await expect(page).toHaveURL(/\/web\/tibuild\/new$/);
});

test("returns a sign-in action when a create request redirects", async ({ page }) => {
  let posts = 0;
  const dialog = await mockCreate(page, (route) => { posts++; return route.fulfill({ status: 302, headers: { location: "./login" } }); });
  await chooseTiDB(dialog);
  const ref = dialog.getByRole("textbox", { name: /Git ref/ });
  await ref.fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect(page.getByRole("button", { name: "Sign in again" })).toBeVisible();
  expect(posts).toBe(1);
});

test("offline create is never queued across account changes", async ({page,context}) => {
  let posts = 0;
  const dialog = await mockCreate(page, route => { posts++; return route.fulfill({json:build}); });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", {name:/Git ref/}).fill("master");
  await context.setOffline(true);
  await dialog.getByRole("button", {name:"Create build", exact:true}).click();
  await expect(dialog.getByText("You are offline. No build request was sent.")).toBeVisible();
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"other@example.org"}}));
  await context.setOffline(false);
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(dialog).toBeHidden();
  expect(posts).toBe(0);
});

test("an account change before submit blocks the POST even without a tab switch", async ({page}) => {
  let posts = 0;
  const dialog = await mockCreate(page, route => { posts++; return route.fulfill({json:build}); });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", {name:/Git ref/}).fill("master");
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"other@example.org"}}));
  await dialog.getByRole("button", {name:"Create build", exact:true}).click();
  await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
  expect(posts).toBe(0);
});

test("a failed account check can be retried without sending the build", async ({page}) => {
  let posts = 0;
  const dialog = await mockCreate(page, route => { posts++; return route.fulfill({json:build}); });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", {name:/Git ref/}).fill("master");
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({status:503}));
  const submit = dialog.getByRole("button", {name:"Create build", exact:true});
  await submit.click();
  await expect(dialog.getByText(/Cannot verify your account. No build request was sent/)).toBeVisible();
  await expect(submit).toBeEnabled();
  expect(posts).toBe(0);
});

test("losing Portal access blocks a write even if TiBuild is still signed in", async ({page}) => {
  let posts = 0;
  const dialog = await mockCreate(page, route => { posts++; return route.fulfill({json:build}); });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", {name:/Git ref/}).fill("master");
  await page.route("**/web", r => r.fulfill({status:302, headers:{location:"/login"}}));
  await dialog.getByRole("button", {name:"Create build", exact:true}).click();
  await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
  expect(posts).toBe(0);
});

for (const endpoint of ["me", "devbuilds/capabilities"]) {
  test(`denied ${endpoint} can be retried inside the create drawer without submitting`, async ({ page }) => {
    let posts = 0;
    page.on("request", request => { if (request.method() === "POST") posts++; });
    let denied = true;
    await page.route(`**/tibuild/api/v2/${endpoint}`, route =>
      denied ? route.fulfill({ status: 403 }) : route.fallback());
    await page.goto("web/tibuild/new?q=42");
    const dialog = page.getByRole("dialog", { name: "New development build" });
    await expect(dialog.getByText("You don’t have access to build data.")).toBeVisible();
    const submit = dialog.getByRole("button", { name: "Create build", exact: true });
    await expect(submit).toBeDisabled();
    denied = false;
    await dialog.getByRole("button", { name: "Retry" }).click();
    await expect(submit).toBeEnabled();
    await chooseTiDB(dialog);
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect(page).toHaveURL(/\/web\/tibuild\?q=42$/);
    expect(posts).toBe(0);
  });
}

test("a denied detail refresh removes previously visible artifacts", async ({ page }) => {
  await page.goto("web/tibuild/42");
  const artifact = page.getByText("ghcr.io/pingcap/tidb", { exact: true });
  await expect(artifact).toBeVisible();
  await page.route("**/tibuild/api/v2/builds/dev/42", route => route.fulfill({ status: 403 }));
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByText("You don’t have access to build data.")).toBeVisible();
  await expect(artifact).toHaveCount(0);
});

test("a denied list refresh hides cached builds without reporting an empty page", async ({ page }) => {
  await page.goto("web/tibuild");
  const link = page.getByRole("link", { name: "#42" });
  await link.click();
  await expect(page.getByRole("heading", { name: "Build #42" })).toBeVisible();
  await page.route("**/tibuild/api/v2/builds/dev?*", route => route.fulfill({ status: 403 }));
  await page.getByRole("link", { name: "Development builds" }).click();
  await expect(page.getByText("You don’t have access to build data.")).toBeVisible();
  await expect(link).toHaveCount(0);
  await expect(page.getByText("No builds found.")).toHaveCount(0);
});

test("create sends its origin under the Portal referrer policy and identifies CSRF errors", async ({ page, baseURL }) => {
  const origins: Array<[string, string]> = [];
  const dialog = await mockCreate(page, async route => {
    const { origin, referer } = await route.request().allHeaders();
    origins.push([origin, referer]);
    await route.fulfill({ status: 403, contentType: "text/plain", body: "Invalid origin" });
  });
  await chooseTiDB(dialog);
  await dialog.getByRole("textbox", { name: /Git ref/ }).fill("master");
  await dialog.getByRole("button", { name: "Create build", exact: true }).click();
  await expect.poll(() => origins).toHaveLength(1);
  const origin = new URL(baseURL!).origin;
  expect(origins).toEqual([[origin, origin + "/"]]);
  await expect(dialog.getByText("The gateway rejected the request origin. Reload EE Portal before trying again.")).toBeVisible();
});
