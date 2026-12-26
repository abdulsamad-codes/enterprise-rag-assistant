# Chat page: design

**Status:** accepted except for section 10. Steps 1 to 3 of section 9 are built: signing in, delivering the page, and asking questions. | **Covers:** FR-07 (chat interface), FR-21, FR-22, NFR-20; roadmap item 27

## 1. Goal

A student or an employee opens one page, signs in, asks a question in English or Urdu, and sees the answer together with the text it comes from.

The page must be:

- **Safe:** it never decides who may see what, and it never runs or loads anything that a document or an answer contains.
- **Honest:** "not found", "service not available" and "too many questions" look and read differently.
- **Equal in both languages:** Urdu is not a translated English page. It reads from right to left, in a proper Urdu typeface.
- **Light:** it runs on the laptop that runs the service. Docker is not needed.

Not in the first version: saved conversations, follow-up questions (item 37), upload of documents, administration, a phone app.

## 2. How it fits together

```text
browser ── one address ──> FastAPI service ──> the page (finished files)
                                          └──> /auth/..., /ask (as today)
```

**The service itself delivers the page.** Node.js is needed to build the page, but not to run it. Page and API share one address, so no other website has to be allowed to call the API. A setting names the folder of the finished page. Without it, the service works as today.

## 3. Screens

```text
┌───────────────────────────────────────────────────────────────┐
│ Thalven                         اردو | English   Ayesha · Sign out │
├───────────────────────────────────────┬───────────────────────┤
│ How long do we keep audit logs?       │                       │
│                                       │ SOURCES               │
│ Teleport audit logs are kept for      │ ┃ Teleport            │
│ one year.                             │ ┃ Audit logs          │
│                                       │ ┃ "...retained for a  │
│ Written by AI. Check it against       │ ┃ defined period of   │
│ the sources.                          │ ┃ 1 year..."          │
├───────────────────────────────────────┴───────────────────────┤
│ [ Ask about your documents                          ]  [Ask]  │
│ Each question stands alone. Please write the full question.   │
└───────────────────────────────────────────────────────────────┘
```

**The idea behind the look is the ḥāshiya:** the notes in the margin of old Urdu, Persian and Arabic books. The answer stands in the middle, and what it rests on stands beside it, always visible. On a phone the notes move below the answer. In Urdu the whole page is mirrored.

| Screen | What it shows |
| --- | --- |
| Sign in | A button for the company or university account, a name and password form, or both, depending on what is switched on |
| Ask | The question box, and the questions and answers since signing in |
| Help | What the assistant can and cannot do, in plain words |

### What the person sees in each case

| Case | API | Text on the page |
| --- | --- | --- |
| Waiting (up to 8 seconds) | | Looking for the answer... |
| Answer | 200, `found: true` | The answer and its sources |
| Nothing found | 200, `found: false` | I could not find this in the documents you can access. |
| Too many questions | 429 | Too many questions. Try again in 40 seconds. (from `Retry-After`; longer times in minutes or hours) |
| Service or model fails | 503 | The service is not available right now. Your question is still in the box. |
| No connection | | No connection to the service. Your question is still in the box. |
| Signed out by time | 401 | Your session has ended. Please sign in again. |
| Question too long | stopped on the page, and 422 | A question can have at most 2,000 characters. |

A blocked page and a missing page give the same text, as today. The page cannot tell them apart either.

## 4. Safety rules

1. **Everything from the API is shown as plain text.** No Markdown, no HTML, no clickable links from answers (FR-21). React writes text safely by itself; a test fails if anyone uses its way around that.
2. **The browser may only contact our own address.** The service sends a strict `Content-Security-Policy`: scripts, styles, fonts and requests only from itself, nothing written into the page, and no other site may show the page in a frame. Typefaces are delivered by us, not by Google.
3. **A reload keeps the person signed in.** The service puts the token into a protected cookie. The browser sends it along by itself, but no script can read it, not even our own page (section 5.1).
4. **The one-time ticket leaves the address bar at once,** before anything else happens (company sign-in).
5. **Signing out, or the end of the session, clears all questions and answers,** so the next person at the same computer sees nothing. After the session ends, only the question that was not sent yet stays, until somebody signs in as another person.
   A reload also clears the questions and answers in the first version, because they are kept only in the page. The person stays signed in.
6. **The page holds no permission rules.** It may show the role, but every decision stays in the service.

## 5. What the API needs in addition

| Addition | Why |
| --- | --- |
| `GET /auth/ways` | The page must know which ways to sign in are switched on. It says nothing about who exists |
| `GET /auth/me` | The page shows who is signed in, with which role and until when. After a reload, the page asks here first |
| Signing in with a protected cookie | Section 5.1 |
| The text of each source in the reply to `/ask` | Today a person sees only the title and the section, and cannot open the page. FR-22 asks them to check the source, so they must be able to read it |
| Delivering the page, with the security headers | Section 2 |

### 5.1 The protected cookie

