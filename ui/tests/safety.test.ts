/** Rules for the page's code that no single screen can prove (design, section 4). */
import { expect, test } from "vitest";

const files = import.meta.glob("../src/**/*.{ts,tsx,css}", { query: "?raw", import: "default", eager: true });

test.each([
  ["writing HTML into the page", /dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\.write/],
  ["storing something in the browser", /localStorage|sessionStorage|indexedDB|document\.cookie/],
  ["contacting another address", /https?:\/\/|["'`(]\/\//],
])("the page's code does without %s", (_rule, forbidden) => {
  expect(Object.keys(files).length).toBeGreaterThan(0);
  for (const [name, text] of Object.entries(files)) {
    expect(String(text).match(forbidden)?.[0], name).toBeUndefined();
  }
});
