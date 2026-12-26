/** Asking questions on the chat page (docs/11-chat-page-design.md, sections 3, 4 and 5.2). */
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import axe from "axe-core";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../src/App";
import { inMinutes, NOT_SIGNED_IN, signedIn, startService } from "./service";

const QUESTION = "When are the fees due?";
const SOURCE = {
  id: "company/fees.md#000", title: "Fee Policy", section: "Deadlines", page: null,
  text: "Fees are due by 15 March.",
};
const found = (more = {}) => ({
  status: 200,
  body: { answer: "By 15 March.", citations: [SOURCE.id], sources: [SOURCE], found: true, ...more },
});
const NOT_FOUND = {
  status: 200, body: { answer: "not found", citations: [], sources: [], found: false },
};

const box = () => screen.findByLabelText<HTMLTextAreaElement>("Ask about your documents");
const button = () => screen.findByRole("button", { name: "Ask" });
const sources = () => screen.findByRole("list", { name: "Sources" });

beforeEach(() => window.history.replaceState(null, "", "/"));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

type Answers = Parameters<typeof startService>[0];

/** Open the page as Alice, who is signed in. */
function open(answers: Answers = {}) {
  const service = startService({ "GET /auth/me": signedIn(), "POST /ask": found(), ...answers });
  render(<StrictMode><App /></StrictMode>);
  return service;
}

async function ask(question = QUESTION) {
  const user = userEvent.setup();
  await user.type(await box(), question);
  await user.click(await button());
  return user;
}

/** A reply that arrives when the test says so. */
function later<T>() {
  let arrive!: (reply: T) => void;
  return { reply: new Promise<T>((resolve) => { arrive = resolve; }), arrive: (reply: T) => arrive(reply) };
}

// --- Asking -------------------------------------------------------------------------------

test("a question goes to the service, and nothing else goes with it", async () => {
  const service = open();
  await ask();
  await screen.findByText("By 15 March.");

  const [call, ...more] = service.to("/ask");
  expect(more).toEqual([]);
  expect(call.method).toBe("POST");
  // No role and no name: the service takes both from the sign-in.
  expect(call.body).toEqual({ question: QUESTION });
  expect(call.headers.get("X-Thalven-Page")).toBe("1");
});

test("Enter sends the question, and Shift with Enter starts a new line", async () => {
  const service = open();
  const user = userEvent.setup();
  await user.type(await box(), "one{Shift>}{Enter}{/Shift}two{Enter}");
  await screen.findByText("By 15 March.");
  expect(service.to("/ask").map((call) => call.body)).toEqual([{ question: "one\ntwo" }]);
});

test("Enter that only finishes a word on an Urdu or Chinese keyboard sends nothing", async () => {
  const service = open();
  const field = await box();
  await userEvent.setup().type(field, "word");
  field.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", isComposing: true, bubbles: true, cancelable: true }));
  await Promise.resolve();
  expect(service.to("/ask")).toEqual([]);
});

test("the page says that each question stands alone, also to a screen reader", async () => {
  open();
  const hint = "Each question stands alone. Please write the full question.";
  const field = await box();
  const described = (field.getAttribute("aria-describedby") ?? "").split(" ")
    .map((id) => document.getElementById(id)?.textContent);
  expect(described).toContain(hint);
});

test("before the first question, the page says that an AI answers", async () => {
  open();
  await box();
  const intro = "An AI assistant answers from the documents you can access. Check each answer against its sources.";
  expect(screen.getByText(intro)).toBeTruthy();
  await ask();
  await screen.findByText("By 15 March.");
  expect(screen.queryByText(intro)).toBeNull();
});

test("an empty question is not sent", async () => {
  const service = open();
  await ask("   ");
  expect((await screen.findByRole("alert")).textContent).toBe("Enter a question.");
  expect(service.to("/ask")).toEqual([]);
});

test.each([
  ["2,000 letters", "a".repeat(2000), true],
  ["2,001 letters", "a".repeat(2001), false],
  // The service counts one, JavaScript two.
  ["2,000 emoji", "😀".repeat(2000), true],
  ["2,001 emoji", "😀".repeat(2001), false],
])("a question of %s", async (_name, question, sent) => {
  const service = open();
  const user = userEvent.setup();
  await user.click(await box());
  await user.paste(question);
  await user.click(await button());
  if (sent) await screen.findByText("By 15 March.");
  else {
    expect((await screen.findByRole("alert")).textContent).toBe("A question can have at most 2,000 characters.");
    expect((await box()).value).toBe(question);
  }
  expect(service.to("/ask").length).toBe(sent ? 1 : 0);
});