```text
sign in  -> the service sets the cookie; the page never sees the token
reload   -> the browser sends the cookie -> GET /auth/me -> still signed in
sign out -> the service ends the token and deletes the cookie
```

- **Protected:** `HttpOnly` (no script can read it), `Secure` (only over HTTPS, or inside one computer), `SameSite=Strict` (never sent when another website starts the request), and valid only for our address.
- **A second lock against other websites:** a request with the cookie counts only if it also carries the header `X-Thalven-Page: 1`. A browser does not let another website add that header without our permission, and we give none.
- **The same addresses as today.** `/auth/login` and `/auth/ticket` set the cookie when the page's header is there. Without it they return the token as today, for programs. So the limits and the audit log are the same for both.
- **Programs keep the `Authorization` header.** If a request has one, only that one counts. A wrong token never falls back to the cookie.
- **The cookie ends with the token,** after 30 minutes, at sign-out, or when the service restarts.

### 5.2 The text of a source

The text of a source is one of the passages that the search found for this person's role and that the answer cites. So it adds no new way to reach a document, and there is still no address that returns a passage by its ID (design section 6.3). It is sent as plain text, made safe like the answer.

## 6. Look

**Typefaces**, all free to use (SIL Open Font License) and delivered by us:

| Use | English | Urdu |
| --- | --- | --- |
| Answers and sources | Source Serif 4 | Noto Nastaliq Urdu, with about twice the font size as line height |
| Buttons, labels, menus | IBM Plex Sans | Noto Naskh Arabic, because Nastaliq is too tall for small labels |

Sizes: 14, 16, 18, 22 and 28 pixels; text to read is at least 18 in English and 20 in Urdu. Each text finds its direction by itself, because an Urdu answer can contain an English name.

**Colours** (contrast calculated with the WCAG formula):

| Role | Colour | Contrast |
| --- | --- | --- |
| Text | `#0F1B2D` | 17.3 on white |
| Second text and hints | `#475569` | 7.6 on white |
| Buttons, links, the line beside a source | `#0B5560` | 8.5 with white |
| "Please check" and warnings | `#9A4A05` | 6.3 on white, 5.3 on `#FDEBC8` |
| Errors | `#B3261E` | 6.5 on white |
| Page background | `#F6F8FA` | |

Spacing goes in steps of 4 pixels. No shadows, no gradients, no robot or "sparkle" pictures. The only movement is a short fade when an answer arrives, and none for people who switched movement off. A dark version can follow later.

## 7. Accessibility (WCAG 2.2 AA)

- Everything works with the keyboard alone, with a clearly visible focus.
- A screen reader is told when an answer or an error arrives.
- A state is never shown by colour alone: there is always a text.
- Buttons are at least 24 by 24 pixels, and 44 by 44 on phones.
- The page works at 320 pixels width and at 200% text size.
- The language of the page and of each answer is marked, so a screen reader chooses the right voice.

## 8. Tools

Newest versions on 26 December 2026, all with free licences:

| Package | For | In the finished page |
| --- | --- | --- |
| React 19.3 | The page | yes |
| Four typefaces from Fontsource | Section 6 | yes |
| TypeScript 7.1, Vite 8.4 and its React plug-in | Building | no |
| Vitest 5.1, Testing Library 16.3, axe-core 4.14 | Tests, also for accessibility | no |
| Playwright 1.66 | Tests in a real browser, in CI. It uses the installed Chrome and downloads none | no |

**No ready-made component library and no Tailwind.** The page needs about ten small parts. Fewer packages mean fewer security updates. Versions are locked, CI installs exactly those, and the check for vulnerable packages covers them too (NFR-18).

The page lives in its own folder, `ui/`. The finished files are built and not committed.

## 9. Small pull requests, in order

| # | Content | Proof |
| --- | --- | --- |
| 1 | The API for signing in: `/auth/ways`, `/auth/me` and the protected cookie | A reload keeps the person signed in. Another website cannot use the cookie. Nothing changes for programs |
| 2 | The `ui/` folder, its checks in CI, delivering the page with the security headers, and signing in and out | Both ways to sign in, and a reload in a real browser. No script can read the token, and the ticket leaves the address |
| 3 | Asking, answers, sources (with their text, if decided) and every case of section 3 | One test for each case. A hostile answer shows as text and contacts nobody |
| 4 | Urdu: all texts, the mirrored page, the typefaces. **Waits:** English comes first | Checked by Abdul, on screen |
| 5 | Accessibility and a real browser, on desktop and phone width | axe finds nothing, a full run with the keyboard alone, and Abdul's review |

## 10. Decisions

Decided by Abdul on 26 December 2026: the look in section 6, the tools in section 8, that a reload must not sign anybody out, and that the page shows the text of the cited sources.

Still open:

1. **How long does a person stay signed in?** Today 30 minutes, also for somebody who is working. A longer time is more comfortable, but then a person whose access was removed at the company's provider can go on for longer.
