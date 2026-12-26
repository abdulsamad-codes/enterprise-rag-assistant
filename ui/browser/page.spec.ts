/** The finished page in a real browser, with the real service and invented documents behind it. */
import { expect, test as base, type Page } from "@playwright/test";
import axe from "axe-core";

const PASSWORD = process.env.PAGE_PASSWORD!;
const LIBRARY = "How many library books may students borrow?";
const SECRET = "silver heron";

/** Each test also proves that the browser had nothing to complain about and stayed at home. */
const test = base.extend({
  context: async ({ context, baseURL }, use) => {
    const problems: string[] = [];
    context.on("weberror", (error) => problems.push(error.error().message));
    context.on("console", (line) => {
      // Chrome also writes a line for each 401. The tests cause those on purpose.
      if (line.type() === "error" && !line.text().includes("status of 401")) problems.push(line.text());
    });
    context.on("request", (request) => {
      if (new URL(request.url()).origin !== baseURL) problems.push(`left the service: ${request.url()}`);
    });
    context.on("requestfailed", (request) => problems.push(`${request.url()}: ${request.failure()?.errorText}`));
    await use(context);
    expect(problems).toEqual([]);
  },
});

const box = (page: Page) => page.getByLabel("Ask about your documents");

async function signIn(page: Page, name = "sana") {
  await page.goto("/");
  await page.getByLabel("Name").fill(name);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(box(page)).toBeVisible();
}

async function ask(page: Page, question: string) {
  await box(page).fill(question);
  await page.getByRole("button", { name: "Ask", exact: true }).click();
}

async function hasNoFault(page: Page) {
  await page.evaluate(axe.source);
  const found = await page.evaluate(async () => {
    const { violations } = await (window as unknown as { axe: typeof axe }).axe.run();
    return violations.map((v) => `${v.id}: ${v.nodes[0].html}`);
  });
  expect(found).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "scrolls sideways").toBe(true);
}

test("the whole way with the keyboard alone: sign in, ask, read the source, sign out", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByLabel("Name")).toBeVisible();
  await hasNoFault(page);
  /** Press Tab until the wanted thing has the focus, as a person without a mouse does. */
  const reach = async (name: string) => {
    for (let i = 0; i < 12; i++) {
      await page.keyboard.press("Tab");
      const here = await page.evaluate(() => {
        const e = document.activeElement as HTMLInputElement;
        return e.getAttribute("aria-label") ?? e.labels?.[0]?.textContent ?? e.textContent ?? "";
      });
      if (here.startsWith(name)) return;
    }
    throw new Error(`the keyboard never reached "${name}"`);
  };
  await reach("Name");
  await page.keyboard.type("sana");
  await reach("Password");
  await page.keyboard.type(PASSWORD);
  await page.keyboard.press("Enter");
  await expect(box(page)).toBeVisible();
  await hasNoFault(page);

  await box(page).focus();
  await page.keyboard.type("When are tuition instalments due?");
  await page.keyboard.press("Enter");
  const answer = page.getByRole("article");
  await expect(answer).toContainText("15 March");
  await expect(answer).toContainText("Written by AI");
  const source = page.getByRole("list", { name: "Sources" }).getByRole("listitem");
  await expect(source).toHaveCount(1);
  await expect(source).toContainText("Page 2");
  await expect(source).toContainText("Tuition instalments are due on 15 March.");
  await hasNoFault(page);

  // Back from the box to the button above it.
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByRole("button", { name: /^Show the whole passage/ })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: /^Show less/ })).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(page.getByRole("button", { name: "Sign out" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
});

test("a reload keeps the person signed in, and no script can read the sign-in", async ({ page, context }) => {
  await signIn(page);
  await page.reload();
  await expect(page.getByText("Role: student")).toBeVisible();
  const [cookie] = await context.cookies();
  expect(cookie).toMatchObject({ httpOnly: true, secure: true, sameSite: "Strict" });
  const readable = await page.evaluate(() => [document.cookie, JSON.stringify(localStorage), JSON.stringify(sessionStorage)]);
  expect(readable).toEqual(["", "{}", "{}"]);
});

test("a hidden page is neither shown nor sent to the browser", async ({ page }) => {
  await signIn(page);
  const reply = page.waitForResponse("**/ask");
  await ask(page, "What is the waiver committee phrase?");
  expect(await (await reply).text()).not.toContain(SECRET);
  await expect(page.getByRole("article")).toBeVisible();
  await expect(page.locator("body")).not.toContainText(SECRET);
});

test("the person who may read it gets the same page", async ({ page }) => {
  await signIn(page, "rabia");
  await ask(page, "What is the waiver committee phrase?");
  await expect(page.getByRole("article")).toContainText(SECRET);
});

test("nothing found is said in plain words, without a source", async ({ page }) => {
  await signIn(page);
  await ask(page, "Is there any nonsense about the office?");
  await expect(page.getByRole("article")).toContainText("I could not find this in the documents you can access.");
  await expect(page.getByRole("list", { name: "Sources" })).toHaveCount(0);
});

test("a wrong password is refused, and the next try works", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Name").fill("lodhi");
  await page.getByLabel("Password").fill("not the right password");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toHaveText("The name or password is wrong.");
  await hasNoFault(page);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText("Role: lecturer")).toBeVisible();
});

test("signing out in one tab ends the other one, and the question waits", async ({ page, context }) => {
  await signIn(page);
  const other = await context.newPage();
  await other.goto("/");
  await other.getByRole("button", { name: "Sign out" }).click();
  await expect(other.getByRole("heading", { name: "Sign in" })).toBeVisible();

  await ask(page, LIBRARY);
  await expect(page.getByRole("alert")).toHaveText("Your session has ended. Please sign in again.");
  await page.getByLabel("Name").fill("sana");
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(box(page)).toHaveValue(LIBRARY);
});

test("after signing out, the back button shows no answer", async ({ page }) => {
  await signIn(page);
  await ask(page, LIBRARY);
  await expect(page.getByRole("article")).toContainText("six library books");
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await page.goto("about:blank");
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("six library books");
});
