import { expect, test, type Page } from "@playwright/test";

const id = "a".repeat(32);
const sentinel = "local-preview-only";
async function fixture(page: Page, timing = {leaseSeconds:3600, renewBefore:600}) {
  const leaks: string[] = [];
  const digest = "a".repeat(64);
  const state = { incomplete:false, fixed:false, paused:false, single:false, denied:false };
  const grant = { rule:1, entry:1, caller:{namespace:"ci",serviceAccount:"runner"}, owner:"example", repositories:["demo"], maxPermissions:{contents:"read"} };
  page.on("request", req => {
    if (req.method() !== "GET" || req.url().includes(sentinel) || /\/v1\/(events|changes|simulations|token)\b/.test(new URL(req.url()).pathname)) leaks.push(req.method());
  });
  await page.route("**/api/v*/**", r => {
    const path = new URL(r.request().url()).pathname;
    if (state.denied && path.includes("-broker/")) return r.fulfill({status:403});
    if (path.endsWith("/me")) return r.fulfill({json:{email:"reader@example.test"}});
    const now = new Date().toISOString();
    if (path.includes("/github-broker/")) {
      const entries = state.single ? [grant] : [grant,{...grant,entry:2,repositories:["Zebra","alpha"]}];
      const report = {digest, target:digest, instance:"one",observedAt:now, attemptedAt:now,loadedAt:now};
      if (path.endsWith("/status")) return r.fulfill({json:{cluster:"gcp",expected:1,discovered:1,coverage:"consistent",observedAt:now,reports:[report]}});
      if (path.endsWith("/policies")) return r.fulfill({json:{digest,entries,total:entries.length}});
    }
    const meta = {capturedAt:now, incomplete:state.incomplete};
    const upstream = "example/demo";
    if (path.endsWith("/policies")) return r.fulfill({json:{...meta, policies:[{upstream,revision:"v1",...timing,fixed:0}]}});
    if (path.endsWith("/"+id)) return r.fulfill({json:{...meta,item:{id,upstream,advisory:"GHSA-aaaa-bbbb-cccc",paused:state.paused,
      source:state.fixed?"fixed":"discovery",status:state.paused?"paused":"active",observedAt:now}}});
    return r.fulfill({status:404});
  });
  const check = async () => {
    expect(leaks).toEqual([]);
    expect(await page.evaluate(() => JSON.stringify([localStorage,sessionStorage,location.href]))).not.toContain(sentinel);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(page.getByRole("button",{name:/submit|approve|publish|save/i})).toHaveCount(0);
  };
  return {state,check};
}

test("preview exact grants locally and protect the last entry",async({page})=>{
  test.skip(process.env.VITE_GITHUB_POLICY !== "true");
  const {state,check}=await fixture(page);
  await page.goto("/web/github/policies");
  const open = page.getByRole("button",{name:"Preview change"});
  await open.click();
  await page.getByLabel("Workload caller").fill("ci/runner");
  await page.getByLabel("Repository owner").fill("example");
  await page.getByLabel("Repository names").fill("*");
  await expect(page.getByText(/Use exact repository names/)).toBeVisible();
  await page.getByLabel("Repository names").fill(sentinel);
  await expect(page.getByText("example/"+sentinel)).toBeVisible();
  await expect(page.getByText(/GCP and Tencent Cloud/)).toBeVisible();
  await check();
  await page.getByRole("button",{name:"Replace"}).click();
  await page.getByLabel("Permission ceiling").fill("contents:write");
  await expect(page.getByText("contents:write")).toBeVisible();
  await page.getByRole("button",{name:"Revoke"}).click();
  await expect(page.getByText("Grant removed")).toBeVisible();
  await check();
  state.single=true;
  await page.reload();
  await open.click();
  await page.getByRole("button",{name:"Revoke"}).click();
  await expect(page.getByText(/last grant/)).toBeVisible();
  await check();
});

