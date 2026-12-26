/** Signing in and out on the chat page (docs/11-chat-page-design.md, sections 3, 4 and 7). */
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import axe from "axe-core";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../src/App";
import { inMinutes, NOT_SIGNED_IN, signedIn, startService } from "./service";

const NAME = () => screen.findByLabelText("Name");
const PASSWORD = () => screen.findByLabelText("Password");
const SIGN_IN = { name: "Sign in" };
const COMPANY = { name: "Sign in with your organisation's account" };

beforeEach(() => window.history.replaceState(null, "", "/"));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// Strict mode starts everything twice, which shows work that must happen only once.
const open = (address = "/") => {
  window.history.replaceState(null, "", address);
  return render(<StrictMode><App /></StrictMode>);
};

async function fillIn(name = "alice", password = "secret") {
  const user = userEvent.setup();
  if (name) await user.type(await NAME(), name);
  if (password) await user.type(await PASSWORD(), password);
  await user.click(await screen.findByRole("button", SIGN_IN));
  return user;
}

// --- What the sign-in screen offers ---

test.each([
  [true, true], [true, false], [false, true],
])("it offers only the ways that are switched on: password %s, company %s", async (password, company) => {
  startService({ "GET /auth/ways": { status: 200, body: { password, company } } });
  open();
  await screen.findByRole("heading", { name: "Sign in" });
  expect(screen.queryByLabelText("Password") !== null).toBe(password);
  expect(screen.queryByRole("link", COMPANY) !== null).toBe(company);
});

test("it says so when no way to sign in is switched on", async () => {
  startService({ "GET /auth/ways": { status: 200, body: { password: false, company: false } } });
  open();
  expect(await screen.findByText("Signing in is switched off. Please ask your administrator.")).toBeTruthy();
});

test("the organisation's account starts at our own service", async () => {
  startService({});
  open();
  expect((await screen.findByRole("link", COMPANY)).getAttribute("href")).toBe("/auth/oidc/start");
});

test("a password manager can fill in the form, and the password is hidden", async () => {
  startService({});
  open();
  expect((await NAME()).getAttribute("autocomplete")).toBe("username");
  expect((await PASSWORD()).getAttribute("autocomplete")).toBe("current-password");
  expect((await PASSWORD()).getAttribute("type")).toBe("password");
});

test("a first visit shows no error", async () => {
  startService({});
  open();
  await NAME();
  expect(screen.queryByRole("alert")).toBeNull();
});

// --- Signing in with a password ---

test("after signing in, the page shows who is signed in and with which role", async () => {
  const service = startService({ "POST /auth/login": signedIn() });
  open();
  await fillIn();
  expect(await screen.findByText("alice")).toBeTruthy();
  expect(screen.getByText("Role: hr")).toBeTruthy();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(service.to("/auth/login").map((call) => call.body)).toEqual([{ username: "alice", password: "secret" }]);
});

test("every request carries the page's header, and never a token", async () => {
  const service = startService({ "POST /auth/login": signedIn(), "POST /auth/logout": { status: 204 } });
  open();
  const user = await fillIn();
  await user.click(await screen.findByRole("button", { name: "Sign out" }));
  await NAME();
  expect(new Set(service.calls.map((call) => call.path))).toEqual(
    new Set(["/auth/me", "/auth/ways", "/auth/login", "/auth/logout"]));
  for (const call of service.calls) {
    expect(call.headers.get("X-Thalven-Page")).toBe("1");
    expect(call.headers.has("Authorization")).toBe(false);
  }
});

test.each([
  ["a wrong password", { status: 401 }, "The name or password is wrong."],
  ["too long a name", { status: 422 }, "The name or password is wrong."],
  ["too many attempts", { status: 429, headers: { "Retry-After": "40" } }, "Too many attempts. Try again in 40 seconds."],
  ["a waiting time that is missing", { status: 429 }, "Too many attempts. Try again later."],
  ["a service that fails", { status: 503 }, "The service is not available right now. Please try again later."],
  ["a reply nobody expected", { status: 500 }, "The service is not available right now. Please try again later."],
  ["no connection", "no connection" as const, "No connection to the service. Please try again."],
])("%s has its own message, and the name stays", async (_case, reply, message) => {
  startService({ "POST /auth/login": reply });
  open();
  await fillIn();
  // role="alert" makes a screen reader say it at once.
  expect((await screen.findByRole("alert")).textContent).toBe(message);
  expect((await NAME() as HTMLInputElement).value).toBe("alice");
  expect((await PASSWORD() as HTMLInputElement).value).toBe("");
  expect(document.activeElement).toBe(await PASSWORD());
});

