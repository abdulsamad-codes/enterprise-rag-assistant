import { texts } from "./texts";

export type Person = { user: string; role: string; company: boolean; expires: string };
export type Ways = { password: boolean; company: boolean };

/** Send a request to our own service. A lost connection comes back as null. */
export async function send(method: "GET" | "POST", path: string, body?: object): Promise<Response | null> {
  // The service accepts the cookie only together with this header, which other websites cannot add.
  const headers: Record<string, string> = { "X-Thalven-Page": "1" };
  if (body) headers["Content-Type"] = "application/json";
  try {
    return await fetch(path, { method, headers, body: body && JSON.stringify(body) });
  } catch {
    return null;
  }
}

export type Source = { id: string; title: string | null; section: string | null; page: number | null; text: string };
export type Answer = { answer: string; sources: Source[]; found: boolean };
export type Result = { kind: "answer"; answer: Answer } | { kind: "ended" } | { kind: "failed"; message: string };

export async function ask(question: string): Promise<Result> {
  const reply = await send("POST", "/ask", { question });
  if (!reply) return { kind: "failed", message: texts.askNoConnection };
  if (reply.status === 401) return { kind: "ended" };
  if (reply.status === 429) return { kind: "failed", message: texts.tooManyQuestions(reply.headers.get("Retry-After")) };
  // A reply that breaks off is a failure too, and never "not found".
  const answer: Answer | null = reply.ok ? await reply.json().catch(() => null) : null;
  return answer ? { kind: "answer", answer } : { kind: "failed", message: texts.askUnavailable };
}
