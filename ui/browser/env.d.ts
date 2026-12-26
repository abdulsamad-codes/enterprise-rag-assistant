/** All that the browser tests need from Node.js, so its type package is not installed for it. */
declare const process: { env: Record<string, string | undefined> };
