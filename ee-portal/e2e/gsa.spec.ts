import { expect, test, type Page } from "@playwright/test";

const enabled = process.env.VITE_GSA === "true";
const holdBuilds = process.env.VITE_HOLD_GSA_BUILDS === "true";
const snapshotList = holdBuilds ? "/web/gsa" : "/web/gsa/snapshots";
const email = "reader@example.test";
const id = "a".repeat(32);
const key = "b".repeat(32);
const meta = { capturedAt: new Date().toISOString(), incomplete: false };
const operation = {
  id: key, state: "access_ready", cleanupPending: true, reason: "access_unavailable",
  leaseUntil: "2030-12-24T00:00:00Z", verifiedAt: "2020-01-01T00:00:00Z", revision: "r3",
};
const item = {
  id, advisory: "GHSA-aaaa-bbbb-cccc", upstream: "example/repo", source: "discovery",
  status: "access_unavailable", paused: true, operation, fork: "private/test",
  observedAt: meta.capturedAt, pulls: [{number: 47, state: "open"}],
};
const base = "/gsa-broker/api/v1";
async function setup(page: Page) {
  const calls: string[] = [];
  const options = { denied: false, failure: 0, discovery: true, incomplete: false, expired: false, mismatch: false,
    entries: [item], total: 1, calls };
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({ json: { email } }));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill({ json: [] }));
  await page.route("**" + base + "/**", route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.slice(base.length);
    calls.push(req.method() + " " + path + url.search);
    if (options.denied) return route.fulfill({ status: 403, body: "PRIVATE" });
    if (path === "/me") return route.fulfill({ json: {email} });
    if (options.failure) return route.fulfill({ status: options.failure, body: "PRIVATE" });
    if (path === "/policies") return route.fulfill({json: {...meta, capturedAt: options.mismatch ? "2020-01-01T00:00:00Z" : meta.capturedAt, policies: [{
      notAfter: options.expired ? "2020-01-01T00:00:00Z" : undefined,
      upstream: item.upstream, fixed: 0, ...(options.discovery ? {revision:"r3", leaseSeconds:3600, renewBefore:600} : {}),
    }]}});
    if (path === "/advisories") return route.fulfill({ json: {
      ...meta, incomplete: options.incomplete, total: options.total, items: options.entries,
    }});
    if (path === "/advisories/" + id) return route.fulfill({ json: { ...meta, item } });
    if (path === "/operations/" + key) return route.fulfill({ json: { ...meta, operation } });
    return route.fulfill({status:404});
  });
  return options;
}
test.describe("GSA", () => {
  test.skip(!enabled, "pilot build only");
  test("read-only list, deep link, progress and policies", async ({page}) => {
    const o = await setup(page);
    await page.goto(snapshotList);
    await page.getByRole("link", {name:item.advisory}).click();
    await expect(page).toHaveURL(/\/web\/gsa\/[a-f0-9]{32}$/);
    await page.reload();
    for (const label of ["Paused", "Cleanup pending", "Verification stale", "Automatic lease", "PR #47", "Access unavailable"]) {
      await expect(page.getByText(label, {exact:true}).first()).toBeVisible();
    }
    expect(o.calls).toContain("GET /operations/" + key);
    await expect(page.getByText("private/test")).toBeVisible();
    await page.getByRole("link", {name:"Policies"}).click();
    await expect(page.getByText("r3", {exact:true})).toBeVisible();
    expect(o.calls.every(call => call.startsWith("GET "))).toBe(true);
    expect(o.calls.join(" ")).not.toContain("GHSA-");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
  test("distinguish empty, disabled and partial snapshots", async ({page}) => {
    const o = await setup(page);
    o.entries = []; o.total = 0;
    await page.goto(snapshotList);
    await expect(page.getByText("No advisories in your scope.")).toBeVisible();
    o.expired = true;
    await page.reload();
    await expect(page.getByText("Discovery policy expired.")).toBeVisible();
    o.expired = false;
    o.mismatch = true;
    await page.reload();
    await expect(page.getByText(/could not load/i)).toBeVisible();
    o.mismatch = false;
    o.discovery = false;
    await page.reload();
    await expect(page.getByText("Discovery is disabled.")).toBeVisible();
    o.incomplete = true;
    await page.reload();
    await expect(page.getByText(/incomplete snapshot/i)).toBeVisible();
    await expect(page.getByText("No advisories in your scope.")).toHaveCount(0);
  });
  test("waiting stages and scoped pagination", async ({page}) => {
    const o = await setup(page);
    o.entries = ["waiting_fork","waiting_pr"].map((status,i) => ({...item, status, paused:false,
      id: String(i).repeat(32), advisory:"Example "+i, operation: {...operation,cleanupPending:false}}));
    o.total = 26;
    await page.goto(snapshotList);
    await expect(page.getByText("Waiting for fork")).toBeVisible();
    await expect(page.getByText("Waiting for PR")).toBeVisible();
    await page.getByRole("button", {name:"Next"}).click();
    await expect.poll(() => o.calls.some(x => x.includes("page=2"))).toBe(true);
  });
  test("returns from advisory detail to the originating snapshot page after reload", async ({page}) => {
    const o = await setup(page);
    o.total = 26;
    await page.goto(snapshotList);
    await page.getByRole("button", {name:"Next"}).click();
    await expect(page.getByText("Page 2 · 26 total")).toBeVisible();
    await page.getByRole("link", {name:item.advisory}).click();
    await expect(page.getByRole("heading", {name:"Operation progress"})).toBeVisible();
    await page.reload();
    await page.getByRole("link", {name:"Advisories", exact:true}).click();
    await expect(page.getByText("Page 2 · 26 total")).toBeVisible();
  });
  test("direct denial and unexpected upstream errors stay private", async ({page}) => {
    const o = await setup(page);
    o.denied = true;
    await page.goto("/web/gsa/" + id);
    await expect(page.getByText(/no access/i)).toBeVisible();
    expect(o.calls.every(call => call === "GET /me")).toBe(true);
    o.denied = false; o.failure = 503;
    await page.reload();
    await expect(page.getByText(/could not load/i)).toBeVisible();
    await expect(page.getByText("PRIVATE")).toHaveCount(0);
    o.failure = 401;
    await page.reload();
    await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
  });
  test("hide data when a restored tab loses scope", async ({page}) => {
    const o = await setup(page);
    await page.goto("/web/");
    await page.getByRole("link", { name: "GSA", exact: true }).click();
    if (!holdBuilds) await page.getByRole("link", { name: "Controller snapshots" }).click();
    await page.getByRole("link", { name: item.advisory }).click();
    await expect(page.getByText("private/test")).toBeVisible();
    o.denied = true;
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(page.getByText("private/test")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Sign in again" })).toBeVisible();
    await expect(page.getByRole("link", {name:"TiBuild",exact:true})).toHaveCount(0);
    await expect(page.getByRole("button",{name:/Account:/})).toHaveCount(0);
  });
});

test("GSA pilot navigation, logout and deep link boundaries", async ({page,request}) => {
  test.skip(!enabled, "pilot build only");
  const state = await setup(page);
  await page.goto("/web/");
  await page.getByRole("link", {name:"GSA",exact:true}).click();
  await expect(page.getByRole("heading",{name:"GSA advisories"})).toBeVisible();
  await page.getByRole("button", {name:/Account:/}).click();
  await expect(page.getByRole("menuitem",{name:"Sign out",exact:true})).toHaveAttribute("href","/web/logout");
  state.denied = true;
  await page.goto("/web/");
  await expect(page.getByRole("heading", {name:"My builds"})).toBeVisible();
  await expect(page.getByRole("link", {name:"GSA",exact:true})).toHaveCount(holdBuilds ? 0 : 1);
  if (process.env.PORTAL_URL) {
    for (const path of ["/web/gsa/not-an-id","/web/gsa/token/new","/gsa-broker/api/v1/me"]) {
      expect((await request.get(path)).status()).toBe(404);
    }
  }
});

test("GSA fixed deadline and renewal backoff use separate labels", async ({page}) => {
  test.skip(!enabled, "pilot build only");
  await setup(page);
  for (const fixed of [true, false]) {
    const progress = fixed
      ? {id:key, state:"revoked", fixedUntil:operation.leaseUntil, cleanupPending:false}
      : {...operation, retryAt:"2030-12-20T10:00:00Z",cleanupPending:false};
    await page.route("**"+base+"/advisories/"+id, r => r.fulfill({json:{
      ...meta, item:{...item, paused:false, source:fixed?"fixed":"discovery",
        status:fixed?"revoked":"backoff", operation:progress},
    }}));
    await page.route("**"+base+"/operations/"+key, r => r.fulfill({json:{...meta,operation:progress}}));
    await page.goto("/web/gsa/"+id);
    await expect(page.getByText(fixed?"Fixed deadline":"Retry after")).toBeVisible();
    await expect(page.getByText(fixed?"Automatic lease":"Fixed deadline")).toHaveCount(0);
  }
});
