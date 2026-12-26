/** "40 seconds", "3 minutes" or "9 hours": nobody can read 30,600 seconds. */
function waitingTime(seconds: number) {
  const [count, unit] = seconds < 60 ? [seconds, "second"]
    : seconds < 3600 ? [Math.ceil(seconds / 60), "minute"] : [Math.ceil(seconds / 3600), "hour"];
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

/** Every text of the page in one place, so that Urdu can be added beside it. */
export const texts = {
  about: "Answers from your organisation's documents, each with its sources.",
  intro: "An AI assistant answers from the documents you can access. Check each answer against its sources.",
  ask: "Ask about your documents",
  send: "Ask",
  alone: "Each question stands alone. Please write the full question.",
  noQuestion: "Enter a question.",
  tooLong: "A question can have at most 2,000 characters.",
  looking: "Looking for the answer...",
  check: "Written by AI. Check it against the sources.",
  notFound: "I could not find this in the documents you can access.",
  sources: "Sources",
  page: (page: number) => `Page ${page}`,
  whole: "Show the whole passage",
  less: "Show less",
  tooManyQuestions: (seconds: string | null) =>
    `Too many questions. Try again ${Number(seconds) > 0 ? `in ${waitingTime(Number(seconds))}` : "later"}.`,
  askUnavailable: "The service is not available right now. Your question is still in the box.",
  askNoConnection: "No connection to the service. Your question is still in the box.",
  loading: "Loading...",
  signIn: "Sign in",
  signingIn: "Signing in...",
  signOut: "Sign out",
  company: "Sign in with your organisation's account",
  name: "Name",
  password: "Password",
  role: (role: string) => `Role: ${role}`,
  tryAgain: "Try again",
  switchedOff: "Signing in is switched off. Please ask your administrator.",
  empty: "Enter your name and your password.",
  wrong: "The name or password is wrong.",
  tooMany: (seconds: string | null) =>
    seconds ? `Too many attempts. Try again in ${seconds} seconds.` : "Too many attempts. Try again later.",
  unavailable: "The service is not available right now. Please try again later.",
  noConnection: "No connection to the service. Please try again.",
  companyFailed: "Signing in with your organisation's account did not work. Try again, or ask your administrator.",
  companyUnavailable: "Your organisation's sign-in is not available right now. Please try again later.",
  ended: "Your session has ended. Please sign in again.",
  notSignedOut: "You are not signed out yet. Please try again.",
};
