import { expect, test, type Page } from "@playwright/test";

const shared = process.env.VITE_DELIVERY_SHARED === "true";
const email = "owner@example.com";
const file = { repository: "registry.example.com/team/pd", tag: "master", filename: "pd.tar.gz" };
const request = {
  id: "aa01",
  requester: email,
  status: "pending",
  deliveryStatus: "pending",
  purpose: "customer-delivery",
  createdAt: "2026-12-20T12:00:00Z",
  expiresAt: "2026-12-24T12:00:00Z",
  ttlSeconds: 3600,
  canRevoke: true,
  canDecide: false,
  files: [file],
  note: "sample",
};
const api = "/dl/grants/api/v1";
async function setup(page: Page, approver = false) {
  await page.route("**/tibuild/api/v2/me", (r) => r.fulfill({ json: { email } }));
  await page.route("**/tibuild/api/v2/builds/**", (r) => r.fulfill({ json: [] }));
  await page.route("**" + api + "/**", (r) => {
    const path = new URL(r.request().url()).pathname.slice(api.length);
    if (path === "/me")
      return r.fulfill({ json: { email, approver, defaultTTLSeconds: 3600, maxTTLSeconds: 7200 } });
    if (r.request().headers()["x-approval-account"] !== email) return r.fulfill({ status: 403 });
    if (path === "/csrf") return r.fulfill({ json: { token: "test-csrf" } });
    if (path === "/requests/aa01") return r.fulfill({ json: request });
    if (path === "/pending" || path === "/requests") return r.fulfill({ json: [request] });
    return r.fulfill({ status: 404 });
  });
}

