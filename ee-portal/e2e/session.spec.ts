import { expect, test, type Page } from "@playwright/test";

const sessionApps = ["EE Portal", "TiBuild", process.env.VITE_DELIVERY_SHARED === "true" && "Delivery Approval",
  process.env.VITE_GSA === "true" && "GSA", process.env.VITE_GITHUB_POLICY === "true" && "GitHub policy"].filter(Boolean);
const logoutLabel = "Sign out of " + sessionApps.slice(0, -1).join(", ") + " and " + sessionApps[sessionApps.length-1];
const sharedDelivery = process.env.VITE_DELIVERY === "true" && process.env.VITE_DELIVERY_SHARED === "true";

async function mockDeliveryAccount(page: Page, email: string) {
  await page.route("**/dl/grants/api/v1/me", r =>
    r.fulfill({json: {email, approver: false, defaultTTLSeconds: 3600, maxTTLSeconds: 7200}}));
  await page.route("**/dl/grants/api/v1/requests", r => r.fulfill({json: []}));
}

test("the verified account keeps its display name across modules and a reload", async ({page}) => {
  test.skip(!sharedDelivery || process.env.VITE_GSA !== "true" || process.env.VITE_GITHUB_POLICY !== "true",
    "requires shared Delivery, GSA and GitHub");
  const email = "pilot@example.org";
  const name = "Portal Reviewer";
  const meta = {capturedAt: new Date().toISOString(), incomplete: false};
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json: {email, name}}));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json: []}));
  await mockDeliveryAccount(page, email);
  await page.route("**/gsa-broker/api/v1/me", r => r.fulfill({json: {email}}));
  await page.route("**/gsa-broker/api/v1/advisories**", r => r.fulfill({json: {...meta, total: 0, items: []}}));
  await page.route("**/gsa-broker/api/v1/policies", r => r.fulfill({json: {...meta, policies: []}}));
  await page.route("**/github-broker/api/v1/me", r => r.fulfill({json: {email}}));
  await page.route("**/github-broker/api/v1/policies?**", r => r.fulfill({json: {total: 0, entries: [], digest: "a".repeat(64)}}));
  await page.route("**/github-broker/api/v1/status", r => r.fulfill({json: {
    cluster: "gcp", expected: 0, discovered: 0, coverage: "unavailable", observedAt: meta.capturedAt, reports: [],
  }}));

  const navigation = page.getByRole("navigation", {name: "Main navigation"});
  const account = page.getByRole("button", {name: "Account: " + name, exact: true});
  await page.goto("/web/tibuild");
  await expect(account.locator(".account-avatar")).toHaveText("PR");
  await navigation.getByRole("link", {name: "Delivery"}).click();
  await expect(page.getByRole("heading", {name: "My requests"})).toBeVisible();
  await expect(account.locator(".account-avatar")).toHaveText("PR");
  await page.reload();
  await expect(page.getByRole("heading", {name: "My requests"})).toBeVisible();
  await expect(account.locator(".account-avatar")).toHaveText("PR");

  await navigation.getByRole("link", {name: "GSA"}).click();
  const holdGsaBuilds = process.env.VITE_HOLD_GSA_BUILDS === "true";
  if (!holdGsaBuilds) {
    await page.getByRole("link", {name: "Controller snapshots"}).click();
  }
  await expect(page).toHaveURL(holdGsaBuilds ? /\/web\/gsa$/ : /\/web\/gsa\/snapshots$/);
  await expect(account.locator(".account-avatar")).toHaveText("PR");
  await navigation.getByRole("link", {name: "GitHub"}).click();
  await expect(page.getByRole("heading", {name: "GitHub policy"})).toBeVisible();
  await expect(account.locator(".account-avatar")).toHaveText("PR");
  await account.click();
  await expect(page.getByRole("menu").getByText(email, {exact: true})).toBeVisible();
});

const accountEmail = "pilot@example.org";
for (const { description, response } of [
  { description: "a different account", response: {json: {email: "other@example.org", name: "Other Account"}} },
  { description: "an expired session", response: {status: 401} },
  { description: "an account without a name", response: {json: {email: accountEmail}} },
  { description: "a malformed response", response: {contentType: "text/html", body: "<html></html>"} },
  { description: "a network error", response: undefined },
]) {
  test(`shared Delivery keeps its verified email after ${description} from TiBuild`, async ({page}) => {
    test.skip(!sharedDelivery, "requires shared Delivery");
    await mockDeliveryAccount(page, accountEmail);
    await page.route("**/tibuild/api/v2/me", r => response ? r.fulfill(response) : r.abort());

    await Promise.all([
      page.waitForRequest("**/tibuild/api/v2/me", {timeout: 5_000}),
      page.goto("/web/delivery/requests"),
    ]);
    await expect(page.getByText("No requests to show.")).toBeVisible();
    await expect(page.getByRole("button", {name: "Account: " + accountEmail, exact: true})).toBeVisible();
    await expect(page.getByText("Other Account", {exact: true})).toHaveCount(0);
    await expect(page.getByRole("button", {name: "Sign in again"})).toHaveCount(0);
  });
}