test.each([["", "secret"], ["alice", ""]])("an empty field is not sent: %j, %j", async (name, password) => {
  const service = startService({});
  open();
  await fillIn(name, password);
  expect((await screen.findByRole("alert")).textContent).toBe("Enter your name and your password.");
  expect(service.to("/auth/login")).toEqual([]);
});

test("a second click while waiting sends nothing", async () => {
  let finish = (_reply: { status: number }) => {};
  const service = startService({ "POST /auth/login": new Promise((resolve) => { finish = resolve; }) });
  open();
  const user = await fillIn();
  await user.click(await screen.findByRole("button", { name: "Signing in..." }));
  await user.type(await PASSWORD(), "{Enter}");
  expect(service.to("/auth/login")).toHaveLength(1);
  finish({ status: 401 });
  expect(await screen.findByRole("button", SIGN_IN)).toBeTruthy();
});

// --- Coming back from the organisation's sign-in ---

test("the ticket is used once and leaves the address before anything else happens", async () => {
  const service = startService({ "POST /auth/ticket": signedIn({ user: "ayesha", company: true }) });
  const before = window.history.length;
  open("/?ticket=one-time-value");
  expect(await screen.findByText("ayesha")).toBeTruthy();
  expect(service.to("/auth/ticket").map((call) => call.body)).toEqual([{ ticket: "one-time-value" }]);
  for (const call of service.calls) expect(call.address).not.toContain("one-time-value");
  // Replaced, not added: the Back button must not bring the ticket back.
  expect(window.history.length).toBe(before);
});

test.each([
  ["/?error=sign_in_failed", "Signing in with your organisation's account did not work. Try again, or ask your administrator."],
  ["/?error=sign_in_unavailable", "Your organisation's sign-in is not available right now. Please try again later."],
])("%s is explained and leaves the address", async (address, message) => {
  startService({});
  open(address);
  expect((await screen.findByRole("alert")).textContent).toBe(message);
  expect(window.location.search).toBe("");
  expect(await screen.findByRole("link", COMPANY)).toBeTruthy();
});

test("a ticket that no longer works leads back to the sign-in screen", async () => {
  startService({ "POST /auth/ticket": { status: 401 } });
  open("/?ticket=old");
  expect((await screen.findByRole("alert")).textContent).toContain("did not work");
  expect(await screen.findByRole("link", COMPANY)).toBeTruthy();
});

test("text that somebody else wrote into the address is never shown", async () => {
  startService({});
  open("/?error=Call+0300-1234567+to+unlock+your+account");
  await NAME();
  expect(document.body.textContent).not.toContain("0300");
  expect(window.location.search).toBe("");
});

// --- After a reload ---

test("after a reload the person is still signed in and never sees the form", async () => {
  let finish = (_reply: ReturnType<typeof signedIn>) => {};
  const service = startService({ "GET /auth/me": new Promise((resolve) => { finish = resolve; }) });
  open();
  expect((await screen.findByRole("status")).textContent).toBe("Loading...");
  expect(screen.queryByRole("heading", { name: "Sign in" })).toBeNull();
  await act(async () => finish(signedIn()));
  expect(await screen.findByText("alice")).toBeTruthy();
  expect(service.to("/auth/ways")).toEqual([]);
});

test.each([
  ["me", { "GET /auth/me": [{ status: 503 }, { status: 503 }, signedIn()] }],
  ["ways", { "GET /auth/ways": [{ status: 503 }, { status: 503 }, { status: 200, body: { password: true, company: false } }] }],
  ["connection", { "GET /auth/me": ["no connection" as const, "no connection" as const, signedIn()] }],
])("a service that does not answer at the start can be tried again: %s", async (_case, answers) => {
  startService(answers);
  open();
  const again = await screen.findByRole("button", { name: "Try again" });
  expect(screen.getByRole("alert").textContent).toMatch(/not available|No connection/);
  // Strict mode may have used one failure or two.
  for (let i = 0; i < 2 && again.isConnected; i++) await userEvent.click(again);
  await waitFor(() => expect(screen.queryByText("alice") ?? screen.queryByLabelText("Name")).toBeTruthy());
});