test("keep GSA revision and advisory previews scoped and ephemeral",async({page})=>{
  test.skip(process.env.VITE_GSA !== "true");
  const {state,check}=await fixture(page);
  await page.goto("/web/gsa/policies");
  const open=page.getByRole("button",{name:"Preview change"});
  await open.click();
  await page.getByLabel("New revision").fill(sentinel);
  await page.getByLabel("Lease seconds").fill("600");
  await expect(page.getByText(/shorter than the lease/)).toBeVisible();
  await page.getByLabel("Lease seconds").fill("2400");
  await expect(page.getByText(sentinel)).toBeVisible();
  await check();
  await page.getByRole("button",{name:"Discard preview"}).click();
  await open.click();
  await expect(page.getByLabel("New revision")).toHaveValue("");
  await page.goto("/web/gsa/"+id);
  await open.click();
  await expect(page.getByText("Pause discovery")).toBeVisible();
  state.paused=true;
  await page.reload();
  await open.click();
  await expect(page.getByText(/resume_generation/)).toBeVisible();
  await check();
  state.fixed=true;
  await page.reload();
  await expect(page.getByText("Fixed registration",{exact:true})).toBeVisible();
  await expect(open).toHaveCount(0);
  state.incomplete=true;
  await page.goto("/web/gsa/policies");
  await expect(page.getByText(/Incomplete snapshot/)).toBeVisible();
  await expect(open).toHaveCount(0);
  state.denied=true;
  await page.reload();
  await expect(page.getByText(/no access/)).toBeVisible();
  await expect(open).toHaveCount(0);
  await check();
});

test("discard draft on navigation and suppress previews when GitHub read access expires",async({page})=>{
  test.skip(process.env.VITE_GITHUB_POLICY !== "true");
  const {state,check}=await fixture(page);
  await page.goto("/web/github/policies");
  const open=page.getByRole("button",{name:"Preview change"});
  await open.click();
  await page.getByLabel("Workload caller").fill("ci/runner");
  await page.getByLabel("Repository owner").fill("example");
  await page.getByLabel("Repository names").fill("zebra, alpha");
  await expect(page.getByText(/grant already exists/)).toBeVisible();
  await page.getByLabel("Repository names").fill(sentinel);
  await page.getByLabel("Permission ceiling").fill("contents:read, contents:write");
  await expect(page.getByText(/distinct permission names/)).toBeVisible();
  await page.getByRole("link",{name:"Simulation"}).click();
  await page.getByRole("link",{name:"Grants",exact:true}).click();
  await open.click();
  await expect(page.getByLabel("Repository names")).toHaveValue("");
  state.denied=true;
  await page.reload();
  await expect(page.getByText("GitHub policy access denied")).toBeVisible();
  await expect(open).toHaveCount(0);
  await check();
});

test("preserve an existing long GSA lease but cap changed durations", async ({page}) => {
  test.skip(process.env.VITE_GSA !== "true");
  const {check} = await fixture(page, {leaseSeconds:604800, renewBefore:86400});
  await page.goto("/web/gsa/policies");
  const open = page.getByRole("button",{name:"Preview change"});
  await open.click();
  const lease = page.getByLabel("Lease seconds");
  const renew = page.getByLabel("Renewal window seconds");
  const revision = page.getByLabel("New revision");
  await revision.fill(sentinel);
  await expect(page.getByText(sentinel)).toBeVisible();
  await expect(page.getByText("Lease 604800s · Renew 86400s early", {exact:false})).toHaveCount(2);
  await renew.fill("172800");
  await expect(page.getByText(/Lease 604800s · Renew 172800s early/)).toBeVisible();
  await renew.fill("604800");
  await expect(page.getByText(/shorter than the lease/)).toBeVisible();
  await renew.fill("3600");
  for (const value of ["604801", "86401", "0", "6.048e5", "604800.0"]) {
    await lease.fill(value);
    await expect(page.getByText(/86400 seconds/).last()).toBeVisible();
    await expect(page.getByText(sentinel)).toHaveCount(0);
  }
  await lease.fill("86400");
  await expect(page.getByText(/Lease 86400s · Renew 3600s early/)).toBeVisible();
  await lease.fill("604800");
  await expect(page.getByText(sentinel)).toBeVisible();
  await page.getByRole("button",{name:"Discard preview"}).click();
  await open.click();
  await expect(lease).toHaveValue("604800");
  await expect(renew).toHaveValue("86400");
  await expect(revision).toHaveValue("");
  await check();
});