test("concurrent expired requests show one prompt without a redirect loop", async ({page}) => {
  await page.route("**/tibuild/api/v2/**", r => r.fulfill({status:401}));
  await page.goto("/web/tibuild/42");
  await expect(page.getByRole("button", {name:"Sign in again"})).toHaveCount(1);
  await expect(page).toHaveURL(/\/web\/tibuild\/42$/);
});

test("session changes remove old cached builds across tabs", async ({context, page}) => {
  await context.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await context.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json:[]}));
  await page.goto("/web/");
  await expect(page.getByText("No builds yet")).toBeVisible();
  const other = await context.newPage();
  await other.goto("/web/");
  await other.route("**/web/logout", r => r.fulfill({body:"signed out"}));
  await other.getByRole("button", {name:/Account:/}).click();
  await other.getByRole("menuitem", {name:"Sign out", exact:true}).click();
  await page.bringToFront();
  await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
  await expect(page.getByText("No builds yet")).toHaveCount(0);
});

test("switching tabs does not discard an unfinished build for the same user", async ({page}) => {
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json:[]}));
  await page.goto("/web/tibuild/new");
  const input = page.getByRole("textbox", {name:/Git ref/});
  await input.fill("release-9");
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByRole("progressbar", {name:"Checking account"})).toHaveCount(0);
  await expect(input).toHaveValue("release-9");
});

test("connects an independent TiBuild session and returns to the original deep link", async ({context, page}) => {
  let connected = false;
  const legacyRequests: string[] = [];
  context.on("request", request => {
    if (new URL(request.url()).pathname === "/tibuild/web") legacyRequests.push(request.url());
  });
  await context.route("**/tibuild/api/v2/me", r => {
    if (r.request().isNavigationRequest() && r.request().method() === "GET") connected = true;
    return r.fulfill(connected
      ? {json:{email:"pilot@example.org"}} : {status:302, headers:{location:"/login"}});
  });
  await context.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json:[]}));
  await page.goto("/web/tibuild?q=branch");
  const link = page.getByRole("link", {name:"Sign in to TiBuild"});
  await expect(link).toHaveAttribute("href", "/tibuild/api/v2/me");
  const pending = context.waitForEvent("page");
  await link.click();
  const tab = await pending;
  await tab.waitForLoadState();
  await expect(tab).toHaveURL(/\/tibuild\/api\/v2\/me$/);
  await tab.close();
  await page.bringToFront();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.getByRole("button", {name:/Account:/})).toBeVisible();
  await expect(page).toHaveURL(/\/web\/tibuild\?q=branch$/);
  expect(legacyRequests).toEqual([]);
  await page.getByRole("button", {name:/Account:/}).click();
  await expect(page.getByRole("menuitem", {name:"Sign out", exact:true})).toHaveAttribute("href", "/web/logout");
});

test("account outages conceal stale content, allow logout and recover without losing the draft", async ({page}) => {
  let unavailable = false;
  await page.route("**/tibuild/api/v2/me", r => r.fulfill(unavailable ? {status:503} : {json:{email:"pilot@example.org"}}));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json:[]}));
  await page.goto("/web/tibuild/new");
  const input = page.getByRole("textbox", {name:/Git ref/});
  await input.fill("release-9");
  unavailable = true;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByRole("link", {name:logoutLabel})).toBeVisible();
  await expect(input).toBeHidden();
  unavailable = false;
  await page.getByRole("button", {name:"Retry account"}).click();
  await expect(input).toHaveValue("release-9");
});

test("a different account clears the previous draft on return", async ({page}) => {
  let email = "first@example.org";
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email}}));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill({json:[]}));
  await page.goto("/web/tibuild/new");
  const input = page.getByRole("textbox", {name:/Git ref/});
  await input.fill("private-ref");
  email = "second@example.org";
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(input).toBeHidden();
  await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
});