// --- Waiting ------------------------------------------------------------------------------

test("while it waits, the page says so and sends no second question", async () => {
  const wait = later<ReturnType<typeof found>>();
  const service = open({ "POST /ask": wait.reply });
  const user = await ask();
  expect((await screen.findByText("Looking for the answer...")).closest("[role=status]")).toBeTruthy();
  await user.click(await button());
  await user.type(await box(), "{Enter}");
  expect(service.to("/ask").length).toBe(1);

  wait.arrive(found());
  await screen.findByText("By 15 March.");
  expect(screen.queryByText("Looking for the answer...")).toBeNull();
});

// --- The answer and its sources -----------------------------------------------------------

test("the answer stands under its question, with the advice to check it", async () => {
  open();
  await ask();
  const entry = await screen.findByRole("article", { name: QUESTION });
  expect(within(entry).getByText("By 15 March.")).toBeTruthy();
  expect(within(entry).getByText("Written by AI. Check it against the sources.")).toBeTruthy();
});

test("after an answer the box is empty and ready for the next question", async () => {
  open();
  await ask();
  await screen.findByText("By 15 March.");
  expect((await box()).value).toBe("");
  expect(document.activeElement).toBe(await box());
});

test("a screen reader is told about the answer", async () => {
  open();
  await box();
  // It must be there before the answer comes: a region that appears with its text is not read.
  const log = screen.getByRole("log");
  await ask();
  await screen.findByText("By 15 March.");
  expect(log.textContent).toContain("By 15 March.");
});

test("a source shows its title, its section and its passage", async () => {
  open();
  await ask();
  const [source, ...more] = within(await sources()).getAllByRole("listitem");
  expect(more).toEqual([]);
  expect(within(source).getByText("Fee Policy")).toBeTruthy();
  expect(within(source).getByText("Deadlines")).toBeTruthy();
  expect(within(source).getByText("Fees are due by 15 March.")).toBeTruthy();
  expect(source.textContent).not.toContain("null");
});

test("a source from a PDF shows the page number", async () => {
  open({ "POST /ask": found({ sources: [{ ...SOURCE, section: null, page: 4 }] }) });
  await ask();
  expect(within(await sources()).getByText("Page 4")).toBeTruthy();
});

test("a source without a title shows the name of its file", async () => {
  open({ "POST /ask": found({ sources: [{ ...SOURCE, title: null }] }) });
  await ask();
  expect(within(await sources()).getByText("company/fees.md")).toBeTruthy();
});

test("several sources keep their order", async () => {
  const second = { ...SOURCE, id: "company/fees.md#001", section: "Hostel", text: "Hostel fees are due later." };
  open({ "POST /ask": found({ sources: [second, SOURCE] }) });
  await ask();
  const items = within(await sources()).getAllByRole("listitem");
  expect(items.map((item) => /Hostel|Deadlines/.exec(item.textContent!)![0])).toEqual(["Hostel", "Deadlines"]);
});

test("a long passage starts short and opens completely", async () => {
  const text = `${"word ".repeat(200)}the end`;
  open({ "POST /ask": found({ sources: [{ ...SOURCE, text }] }) });
  const user = await ask();
  const list = within(await sources());
  const more = list.getByRole("button", { name: "Show the whole passage: Fee Policy" });
  expect(more.getAttribute("aria-expanded")).toBe("false");
  await user.click(more);
  const less = list.getByRole("button", { name: "Show less: Fee Policy" });
  expect(less.getAttribute("aria-expanded")).toBe("true");
  expect(list.getByText(/the end$/)).toBeTruthy();
});

test("a short passage needs no button", async () => {
  open();
  await ask();
  expect(within(await sources()).queryByRole("button")).toBeNull();
});

test("earlier answers stay, the oldest first, each with its own sources", async () => {
  const other = { ...SOURCE, id: "company/leave.md#000", title: "Leave Policy", text: "Ask your manager." };
  open({ "POST /ask": [found(), found({ answer: "Your manager.", sources: [other] })] });
  await ask();
  await screen.findByText("By 15 March.");
  await ask("Who approves leave?");
  await screen.findByText("Your manager.");

  const entries = screen.getAllByRole("article");
  expect(entries.map((entry) => within(entry).getByRole("heading", { level: 2 }).textContent))
    .toEqual([QUESTION, "Who approves leave?"]);
  expect(entries[0].textContent).toContain("Fee Policy");
  expect(entries[0].textContent).not.toContain("Leave Policy");
  expect(entries[1].textContent).toContain("Leave Policy");
});

