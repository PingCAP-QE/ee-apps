import { expect, test } from "@playwright/test";

test("portal owns /web and the explicit TiBuild prefix survives refresh", async ({page}) => {
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await page.route("**/tibuild/api/v2/devbuilds**", r => r.fulfill(r.request().url().endsWith("/123") ? {status:404, json:{}} : {json:[]}));
  for (const url of ["/web", "/web/"]) {
    await page.goto(url);
    await expect(page.getByRole("link", {name:"EE Portal"})).toBeVisible();
    await expect(page.getByRole("heading", {name:"My builds"})).toBeVisible();
  }
  await page.goto("/web/tibuild/new");
  await expect(page.getByRole("dialog", {name:"New development build"})).toBeVisible();
  await page.goto("/web/tibuild/123");
  const request = page.waitForRequest("**/tibuild/api/v2/devbuilds/123");
  await page.reload();
  expect((await request).method()).toBe("GET");
});

test("static server only falls back for known pages", async ({request}) => {
  test.skip(!process.env.PORTAL_URL, "Nginx container");
  for (const path of ["/web", "/web/", "/web/tibuild", "/web/tibuild/123", "/web/tibuild/new"]) {
    const result = await request.get(path, {maxRedirects:0});
    expect(result.status(),path).toBe(200);
    expect(result.headers()["content-security-policy"]).toContain("script-src 'self'");
    expect(result.headers()["cache-control"]).toContain("no-cache");
    const probe = await request.head(path, {maxRedirects:0});
    expect(probe.status()).toBe(200);
    expect(probe.headers()["x-ee-portal"]).toBe("tibuild-v1");
  }
  for (const path of ["/web/assets/missing.js", "/web/api/test", "/ee", "/web/not-found", "/web/oauth2/callback", "/tibuild/api/v2/me"]) {
    expect((await request.get(path)).status(),path).toBe(404);
  }
  expect((await request.post("/web/tibuild")).status()).toBe(405);
});

test("a missing entry script offers a manual recovery without reload loops", async ({page}) => {
  test.skip(!process.env.PORTAL_URL, "Nginx container");
  await page.route("**/web/assets/index-*.js", route => route.fulfill({status:404}));
  await page.goto("/web/tibuild/123");
  await expect(page.getByRole("link", {name:"Reload EE Portal"})).toBeVisible();
  await expect(page).toHaveURL(/\/web\/tibuild\/123$/);
});
