import { useCallback, useEffect, useRef, useState } from "react";
import { send, type Person, type Ways } from "./api";
import { Home } from "./Home";
import { SignIn } from "./SignIn";
import { texts } from "./texts";

type Screen =
  | { name: "loading" }
  | { name: "failed"; message: string }
  | { name: "sign-in"; ways: Ways; message: string | null }
  | { name: "home"; person: Person };

/** Take the result of a company sign-in out of the address, so nobody can read or repeat it. */
function takeFromAddress() {
  const found = new URLSearchParams(window.location.search);
  if (window.location.search) window.history.replaceState(null, "", window.location.pathname);
  const error = found.get("error");
  return {
    ticket: found.get("ticket"),
    // Only our own two messages. Anybody can write other text into a link.
    message: error === "sign_in_failed" ? texts.companyFailed
      : error === "sign_in_unavailable" ? texts.companyUnavailable : null,
  };
}

async function signInScreen(message: string | null): Promise<Screen> {
  const reply = await send("GET", "/auth/ways");
  if (!reply?.ok) return { name: "failed", message: reply ? texts.unavailable : texts.noConnection };
  return { name: "sign-in", ways: await reply.json(), message };
}

async function firstScreen(): Promise<Screen> {
  const { ticket, message } = takeFromAddress();
  if (ticket) {
    const reply = await send("POST", "/auth/ticket", { ticket });
    if (reply?.ok) return { name: "home", person: await reply.json() };
    return signInScreen(texts.companyFailed);
  }
  const reply = await send("GET", "/auth/me");
  if (reply?.ok) return { name: "home", person: await reply.json() };
  if (reply?.status === 401) return signInScreen(message);
  return { name: "failed", message: reply ? texts.unavailable : texts.noConnection };
}

export function App() {
  const [screen, setScreen] = useState<Screen>({ name: "loading" });
  // The first screen must not take the focus; every later one must.
  const [changed, setChanged] = useState(false);
  const started = useRef(false);
  // The question that was not sent when the session ended. It waits only for the same person.
  const unsent = useRef({ user: "", question: "" });

  const start = useCallback(async () => setScreen(await firstScreen()), []);
  useEffect(() => {
    // Once only, because a ticket works once.
    if (started.current) return;
    started.current = true;
    void start();
  }, [start]);

  const onEnded = useCallback(async (user: string, message: string | null, question = "") => {
    unsent.current = { user, question };
    setChanged(true);
    setScreen({ name: "loading" });
    setScreen(await signInScreen(message));
  }, []);

  if (screen.name === "loading") return <main className="only"><p role="status">{texts.loading}</p></main>;
  if (screen.name === "failed") {
    return (
      <main className="only">
        <h1>Thalven</h1>
        <p role="alert">{screen.message}</p>
        <button onClick={start}>{texts.tryAgain}</button>
      </main>
    );
  }
  if (screen.name === "home") {
    const { user } = screen.person;
    return (
      <Home person={screen.person} draft={unsent.current.user === user ? unsent.current.question : ""}
        focus={changed} onEnded={onEnded} />
    );
  }
  return (
    <SignIn ways={screen.ways} message={screen.message} focus={changed} onSignedIn={(person) => {
      setChanged(true);
      setScreen({ name: "home", person });
    }} />
  );
}
