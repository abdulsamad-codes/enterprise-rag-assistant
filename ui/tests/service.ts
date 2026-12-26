import { vi } from "vitest";

/** One request, and what the address bar showed when it was sent. */
export type Call = { method: string; path: string; body: unknown; headers: Headers; address: string };
type Reply = { status: number; body?: unknown; headers?: Record<string, string> };
type Answer = Reply | "no connection" | Promise<Reply>;

export const ALICE = { user: "alice", role: "hr", company: false };
export const inMinutes = (n: number) => new Date(Date.now() + n * 60_000).toISOString();
export const signedIn = (more = {}) => ({
  status: 200, body: { ...ALICE, expires: inMinutes(30), ...more },
});
export const NOT_SIGNED_IN = { status: 401, body: { detail: "invalid or expired token" } };

/** Stands in for our service. An address that a test did not expect gets a 404. */
export function startService(answers: Record<string, Answer | Answer[]>) {
  const calls: Call[] = [];
  const all: Record<string, Answer | Answer[]> = {
    "GET /auth/me": NOT_SIGNED_IN,
    "GET /auth/ways": { status: 200, body: { password: true, company: true } },
    ...answers,
  };
  vi.stubGlobal("fetch", async (path: string, options: RequestInit = {}) => {
    const method = options.method ?? "GET";
    calls.push({
      method, path, headers: new Headers(options.headers), address: window.location.href,
      body: options.body ? JSON.parse(String(options.body)) : undefined,
    });
    const found = all[`${method} ${path}`] ?? { status: 404 };
    // A list is answered in order, and its last entry stays.
    const next = Array.isArray(found) ? (found.length > 1 ? found.shift()! : found[0]) : found;
    if (next === "no connection") throw new TypeError("Failed to fetch");
    const { status, body, headers } = await next;
    return new Response(body === undefined ? null : JSON.stringify(body), { status, headers });
  });
  return { calls, to: (path: string) => calls.filter((call) => call.path === path) };
}
