import { useEffect, useState } from "react";
import { send, type Person } from "./api";
import { Heading } from "./Heading";
import { texts } from "./texts";

const MINUTE = 60_000;

export function Home({ person, focus, onEnded }: {
  person: Person; focus: boolean; onEnded: (message: string | null) => void;
}) {
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let timer = 0;
    async function check() {
      const reply = await send("GET", "/auth/me");
      if (reply?.status === 401) onEnded(texts.ended);
      else timer = window.setTimeout(check, MINUTE);
    }
    // This computer's clock may be wrong, so the service decides, and it is asked at most once a minute.
    timer = window.setTimeout(check, Math.max(Date.parse(person.expires) - Date.now(), MINUTE));
    return () => window.clearTimeout(timer);
  }, [person, onEnded]);

  async function signOut() {
    const reply = await send("POST", "/auth/logout");
    if (reply?.ok || reply?.status === 401) onEnded(null);
    else setError(texts.notSignedOut);
  }

  return (
    <>
      <header className="top">
        <Heading focus={focus} className="brand">Thalven</Heading>
        <p>{person.user}</p>
        <p className="second">{texts.role(person.role)}</p>
        <button className="quiet" onClick={signOut}>{texts.signOut}</button>
      </header>
      <main className="only">
        {error && <p role="alert">{error}</p>}
        <p>{texts.soon}</p>
      </main>
    </>
  );
}