test.describe("Delivery", () => {
  test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");
  test("retries an unavailable build without treating it as an empty artifact list", async ({ page }) => {
    await setup(page);
    let failure: "unavailable" | "network" | undefined = "unavailable";
    let networkFailures = 0;
    await page.route("**/tibuild/api/v2/builds/dev/42", (r) => {
      if (failure === "unavailable") return r.fulfill({ status: 503, json: {} });
      if (failure === "network") {
        networkFailures += 1;
        return r.abort();
      }
      return r.fulfill({ json: {
        id: 42,
        status: { status: "SUCCESS", buildReport: { binaries: [{
          approvalURL: "/web/delivery/new",
          ociFile: { repo: file.repository, tag: file.tag, file: file.filename },
        }] } },
      } });
    });
    await page.goto("/web/delivery/new?buildId=42");
    const retry = page.getByRole("button", { name: "Retry" });
    await expect(page.getByText("Could not load files from this build.")).toBeVisible();
    failure = "network";
    await retry.click();
    await expect.poll(() => networkFailures).toBeGreaterThan(0);
    await expect(page.getByText("Could not load files from this build.")).toBeVisible();
    await expect(retry).toBeEnabled();
    failure = undefined;
    await retry.click();
    await expect(page.getByRole("checkbox", { name: /pd.tar.gz/ })).toBeVisible();
  });

  test("build artifacts are selected explicitly and only sent once", async ({ page }) => {
    await setup(page);
    const writes: unknown[] = [];
    await page.route("**/tibuild/api/v2/builds/dev/42", (r) =>
      r.fulfill({
        json: {
          id: 42,
          meta: { createdBy: email },
          spec: { gitRef: "branch/master", product: "pd" },
          status: {
            status: "SUCCESS",
            buildReport: {
              binaries: [
                {
                  approvalURL: "/web/delivery/new?repository=registry.example.com%2Fteam%2Fpd&tag=master&file=pd.tar.gz",
                  ociFile: { repo: file.repository, tag: file.tag, file: file.filename },
                },
                { url: "https://example.com/no-reference" },
              ],
            },
          },
        },
      }),
    );
    await page.route("**" + api + "/requests", async (r) => {
      if (r.request().method() !== "POST") return r.fallback();
      const headers = await r.request().allHeaders();
      writes.push([
        headers["x-csrf-token"],
        headers["x-approval-account"],
        !!headers["idempotency-key"],
        r.request().postDataJSON(),
      ]);
      await r.fulfill({ status: 201, json: { id: "aa01" } });
    });
    await page.goto("/web/tibuild/42");
    await page.getByRole("link", { name: "Request delivery" }).click();
    await expect(page).toHaveURL(/\/web\/delivery\/new\?buildId=42$/);
    await expect(page.getByRole("checkbox")).toHaveCount(1);
    await expect(page.getByRole("link", { name: "Open original form" })).toHaveCount(0);
    await page.getByRole("checkbox", { name: /pd.tar.gz/ }).check();
    await page.getByLabel("Note").fill("sample");
    await page.getByRole("button", { name: "Submit request" }).click();
    await expect(page).toHaveURL(/requests\/aa01$/);
    expect(writes).toEqual([
      [
        "test-csrf",
        email,
        true,
        { purpose: "customer-delivery", files: [file], ttlSeconds: 3600, note: "sample" },
      ],
    ]);
    await expect(page.getByRole("button", { name: "Approve", exact: true })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Revoke", exact: true })).toBeVisible();
    await expect(page.getByText(/^1 hour · Expires/)).toBeVisible();
  });

  test("lifetime choices honor the configured limits and submit exact seconds", async ({ page }) => {
    await setup(page);
    await page.route("**" + api + "/me", (r) =>
      r.fulfill({ json: { email, approver: false, defaultTTLSeconds: 1837, maxTTLSeconds: 7201 } }),
    );
    await page.route("**" + api + "/requests", (r) =>
      r.fulfill({ status: 201, json: { id: "aa01" } }),
    );
    await page.route("**" + api + "/requests/aa01", (r) =>
      r.fulfill({ json: { ...request, ttlSeconds: 7201 } }),
    );
    await page.goto("/web/delivery/new");
    await page.getByRole("textbox", { name: "Files" }).fill("registry.example.com/team/pd master pd.tar.gz");
    const lifetime = page.getByRole("combobox", { name: "Lifetime" });
    await expect(lifetime).toHaveText("30 minutes 37 seconds (default)");
    await expect(page.getByText("Maximum 2 hours 1 second")).toBeVisible();
    await lifetime.click();
    await expect(page.getByRole("option", { name: "2 hours", exact: true })).toBeVisible();
    await expect(page.getByRole("option", { name: "4 hours", exact: true })).toHaveCount(0);
    await page.getByRole("option", { name: "Custom duration" }).click();
    const custom = page.getByRole("textbox", { name: "Custom lifetime" });
    const submit = page.getByRole("button", { name: "Submit request" });
    await expect(submit).toBeDisabled();
    await custom.fill("1.5h");
    await expect(submit).toBeDisabled();
    await custom.fill("2h 2s");
    await expect(page.getByText("Enter a duration of at most 2 hours 1 second.")).toBeVisible();
    await expect(submit).toBeDisabled();
    await custom.fill("2h 1s");
    const write = page.waitForRequest((r) => r.method() === "POST" && new URL(r.url()).pathname === api + "/requests");
    await submit.click();
    expect((await write).postDataJSON().ttlSeconds).toBe(7201);
    await expect(page.getByText(/^2 hours 1 second · Expires/)).toBeVisible();
  });

  test("a competing decision refreshes the detail without replay", async ({ page }) => {
    await setup(page, true);
    let sent = 0;
    await page.route("**" + api + "/requests/aa01", (r) =>
      r.fulfill({
        json: {
          ...request,
          requester: "other@example.com",
          status: sent ? "approved" : "pending",
          deliveryStatus: sent ? "failed" : "pending",
          canDecide: !sent,
        },
      }),
    );
    await page.route("**" + api + "/requests/aa01/approve", (r) => {
      sent++;
      return r.fulfill({ status: 409, json: {} });
    });
    await page.goto("/web/delivery/pending");
    await page.getByRole("link", { name: /pd.tar.gz/ }).click();
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await page.getByRole("button", { name: "Confirm approval" }).click();
    await expect(page.getByText(/changed.*latest/i)).toBeVisible();
    await expect(page.getByText("Failed", { exact: true })).toBeVisible();
    expect(sent).toBe(1);
  });

  test("mismatched accounts and independent login keep approval data hidden", async ({ page }) => {
    test.skip(shared, "independent login only");
    await setup(page);
    let reads = 0;
    page.on("request", (r) => {
      if (r.url().includes(api + "/requests")) reads++;
    });
    await page.route("**" + api + "/me", (r) => r.fulfill({ json: { email: "another@example.com" } }));
    await page.goto("/web/delivery/requests");
    await expect(
      page.getByText(shared ? /Check your Delivery Approval account/ : /different account/i),
    ).toBeVisible();
    await page.route("**" + api + "/me", (r) => r.fulfill({ status: 302, headers: { location: "/login" } }));
    await page.reload();
    await expect(page.getByRole("link", { name: "Sign in to Delivery Approval" })).toHaveAttribute(
      "href",
      "/dl/grants/login",
    );
    expect(reads).toBe(0);
  });

  for (const list of ["requests", "pending"]) {
    test(`continues the ${list} queue and retries a failed next page`, async ({ page }) => {
      await setup(page, true);
      let fail = true;
      await page.route("**" + api + "/" + list + "*", (r) => {
        const cursor = new URL(r.request().url()).searchParams.get("cursor");
        if (cursor === null) return r.fulfill({ json: [request], headers: { "X-Next-Cursor": "page-two" } });
        expect(cursor).toBe("page-two");
        return fail ? r.fulfill({ status: 503, json: {} }) : r.fulfill({ json: [{
          ...request, id: "aa02", files: [{ ...file, filename: "tikv.tar.gz" }],
        }] });
      });
      await page.goto("/web/delivery/" + list);
      const first = page.getByRole("link", { name: /pd.tar.gz/ });
      await expect(first).toBeVisible();
      await page.getByRole("button", { name: "Load more requests" }).click();
      await expect(page.getByText("Could not load more requests.")).toBeVisible();
      await expect(first).toBeVisible();
      fail = false;
      await page.getByRole("button", { name: "Retry loading more requests" }).click();
      await expect(page.getByRole("link", { name: /tikv.tar.gz/ })).toBeVisible();
      await expect(first).toBeVisible();
      await expect(page.getByRole("button", { name: "Load more requests" })).toHaveCount(0);
    });
  }
});

test.describe("Delivery safeguards", () => {
  test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");

  test("restoring a tab preserves the draft only for the same account", async ({ page }) => {
    await setup(page);
    await page.goto("/web/delivery/new");
    const note = page.getByLabel("Note");
    await note.fill("unsent");
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(note).toHaveValue("unsent");
    await page.route("**" + api + "/me", (r) => r.fulfill({ json: { email: "different@example.com" } }));
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await expect(
      page.getByText(shared ? /Check your Delivery Approval account/ : /different account/i),
    ).toBeVisible();
    await expect(note).toHaveCount(0);
  });

  test("an uncertain write cannot be submitted again", async ({ page }) => {
    await setup(page);
    let writes = 0;
    await page.route("**" + api + "/requests", (r) => {
      writes++;
      return r.fulfill({ status: 503 });
    });
    await page.goto("/web/delivery/new");
    await page.getByRole("textbox", { name: "Files" }).fill("registry.example.com/team/pd master pd.tar.gz");
    const submit = page.getByRole("button", { name: "Submit request" });
    await submit.click();
    await expect(page.getByText(/Submission could not be confirmed/)).toBeVisible();
    await expect(submit).toBeDisabled();
    expect(writes).toBe(1);
  });

  for (const action of ["reject", "revoke"] as const) {
    test(action + " is explicit and bound to the observed state", async ({ page }) => {
      await setup(page, true);
      const submitted: unknown[] = [];
      await page.route("**" + api + "/requests/aa01", (r) =>
        r.fulfill({
          json: {
            ...request,
            requester: "other@example.com",
            status: action === "reject" ? "pending" : "approved",
            canDecide: action === "reject",
          },
        }),
      );
      await page.route("**" + api + "/requests/aa01/" + action, (r) => {
        submitted.push(r.request().postDataJSON());
        return r.fulfill({ json: { id: "aa01" } });
      });
      await page.goto("/web/delivery/requests/aa01");
      await page.getByRole("button", { name: new RegExp("^" + action + "$", "i") }).click();
      if (action === "reject") await page.getByLabel("Decision note").fill("wrong version");
      expect(submitted).toHaveLength(0);
      await page.getByRole("button", { name: /Confirm/ }).click();
      await expect(page.getByText("Decision recorded.")).toBeVisible();
      expect(submitted).toEqual([
        action === "reject"
          ? { expectedStatus: "pending", note: "wrong version" }
          : { expectedStatus: "approved" },
      ]);
    });
  }
});

test("the default build has no Delivery entry or API access", async ({ page }) => {
  test.skip(process.env.VITE_DELIVERY === "true", "default release only");
  await setup(page);
  const calls: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes(api)) calls.push(r.url());
  });
  await page.goto("/web/");
  await expect(page.getByText("No builds yet")).toBeVisible();
  await expect(page.getByRole("link", { name: "Delivery", exact: true })).toHaveCount(0);
  await page.goto("/web/delivery/new");
  await expect(page.getByText("Page not found")).toBeVisible();
  expect(calls).toEqual([]);
});

