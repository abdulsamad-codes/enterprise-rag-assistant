/** Company sign-in in a real browser. The provider is another website, with https and its own page. */
import { expect, test, type Page } from "@playwright/test";

const COMPANY = process.env.COMPANY_ADDRESS;
// tests/test_page_in_browser.py starts the provider. Without it there is nothing to test.
test.skip(!COMPANY, "no company provider");
// Only the stand-in's certificate is unknown to Chrome. The service itself checks it.
test.use({ ignoreHTTPSErrors: true });

const button = (page: Page) => page.getByRole("link", { name: "Sign in with your organisation's account" });

async function signIn(page: Page, name: string) {
  await page.goto("/");
  await button(page).click();
  await page.waitForURL(`${COMPANY}/**`);
  await page.getByRole("link", { name }).click();
}

test("a student signs in, asks, reloads and signs out", async ({ page, baseURL }) => {
  await signIn(page, "ali");
  await expect(page.getByText("Role: student")).toBeVisible();
  // The ticket is gone from the address, so nobody can copy it.
  expect(page.url()).toBe(`${baseURL}/`);
  await expect(page.getByLabel("Password")).toHaveCount(0);

  await page.getByLabel("Ask about your documents").fill("How many library books may students borrow?");
  await page.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByRole("article")).toContainText("six library books");

  await page.reload();
  await expect(page.getByText("Role: student")).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(button(page)).toBeVisible();
  await page.reload();
  await expect(button(page)).toBeVisible();
});

for (const who of ["visitor", "cancel"]) {
  test(`${who}: a refused sign-in is explained, and the next one works`, async ({ page, baseURL }) => {
    await signIn(page, who);
    await expect(page.getByRole("alert")).toContainText("did not work");
    expect(page.url()).toBe(`${baseURL}/`);
    await button(page).click();
    await page.getByRole("link", { name: "hina" }).click();
    await expect(page.getByText("Role: registrar")).toBeVisible();
  });
}
