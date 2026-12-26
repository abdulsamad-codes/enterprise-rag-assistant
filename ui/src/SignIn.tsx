import { useRef, useState, type FormEvent } from "react";
import { send, type Person, type Ways } from "./api";
import { Heading } from "./Heading";
import { texts } from "./texts";

function problem(reply: Response | null): string {
  if (!reply) return texts.noConnection;
  if (reply.status === 401 || reply.status === 422) return texts.wrong;
  if (reply.status === 429) return texts.tooMany(reply.headers.get("Retry-After"));
  return texts.unavailable;
}

export function SignIn({ ways, message, focus, onSignedIn }: {
  ways: Ways; message: string | null; focus: boolean; onSignedIn: (person: Person) => void;
}) {
  const [error, setError] = useState(message);
  const [waiting, setWaiting] = useState(false);
  const password = useRef<HTMLInputElement>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (waiting) return;
    const form = new FormData(event.currentTarget);
    const body = { username: String(form.get("username")), password: String(form.get("password")) };
    if (!body.username || !body.password) return setError(texts.empty);
    setError(null);
    setWaiting(true);
    const reply = await send("POST", "/auth/login", body);
    if (reply?.ok) return onSignedIn(await reply.json());
    setWaiting(false);
    setError(problem(reply));
    if (password.current) {
      password.current.value = "";
      password.current.focus();
    }
  }

  return (
    <>
      <header className="top"><p className="brand">Thalven</p></header>
      <main className="sheet">
        <section>
          <Heading focus={focus}>{texts.signIn}</Heading>
          {error && <p role="alert">{error}</p>}
          {ways.company && <a className="company" href="/auth/oidc/start">{texts.company}</a>}
          {ways.password && (
            <form onSubmit={submit} noValidate>
              <label>{texts.name}<input name="username" autoComplete="username" /></label>
              <label>{texts.password}
                <input ref={password} name="password" type="password" autoComplete="current-password" />
              </label>
              <button aria-disabled={waiting}>{waiting ? texts.signingIn : texts.signIn}</button>
            </form>
          )}
          {!ways.company && !ways.password && <p>{texts.switchedOff}</p>}
        </section>
        <div className="margin"><p>{texts.about}</p></div>
      </main>
    </>
  );
}
