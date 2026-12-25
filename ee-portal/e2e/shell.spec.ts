import { expect, test } from "@playwright/test";

test("portal owns /web and the explicit TiBuild prefix survives refresh", async ({page}) => {
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await page.route("**/tibuild/api/v2/builds/**", r => r.fulfill(r.request().url().endsWith("/123") ? {status:404, json:{}} : {json:[]}));
  for (const url of ["/web", "/web/"]) {
    await page.goto(url);
    await expect(page.getByRole("link", {name:"EE Portal"})).toBeVisible();
    await expect(page.getByRole("heading", {name:"My builds"})).toBeVisible();
  }
  await page.goto("/web/tibuild/new");
  await expect(page.getByRole("dialog", {name:"New development build"})).toBeVisible();
  await page.goto("/web/tibuild/123");
  const request = page.waitForRequest("**/tibuild/api/v2/builds/dev/123");
  await page.reload();
  expect((await request).method()).toBe("GET");
});

test("static server only falls back for known pages", async ({request}) => {
  test.skip(!process.env.PORTAL_URL, "Nginx container");
  for (const path of [
    "/web", "/web/", "/web/tibuild", "/web/tibuild/123", "/web/tibuild/new", "/web/tibuild/gsa", "/web/tibuild/gsa/123", "/web/tibuild/hotfix", "/web/tibuild/hotfix/new", "/web/tibuild/hotfix/123",
    "/web/tibuild/refresh", "/web/tibuild/refresh/new", "/web/tibuild/refresh/123",
    "/web/delivery/new", "/web/delivery/requests/test-id", "/web/delivery/pending",
    "/web/gsa", "/web/gsa/snapshots", "/web/gsa/policies", "/web/github/policies", "/web/github/permissions",
  ]) {
    const result = await request.get(path, {maxRedirects:0});
    expect(result.status(),path).toBe(200);
    expect(result.headers()["content-security-policy"]).toContain("script-src 'self'");
    expect(result.headers()["cache-control"]).toBe("no-store");
    expect((await request.head(path)).status()).toBe(200);
  }
  const html = await (await request.get("/web")).text();
  const assets = Array.from(html.matchAll(/(?:src|href)="(\/web\/assets\/[\w.-]+)"/g));
  expect(assets.length).toBeGreaterThan(0);
  for (const [,path] of assets) {
    const asset = await request.get(path, {maxRedirects:0});
    expect(asset.status(),path).toBe(200);
    expect(asset.headers()["cache-control"]).toContain("immutable");
    expect(asset.headers()["content-type"]).not.toContain("text/html");
  }
  for (const path of [
    "/web/assets/missing.js", "/web/api/test", "/web/not-found", "/web/oauth2/callback",
    "/ee", "/ee/api/tibuild/v2", "/web/registry.json", "/tibuild/web", "/tibuild/assets/index.js",
    "/dl/grants/requests/test-id", "/dl/grants/api/v1/me", "/tibuild/api/v2/me",
    "/github-broker/api/v1/me", "/gsa-broker/api/v1/me",
  ]) {
    expect((await request.get(path, {maxRedirects:0})).status(),path).toBe(404);
    expect((await request.head(path, {maxRedirects:0})).status(),path).toBe(404);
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

test("the shell returns a fresh document when old validators match", async ({request}) => {
  test.skip(!process.env.PORTAL_URL, "Nginx container");
  const initial = await request.get("/web");
  expect(initial.status()).toBe(200);
  const html = await initial.text();
  const conditionalHeaders = {
    "If-None-Match": initial.headers().etag ?? '"previous-portal-shell"',
    "If-Modified-Since": initial.headers()["last-modified"] ?? "Tue, 01 Jan 2030 00:00:00 GMT",
  };
  for (const path of ["/web", "/web/", "/web/tibuild/123"]) {
    for (const [name, value] of Object.entries(conditionalHeaders)) {
      const result = await request.get(path, {headers: {[name]: value}});
      expect(result.status(), `${path} ${name}`).toBe(200);
      expect(await result.text()).toBe(html);
      expect(result.headers()["cache-control"]).toBe("no-store");
      expect(result.headers().etag).toBeUndefined();
    }
  }

  const entry = html.match(/<script[^>]+src="(\/web\/assets\/[\w.-]+)"/);
  expect(entry).not.toBeNull();
  const asset = await request.get(entry![1]);
  const etag = asset.headers().etag;
  expect(etag).toBeTruthy();
  expect(asset.headers()["cache-control"]).toContain("immutable");
  const unchangedAsset = await request.get(entry![1], {headers:{"If-None-Match":etag}});
  expect(unchangedAsset.status()).toBe(304);
  expect(unchangedAsset.headers()["cache-control"]).toContain("immutable");

  const missingAsset = await request.get("/web/assets/missing.js");
  expect(missingAsset.status()).toBe(404);
  expect(missingAsset.headers()["cache-control"]).toBe("no-store");
});