test("revocation requires a new confirmation if approval changes", async ({ page }) => {
  test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");
  await setup(page);
  await page.goto("/web/delivery/requests/aa01");
  await page.getByRole("button", { name: "Revoke" }).click();
  const confirm = page.getByRole("button", { name: "Confirm revocation" });
  await expect(confirm).toBeVisible();
  await page.route("**" + api + "/requests/aa01", (r) => r.fulfill({ json: { ...request, status: "approved" } }));
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByText("Approved", { exact: true })).toBeVisible();
  await expect(confirm).toHaveCount(0);
});

for (const kind of ["create", "approve"]) {
  test("offline " + kind + " cannot be queued until reconnection", async ({ page, context }) => {
    test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");
    await setup(page, true);
    let posts = 0;
    page.on("request", (r) => {
      if (r.method() === "POST") posts++;
    });
    if (kind === "create") {
      await page.goto("/web/delivery/new");
      await page.getByRole("textbox", { name: "Files" }).fill("r t f");
    } else {
      await page.route("**" + api + "/requests/aa01", (r) =>
        r.fulfill({ json: { ...request, canDecide: true, requester: "other@example.com" } }),
      );
      await page.goto("/web/delivery/requests/aa01");
      await page.getByRole("button", { name: "Approve", exact: true }).click();
    }
    await context.setOffline(true);
    await page.getByRole("button", { name: kind === "create" ? "Submit request" : "Confirm approval" }).click();
    await expect(page.getByText(/You are offline/)).toBeVisible();
    await page.getByRole("link", { name: "My requests" }).first().click();
    await context.setOffline(false);
    await expect(page.getByRole("heading", { name: "My requests" })).toBeVisible();
    expect(posts).toBe(0);
  });
}

