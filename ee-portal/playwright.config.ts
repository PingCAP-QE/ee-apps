import { defineConfig, devices } from "@playwright/test";

const baseURL = process.env.PORTAL_URL ?? "http://127.0.0.1:5183/";
export default defineConfig({
  testDir: "./e2e",
  webServer: process.env.PORTAL_URL ? undefined : {
    command: "npm run dev",
    url: new URL("/web/", baseURL).href,
  },
  use: { baseURL, trace: "retain-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], browserName: "chromium" } },
    { name: "mobile", use: { ...devices["iPhone 13"], browserName: "chromium" } },
  ],
});
