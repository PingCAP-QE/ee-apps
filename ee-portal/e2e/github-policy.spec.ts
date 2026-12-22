import { expect, test, type Page } from "@playwright/test";

const pilot = process.env.VITE_GITHUB_POLICY === "true";
const digest = "a".repeat(64);
const caller = { namespace: "ci", serviceAccount: "runner" };
const grant = {rule: 1, entry: 1, caller, owner:"example", repositories:["repo-[a-z]?*", "other"], maxPermissions:{contents:"read"}};
const base = "/github-broker/api/v1/";
async function mock(page: Page) {
  const now = new Date().toISOString();
  const report = {observedAt:now, loadedAt:now, attemptedAt:now, failure:"", digest, target:digest, instance:"one"};
  const o = { denied:false, phase:200, over:false, posts:[] as unknown[], calls:[] as string[], reports:[report, {...report, instance:"two"}] };
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.test"}}));
  await page.route("**/v1/token**", r => {o.calls.push("issuance"); return r.abort();});
  await page.route("**"+base+"**", r => {
    const req = r.request();
    const url = new URL(req.url());
    const path = url.pathname.slice(base.length);
    o.calls.push(path+url.search);
    if (o.denied) return r.fulfill({status:403, body:"SECRET"});
    if (path === "me") return r.fulfill({json:{email:"pilot@example.test"}});
    if (path === "policies") return r.fulfill({json:{total:2,digest,entries:[grant,{...grant,rule:2,caller:{...caller,namespace:"other"},repositories:["bar"]}]}});
    if (path === "status") return r.fulfill({json:{cluster:"gcp",expected:2,discovered:2,coverage:"consistent",observedAt:now,reports:o.reports}});
    if (path === "simulations" && req.method() === "POST") {
      o.posts.push(req.postDataJSON());
      if (o.phase !== 200) return r.fulfill({status:o.phase,body:"SECRET"});
      if (o.over) return r.fulfill({json:{allowed:false,reason:"permission",gsaCandidate:false,digest,permissions:{contents:"write"}}});
      return r.fulfill({json:{allowed:true,reason:"matched",gsaCandidate:true,digest,match:grant,permissions:{contents:"read"}}});
    }
    return r.fulfill({status:404});
  });
  return o;
}
test("GitHub policy is hidden without a read grant", async ({page}) => {
  const o = await mock(page);
  o.denied = true;
  await page.goto("/web/github/policies");
  await expect(page.getByText(pilot ? "GitHub policy access denied" : "Page not found")).toBeVisible();
  await expect(page.getByRole("link",{name:"GitHub",exact:true})).toHaveCount(0);
  expect(o.calls.every(p => p === "me")).toBeTruthy();
  if (!pilot) expect(o.calls).toEqual([]);
});
test.describe("GitHub policy", () => {
  test.skip(!pilot, "requires the policy pilot");
  test("local reverse lookup, separate simulation and no issuance", async ({page}) => {
    const o = await mock(page);
    await page.goto("/web/github/policies");
    await expect(page.getByText("Tencent Cloud · Not connected")).toBeVisible();
    await expect(page.getByText("Observed replicas agree")).toBeVisible();
    await expect(page.getByText("other/runner",{exact:true})).toBeVisible();
    await page.getByLabel("Filter by caller").fill("ci/runner");
    await expect(page.getByText("other/runner",{exact:true})).toHaveCount(0);
    await page.getByLabel("Filter by caller").clear();
    await page.getByLabel("Filter by repository").fill("example/repo-abc");
    await expect(page.getByText("ci/runner",{exact:true})).toBeVisible();
    await expect(page.getByText("other/runner",{exact:true})).toHaveCount(0);
    expect(o.posts).toHaveLength(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.getByRole("link",{name:"Simulation"}).click();
    await page.getByLabel("Caller", {exact:true}).fill("ci/runner");
    await page.getByLabel("Target repository").fill("example/repo-abc");
    const simulate = page.getByRole("button",{name:"Run simulation"});
    o.phase = 403;
    await simulate.click();
    await expect(page.getByText("Simulation access denied")).toBeVisible();
    o.phase = 200;
    await simulate.click();
    await expect(page.getByText("App policy allows this request")).toBeVisible();
    await expect(page.getByText(/GSA requires runtime checks/)).toBeVisible();
    expect(o.posts[1]).toMatchObject({caller,repo:"example/repo-abc",permissions:{contents:"read"},digest});
    o.over = true;
    await page.getByLabel("Permissions",{exact:true}).fill("contents:write");
    await expect(page.getByText("App policy allows this request")).toHaveCount(0);
    await simulate.click();
    await expect(page.getByText(/requested write · ceiling read · exceeds ceiling/)).toBeVisible();
    await expect(page.getByText(/not eligible for GSA delegation/)).toBeVisible();
    await page.getByLabel("Additional repositories").fill("other,repo-xyz");
    await simulate.click();
    await expect(page.getByText("Missing explicit grant: repo-xyz",{exact:true})).toBeVisible();
    o.phase = 409;
    await simulate.click();
    await expect(page.getByText(/Snapshot changed/)).toBeVisible();
    await expect(page.getByText("App policy allows this request")).toHaveCount(0);
    expect(o.calls.join(" ")+page.url()).not.toMatch(/issuance|repo-abc|runner/);
    expect(await page.locator("body").innerText()).not.toContain("SECRET");
    expect(await page.evaluate(() => JSON.stringify([localStorage,sessionStorage]))).not.toContain("repo-abc");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
  test("incomplete, stale and inconsistent reports override optimistic coverage", async ({page}) => {
    const o = await mock(page);
    const all = [...o.reports];
    for (const [reports, expected] of [
      [all.slice(0,1),"Partial coverage"],
      [[all[0], {...all[1], observedAt:"2000-01-01T00:00:00Z"}],"Stale report"],
      [[all[0], {...all[1], target:"different"}],"Digest mismatch"],
      [[all[0], {...all[1], failure:"invalid"}],"Load failed"],
    ] as const) {
      o.reports = [...reports];
      await page.goto("/web/github/policies");
      await expect(page.getByText(expected,{exact:true})).toBeVisible();
      await expect(page.getByText("Observed replicas agree")).toHaveCount(0);
    }
    o.denied = true;
    await page.reload();
    await expect(page.getByText("GitHub policy access denied")).toBeVisible();
    await expect(page.getByText("ci/runner")).toHaveCount(0);
  });
});