test("each new answer is scrolled into view, as Chrome does it", async () => {
  // Chrome gives back a promise. The page once took it for a clean-up step and went blank at the
  // second answer. The pretend browser of these tests has no scrolling, so nothing else shows it.
  const scroll = vi.fn(() => Promise.resolve());
  Object.assign(Element.prototype, { scrollIntoView: scroll });
  try {
    open();
    await ask();
    await waitFor(() => expect(screen.getAllByRole("article").length).toBe(1));
    await ask("And the hostel fees?");
    await waitFor(() => expect(screen.getAllByRole("article").length).toBe(2));
    expect(scroll.mock.contexts.at(-1)).toBe(screen.getAllByRole("article")[1]);
  } finally {
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
  }
});

test("Urdu runs from right to left wherever it stands", async () => {
  const text = "فیس ۱۵ مارچ تک جمع کروائیں۔";
  open({ "POST /ask": found({ answer: "۱۵ مارچ تک۔", sources: [{ ...SOURCE, title: "فیس", section: "تاریخ", text }] }) });
  await ask("فیس کب ہے؟");
  for (const piece of ["۱۵ مارچ تک۔", "فیس کب ہے؟", "فیس", "تاریخ"]) {
    expect((await screen.findByText(piece)).getAttribute("dir"), piece).toBe("auto");
  }
  expect((await box()).getAttribute("dir")).toBe("auto");
});

// --- Nothing from a document acts ---------------------------------------------------------

test("a source runs as its passage does, so its line stands where the text begins", async () => {
  open({ "POST /ask": found({ sources: [{ ...SOURCE, page: 4, text: "فیس ۱۵ مارچ تک جمع کروائیں۔" }] }) });
  await ask();
  const passage = await screen.findByText("فیس ۱۵ مارچ تک جمع کروائیں۔");
  // "auto" takes the first letter, but skips <bdi> and every part that has a "dir" of its own.
  // So the title, the section and the page number need one of them, and the passage none.
  const source = passage.closest("li")!;
  expect(source.getAttribute("dir")).toBe("auto");
  expect(passage.hasAttribute("dir")).toBe(false);
  const before = [...source.children].slice(0, [...source.children].indexOf(passage));
  expect(before).toHaveLength(3);
  expect(before.every((part) => part.matches("[dir=auto], :has(> bdi:only-child)"))).toBe(true);
});

test("HTML, Markdown and addresses are shown as plain text and contact nobody", async () => {
  const hostile = '<img src="https://evil.example/x" onerror="alert(1)"> [here](https://evil.example) ![x](https://evil.example/y) https://evil.example/z';
  const service = open({
    "POST /ask": found({ answer: hostile, sources: [{ ...SOURCE, title: hostile, section: hostile, text: hostile }] }),
  });
  await ask(hostile.replace(/[[\]{}]/g, ""));
  await sources();
  // Answer, title, section and passage: all four show it letter by letter.
  expect(screen.getAllByText(hostile).length).toBe(4);
  const entry = screen.getByRole("article");
  expect(entry.querySelectorAll("img, a, script, iframe, [onerror], [style]").length).toBe(0);
  expect(service.calls.every((call) => call.path.startsWith("/"))).toBe(true);
});

// --- When there is no answer --------------------------------------------------------------

test("nothing found is said in plain words, without sources and without advice", async () => {
  open({ "POST /ask": NOT_FOUND });
  await ask();
  const entry = await screen.findByRole("article", { name: QUESTION });
  expect(within(entry).getByText("I could not find this in the documents you can access.")).toBeTruthy();
  expect(within(entry).queryByText(/Written by AI/)).toBeNull();
  expect(within(entry).queryByRole("list")).toBeNull();
  expect((await box()).value).toBe("");
});

const DOWN = "The service is not available right now. Your question is still in the box.";
test.each([
  ["too many questions", { status: 429, headers: { "Retry-After": "40" } }, "Too many questions. Try again in 40 seconds."],
  ["too many, without a time", { status: 429 }, "Too many questions. Try again later."],
  // The daily limit ends hours later, and nobody can read 30,600 seconds.
  ["the daily limit", { status: 429, headers: { "Retry-After": "30600" } }, "Too many questions. Try again in 9 hours."],
  ["a few minutes", { status: 429, headers: { "Retry-After": "150" } }, "Too many questions. Try again in 3 minutes."],
  ["one minute", { status: 429, headers: { "Retry-After": "60" } }, "Too many questions. Try again in 1 minute."],
  ["a failed model", { status: 503, body: { detail: "service unavailable" } }, DOWN],
  ["an unexpected refusal", { status: 422, body: { detail: [] } }, DOWN],
  ["a reply that cannot be read", { status: 200 }, DOWN],
  ["no connection", "no connection" as const, "No connection to the service. Your question is still in the box."],
])("%s: the page says so, and the question is not lost", async (_name, reply, message) => {
  open({ "POST /ask": reply });
  await ask();
  expect((await screen.findByRole("alert")).textContent).toBe(message);
  expect((await box()).value).toBe(QUESTION);
  // A failure is not an answer, so it must not look like "nothing found".
  expect(screen.queryByRole("article")).toBeNull();
});

