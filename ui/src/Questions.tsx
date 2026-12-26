import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type Ref, type RefObject } from "react";
import { ask, type Answer, type Source } from "./api";
import { texts } from "./texts";

const MAX_LENGTH = 2000;
// Longer passages start with their first lines.
const SHORT_PASSAGE = 280;

type Entry = { question: string; answer: Answer };

/** The questions and answers since signing in. They are kept only here, so they go with the screen. */
export function Questions({ unsent, onEnded }: {
  /** What stands in the box, for the moment when the session ends. */
  unsent: RefObject<string>; onEnded: () => void;
}) {
  const [entries, setEntries] = useState<Entry[]>([]);
  const [question, setQuestion] = useState(unsent.current);
  const [waiting, setWaiting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const newest = useRef<HTMLElement>(null);
  const open = useRef(false);
  const hint = useId();

  useEffect(() => {
    open.current = true;
    return () => { open.current = false; };
  }, []);
  useEffect(() => {
    // In braces, because Chrome returns a promise and React would take it for a clean-up step.
    // The tests' browser has no scrolling.
    newest.current?.scrollIntoView?.({ block: "start" });
  }, [entries]);

  function write(text: string) {
    unsent.current = text;
    setQuestion(text);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (waiting) return;
    // Counted like the service does. JavaScript's own length counts an emoji twice.
    const problem = !question.trim() ? texts.noQuestion : [...question].length > MAX_LENGTH ? texts.tooLong : null;
    setError(problem);
    if (problem) return;
    setWaiting(true);
    const result = await ask(question);
    // The person signed out meanwhile: this answer belongs to nobody who is here now.
    if (!open.current) return;
    setWaiting(false);
    if (result.kind === "ended") return onEnded();
    if (result.kind === "failed") return setError(result.message);
    setEntries((before) => [...before, { question, answer: result.answer }]);
    write("");
    // Only from the form, so nobody who is reading a source is pulled away.
    if (form.current?.contains(document.activeElement)) box.current?.focus({ preventScroll: true });
  }

  function onKeyDown(event: KeyboardEvent) {
    // While a word is being composed, Enter finishes the word and not the question.
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
    event.preventDefault();
    form.current?.requestSubmit();
  }

  return (
    <main className="talk">
      <div role="log" className="entries">
        {entries.map((entry, i) => (
          <EntryView key={i} {...entry} ref={i === entries.length - 1 ? newest : undefined} />
        ))}
      </div>
      {entries.length === 0 && <p className="intro">{texts.intro}</p>}
      <form ref={form} className="ask" onSubmit={submit} noValidate>
        <p role="status">{waiting && texts.looking}</p>
        {error && <p role="alert">{error}</p>}
        <label>
          {texts.ask}
          <textarea ref={box} dir="auto" rows={2} value={question} readOnly={waiting} aria-describedby={hint}
            onChange={(event) => write(event.target.value)} onKeyDown={onKeyDown} />
        </label>
        <button aria-disabled={waiting}>{texts.send}</button>
        <p id={hint} className="second">{texts.alone}</p>
      </form>
    </main>
  );
}

function EntryView({ question, answer, ref }: Entry & { ref?: Ref<HTMLElement> }) {
  const title = useId();
  return (
    <article ref={ref} aria-labelledby={title} className={answer.found ? "entry" : "entry alone"}>
      <div className="answer">
        <h2 id={title} dir="auto">{question}</h2>
        {answer.found ? (
          <>
            <p dir="auto" className="reading">{answer.answer}</p>
            <p className="second">{texts.check}</p>
          </>
        ) : <p className="reading">{texts.notFound}</p>}
      </div>
      {answer.found && <Sources sources={answer.sources} />}
    </article>
  );
}

function Sources({ sources }: { sources: Source[] }) {
  const title = useId();
  return (
    <div className="sources">
      <h3 id={title}>{texts.sources}</h3>
      {/* Safari forgets that a list without bullets is a list, unless the role says so. */}
      <ul role="list" aria-labelledby={title}>
        {sources.map((source) => <SourceView key={source.id} source={source} />)}
      </ul>
    </div>
  );
}

function SourceView({ source }: { source: Source }) {
  const [whole, setWhole] = useState(false);
  const long = source.text.length > SHORT_PASSAGE || source.text.split("\n").length > 6;
  // The ID is the file's name and the number of the passage in it.
  const name = source.title ?? source.id.replace(/#\d+$/, "");
  return (
    // The passage decides the side of the line. "auto" looks for the first letter and skips every
    // part with a "dir" of its own, and <bdi>. So the passage is the only part without either.
    <li dir="auto">
      <p dir="auto" className="name">{name}</p>
      {source.section && <p dir="auto">{source.section}</p>}
      {source.page !== null && <p><bdi>{texts.page(source.page)}</bdi></p>}
      <p className={long && !whole ? "passage first" : "passage"}>{source.text}</p>
      {long && (
        <button type="button" className="more" aria-expanded={whole} onClick={() => setWhole(!whole)}
          aria-label={`${whole ? texts.less : texts.whole}: ${name}`}>
          {whole ? texts.less : texts.whole}
        </button>
      )}
    </li>
  );
}
