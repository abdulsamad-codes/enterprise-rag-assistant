import { defineConfig, devices } from "@playwright/test";

// Started by tests/test_page_in_browser.py, which runs the real service and gives its address.
const chrome = { channel: "chrome" } as const; // The installed one, so nothing is downloaded.

export default defineConfig({
  testDir: "browser",
  outputDir: process.env.BROWSER_OUTPUT,
  forbidOnly: true,
  workers: 1, // Two browsers beside the service used up the memory of a small laptop.
  timeout: 30_000,
  expect: { timeout: 10_000 },
  reporter: "line",
  use: { baseURL: process.env.PAGE_ADDRESS, screenshot: "only-on-failure" },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], ...chrome } },
    { name: "phone", use: { ...devices["Pixel 7"], ...chrome } },
  ],
});