test("after a failure the same question can be sent again, and the message goes", async () => {
  const service = open({ "POST /ask": [{ status: 503 }, found()] });
  const user = await ask();
  await screen.findByRole("alert");
  await user.click(await button());
  await screen.findByText("By 15 March.");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(service.to("/ask").map((call) => call.body)).toEqual([{ question: QUESTION }, { question: QUESTION }]);
});

// --- The next person at the same computer -------------------------------------------------

async function signIn(name: string) {
  const user = userEvent.setup();
  await user.type(await screen.findByLabelText("Name"), name);
  await user.type(await screen.findByLabelText("Password"), "secret");
  await user.click(await screen.findByRole("button", { name: "Sign in" }));
}

test("signing out removes questions, answers and what stands in the box", async () => {
  open({ "POST /auth/logout": { status: 204 }, "POST /auth/login": signedIn() });
  const user = await ask();
  await screen.findByText("By 15 March.");
  await user.type(await box(), "half a question");
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await signIn("alice");
  expect((await box()).value).toBe("");
  expect(document.body.textContent).not.toMatch(/15 March|fees due/);
});

test.each([
  ["the same person", "alice", QUESTION],
  ["somebody else", "bob", ""],
])("when the session ends, the unsent question waits only for %s", async (_name, name, left) => {
  open({
    "POST /ask": [found(), NOT_SIGNED_IN],
    "POST /auth/login": signedIn({ user: name }),
  });
  await ask("An earlier question");
  await screen.findByText("By 15 March.");
  await ask();
  await screen.findByText("Your session has ended. Please sign in again.");
  expect(document.body.textContent).not.toMatch(/15 March|earlier question/);

  await signIn(name);
  expect((await box()).value).toBe(left);
  expect(document.body.textContent).not.toMatch(/15 March|earlier question/);
});

test("when the time runs out while somebody is typing, their question waits for them", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  open({
    "GET /auth/me": [signedIn({ expires: inMinutes(5) }), NOT_SIGNED_IN],
    "POST /auth/login": signedIn(),
  });
  const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
  await user.type(await box(), "half a question");
  await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
  await screen.findByText("Your session has ended. Please sign in again.");
  vi.useRealTimers();
  await signIn("alice");
  expect((await box()).value).toBe("half a question");
});

test("an answer that arrives after signing out is shown to nobody", async () => {
  const wait = later<ReturnType<typeof found>>();
  open({
    "POST /ask": wait.reply,
    "POST /auth/logout": { status: 204 },
    "POST /auth/login": signedIn({ user: "bob" }),
  });
  const user = await ask();
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await signIn("bob");
  await box();
  wait.arrive(found());
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(document.body.textContent).not.toMatch(/15 March|fees due/);
});

test("a late refusal does not sign out the next person", async () => {
  const wait = later<typeof NOT_SIGNED_IN>();
  open({
    "POST /ask": wait.reply,
    "POST /auth/logout": { status: 204 },
    "POST /auth/login": signedIn({ user: "bob" }),
  });
  const user = await ask();
  await user.click(screen.getByRole("button", { name: "Sign out" }));
  await signIn("bob");
  await box();
  wait.arrive(NOT_SIGNED_IN);
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(screen.getByText("bob")).toBeTruthy();
  expect((await box()).value).toBe("");
});

// --- For everybody ------------------------------------------------------------------------

test("axe finds no problem before a question, with an answer and with an error", async () => {
  const clean = async () => {
    const { violations } = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(violations.map((found) => found.id)).toEqual([]);
  };
  open({ "POST /ask": [found({ sources: [{ ...SOURCE, text: "word ".repeat(300) }] }), { status: 503 }] });
  await box();
  await clean();
  await ask();
  await sources();
  await clean();
  await ask("Another one?");
  await waitFor(() => screen.getByRole("alert"));
  await clean();
});
