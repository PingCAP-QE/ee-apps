import { posix } from "node:path";
import { defineConfig, devices } from "@playwright/test";

const mountPath = posix.join("/", process.env.TIBUILD_WEB_BASE_PATH || "tibuild", "/");
const baseURL = `http://127.0.0.1:5173${mountPath}`;

export default defineConfig({
  testDir: "./e2e",
  webServer: {
    command: "npm run dev",
    url: `${baseURL}web`,
    reuseExistingServer: !process.env.CI,
  },
  use: { baseURL, trace: "retain-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], browserName: "chromium" } },
    { name: "mobile", use: { ...devices["iPhone 13"], browserName: "chromium" } },
  ],
});