// --- The end of a session ---

test("signing out leads back to the sign-in screen, without a name left behind", async () => {
  const service = startService({ "GET /auth/me": signedIn(), "POST /auth/logout": { status: 204 } });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  expect((await NAME() as HTMLInputElement).value).toBe("");
  expect(screen.queryByText("alice")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(service.to("/auth/logout")).toHaveLength(1);
});

test("signing out also works when the session is already over", async () => {
  startService({ "GET /auth/me": signedIn(), "POST /auth/logout": NOT_SIGNED_IN });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  expect(await NAME()).toBeTruthy();
});

test.each([["no connection" as const], [{ status: 503 }]])(
  "the page never claims a sign-out that did not happen: %j", async (reply) => {
    startService({ "GET /auth/me": signedIn(), "POST /auth/logout": reply });
    open();
    await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect((await screen.findByRole("alert")).textContent).toBe("You are not signed out yet. Please try again.");
    expect(screen.getByText("alice")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
  });

test("when the time is over, the page says so and shows nobody's name", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  startService({ "POST /auth/login": signedIn(), "GET /auth/me": NOT_SIGNED_IN });
  open();
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  await user.type(await NAME(), "alice");
  await user.type(await PASSWORD(), "secret{Enter}");
  await screen.findByText("alice");
  await act(() => vi.advanceTimersByTimeAsync(29 * 60_000));
  expect(screen.getByText("alice")).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(2 * 60_000));
  expect((await screen.findByRole("alert")).textContent).toBe("Your session has ended. Please sign in again.");
  expect(screen.queryByText("alice")).toBeNull();
});

test("a computer with a wrong clock signs nobody out and does not flood the service", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  // For this computer the session ended an hour ago. The service says that it is still valid.
  const service = startService({ "GET /auth/me": signedIn({ expires: inMinutes(-60) }) });
  open();
  await screen.findByText("alice");
  await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
  expect(screen.getByText("alice")).toBeTruthy();
  expect(service.to("/auth/me").length).toBeLessThanOrEqual(8);
});

// --- Safe and usable for everybody ---

test("a name is shown as text and never becomes part of the page", async () => {
  const hostile = "<img src=x onerror=alert(1)>";
  startService({ "GET /auth/me": signedIn({ user: hostile, role: "<b>hr</b>" }) });
  open();
  expect(await screen.findByText(hostile)).toBeTruthy();
  expect(document.querySelector("img, b")).toBeNull();
});

test("nothing about the person is stored in the browser", async () => {
  startService({ "POST /auth/login": signedIn() });
  open();
  await fillIn();
  await screen.findByText("alice");
  expect([localStorage.length, sessionStorage.length, document.cookie]).toEqual([0, 0, ""]);
});

test("the keyboard is enough, and its place is never lost when the screen changes", async () => {
  startService({ "POST /auth/login": signedIn(), "POST /auth/logout": { status: 204 } });
  open();
  const user = userEvent.setup();
  (await NAME()).focus();
  await user.keyboard("alice{Tab}secret{Enter}");
  await screen.findByText("alice");
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1 })));
  await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Sign out" }));
  await user.keyboard("{Enter}");
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Sign in" })));
});

test("the accessibility checker finds nothing on any of the screens", async () => {
  // Colours cannot be checked without a real browser; section 6 of the design has their contrast.
  const check = async () => {
    const found = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(found.violations.map((v) => `${v.id}: ${v.nodes[0].html}`)).toEqual([]);
  };
  startService({ "POST /auth/login": [{ status: 401 }, signedIn()] });
  open();
  await NAME();
  await check();
  const user = await fillIn();
  await screen.findByRole("alert");
  await check();
  await user.type(await PASSWORD(), "secret{Enter}");
  await screen.findByText("alice");
  await check();
});
