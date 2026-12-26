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
