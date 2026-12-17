import { expect, test } from "@playwright/test";

test("concurrent expired requests show one prompt without a redirect loop", async ({page}) => {
  await page.route("**/tibuild/api/v2/**", r => r.fulfill({status:401}));
  await page.goto("/web/tibuild/42");
  await expect(page.getByRole("button", {name:"Sign in again"})).toHaveCount(1);
  await expect(page).toHaveURL(/\/web\/tibuild\/42$/);
});

test("session changes remove old cached builds across tabs", async ({context, page}) => {
  await context.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await context.route("**/tibuild/api/v2/devbuilds**", r => r.fulfill({json:[]}));
  await page.goto("/web/");
  await expect(page.getByText("No builds yet")).toBeVisible();
  const other = await context.newPage();
  await other.goto("/web/");
  await other.route("**/web/logout", r => r.fulfill({body:"signed out"}));
  await other.getByRole("button", {name:/Account:/}).click();
  await other.getByRole("menuitem", {name:"Sign out"}).click();
  await page.bringToFront();
  await expect(page.getByRole("button", {name:"Sign in again"})).toBeVisible();
  await expect(page.getByText("No builds yet")).toHaveCount(0);
});

test("switching tabs does not discard an unfinished build for the same user", async ({page}) => {
  await page.route("**/tibuild/api/v2/me", r => r.fulfill({json:{email:"pilot@example.org"}}));
  await page.route("**/tibuild/api/v2/devbuilds**", r => r.fulfill({json:[]}));
  await page.goto("/web/tibuild/new");
  const input = page.getByRole("textbox", {name:/Git ref/});
  await input.fill("release-9");
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByRole("progressbar", {name:"Checking account"})).toHaveCount(0);
  await expect(input).toHaveValue("release-9");
});
