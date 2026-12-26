import { useCallback, useEffect, useRef, useState } from "react";
import { send, type Person } from "./api";
import { Heading } from "./Heading";
import { Questions } from "./Questions";
import { texts } from "./texts";

const MINUTE = 60_000;

export function Home({ person, draft, focus, onEnded }: {
  person: Person; draft: string; focus: boolean;
  onEnded: (user: string, message: string | null, unsent?: string) => void;
}) {
  const unsent = useRef(draft);
  const [error, setError] = useState<string | null>(null);

  const ended = useCallback(
    () => onEnded(person.user, texts.ended, unsent.current), [person, onEnded],
  );

  useEffect(() => {
    let timer = 0;
    async function check() {
      const reply = await send("GET", "/auth/me");
      if (reply?.status === 401) ended();
      else timer = window.setTimeout(check, MINUTE);
    }
    // This computer's clock may be wrong, so the service decides, and it is asked at most once a minute.
    timer = window.setTimeout(check, Math.max(Date.parse(person.expires) - Date.now(), MINUTE));
    return () => window.clearTimeout(timer);
  }, [person, ended]);

  async function signOut() {
    const reply = await send("POST", "/auth/logout");
    if (reply?.ok || reply?.status === 401) onEnded(person.user, null);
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
      {error && <p role="alert" className="notice">{error}</p>}
      <Questions unsent={unsent} onEnded={ended} />
    </>
  );
}