for (const lost of ["delivery", "workspace"]) {
  test("preflight hides data if " + lost + " identity changes", async ({ page }) => {
    test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");
    test.skip(shared && lost === "workspace", "one shared identity");
    await setup(page);
    await page.goto("/web/delivery/new");
    await page.getByRole("textbox", { name: "Files" }).fill("r t f");
    await page.route(lost === "delivery" ? "**" + api + "/me" : "**/tibuild/api/v2/me", (r) =>
      r.fulfill({ json: { email: "changed@example.com" } }),
    );
    await page.getByRole("button", { name: "Submit request" }).click();
    await expect(page.getByRole("textbox", { name: "Files" })).toHaveCount(0);
    await expect(
      page.getByText(
        shared
          ? /Check your Delivery Approval account/
          : lost === "delivery"
            ? /different account/i
            : /Connect your TiBuild account/,
      ),
    ).toBeVisible();
  });
}

test("revoked approvals distinguish unconfirmed link cleanup", async ({ page }) => {
  test.skip(process.env.VITE_DELIVERY !== "true", "opt-in release");
  await setup(page);
  await page.route("**" + api + "/requests/aa01", (r) =>
    r.fulfill({
      json: { ...request, status: "revoked", deliveryStatus: "delivered", canRevoke: false, cleanupPending: true },
    }),
  );
  await page.goto("/web/delivery/requests/aa01");
  await expect(page.getByText(/Links may still work/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Revoke" })).toHaveCount(0);
});

test.describe("historical delivery links", () => {
  test.skip(process.env.VITE_DELIVERY !== "true", "preview only");
  test("prefills a reviewable draft without accepting action, account or TTL", async ({ page }) => {
    await setup(page);
    const writes: string[] = [];
    page.on("request", (r) => {
      if (r.method() === "POST") writes.push(r.url());
    });
    await page.goto(
      "/web/delivery/new?repository=r.example.org%2Fpd&tag=v1&file=a.tar.gz&file=b&files=b%2Cc%0Ad&note=Check+%26+confirm&ttl=1&approve=true&email=other",
    );
    await expect(page.getByRole("textbox", { name: "Files" })).toHaveValue(
      ["a.tar.gz", "b", "c", "d"].map((n) => "r.example.org/pd v1 " + n).join("\n"),
    );
    await expect(page.getByLabel("Note")).toHaveValue("Check & confirm");
    await expect(page.getByRole("combobox", { name: "Lifetime" })).toHaveText("1 hour (default)");
    await expect(page.getByText(/Requested by owner@example.com/)).toBeVisible();
    expect(writes).toEqual([]);
  });
  test("rejects ambiguous, unsafe and oversized prefill without partial targets", async ({ page }) => {
    await setup(page);
    for (const invalid of [
      "../key",
      "a&tag=v2",
      "a&buildId=42",
      "x%20y",
      "a%0A..",
      "a&file=" + Array.from({ length: 30 }, (_, i) => i).join(","),
    ]) {
      await page.goto("/web/delivery/new?repository=r.example.org/pd&tag=v1&file=" + invalid);
      await expect(page.getByText(/Invalid delivery link/)).toBeVisible();
      await expect(page.getByRole("button", { name: "Submit request" })).toHaveCount(0);
    }
  });
  test("unavailable artifact types cannot open the file form", async ({ page }) => {
    await setup(page);
    const fileQuery = "repository=r.example.org%2Fpd&tag=v1&file=pd.tar.gz";
    await page.goto("/web/delivery/new?artifact=file&" + fileQuery);
    await expect(page.getByRole("textbox", { name: "Files" })).toHaveValue("r.example.org/pd v1 pd.tar.gz");
    for (const artifact of ["image", "other", "file&artifact=image"]) {
      await page.goto("/web/delivery/new?artifact=" + artifact + "&" + fileQuery);
      await expect(page.getByText(/unavailable artifact type/)).toBeVisible();
      await expect(page.getByRole("button", { name: "Submit request" })).toHaveCount(0);
    }
  });
  test("a shared-session card opens and approves with TiBuild unavailable", async ({ page }) => {
    test.skip(process.env.VITE_DELIVERY_SHARED !== "true", "after E7 only");
    await setup(page, true);
    const tibuildRequests: string[] = [];
    let posts = 0;
    await page.route("**/tibuild/api/v2/**", (r) => {
      const req = r.request();
      tibuildRequests.push(req.method() + " " + new URL(req.url()).pathname);
      return r.fulfill({ status: 503 });
    });
    await page.route("**" + api + "/requests/aa01", (r) =>
      r.fulfill({
        json: {
          ...request,
          requester: "different@example.com",
          canDecide: !posts,
          status: posts ? "approved" : "pending",
        },
      }),
    );
    await page.route("**" + api + "/requests/aa01/approve", (r) => {
      posts++;
      return r.fulfill({ json: { id: "aa01" } });
    });
    await page.goto("/web/delivery/requests/aa01");
    await expect(page.getByRole("button", { name: "Approve", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Account: " + email, exact: true })).toBeVisible();
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await page.getByRole("button", { name: "Confirm approval" }).click();
    await expect(page.getByText("Approved", { exact: true })).toBeVisible();
    expect(posts).toBe(1);
    expect(tibuildRequests).toEqual(["GET /tibuild/api/v2/me"]);
  });
});

test("expired shared login keeps the approval link and offers one reauthentication", async ({ page }) => {
  test.skip(!shared, "shared login only");
  await setup(page);
  await page.route("**" + api + "/me", (r) => r.fulfill({ status: 401 }));
  await page.goto("/web/delivery/requests/aa01");
  await expect(page.getByRole("button", { name: "Sign in again" })).toHaveCount(1);
  await expect(page.getByRole("link", { name: "Sign in to Delivery Approval" })).toHaveCount(0);
  await expect(page).toHaveURL(/\/delivery\/requests\/aa01$/);
});
