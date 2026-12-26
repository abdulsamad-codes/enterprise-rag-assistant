# Conversation memory: design

**Status:** proposed, nothing is built. It is planned as the last step before the first release, and the decisions in section 9 are open until then. | **Covers:** roadmap item 37; needs a new requirement (section 9)

## 1. Goal

A person asks "Does our travel insurance cover baggage?" and then "What is the most it pays?". Today the second question stands alone, so the search does not know what "it" means.

Memory must do four things:

- **Find the right page** for such a follow-up question.
- **Use few tokens,** and never more as the conversation gets longer.
- **Never give access that was taken away.** Something a person could read ten minutes ago may be closed to them now.
- **Not get in the way** when the person changes the topic.

## 2. The idea

**We remember only the person's own last questions. We do not send old answers or old passages again.**

```text
new question + up to 3 earlier questions
  -> three searches on our own server, all with the person's role of this moment
  -> the results take turns until ten passages are chosen, as many as today
  -> model gets: ten passages + the earlier questions + the new question
  -> the citation check, as today
```

- **Tokens:** a typical question of our test set has 64 characters. Three of them with one sentence of explanation add roughly 100 tokens (estimated at four characters per token). The number of passages does not grow.
- **No extra model call.** Many systems first ask the model to rewrite the follow-up question. That costs tokens and time from our 8 seconds for every question.
- **Access:** an old answer or passage could hold text that is closed now. The person's own questions cannot, unless they typed it themselves.

## 3. How the search works

The three searches are:

1. the last earlier question together with the new one,
2. the new question alone,
3. all earlier questions together with the new one.

They take turns: the best result of each, then the second of each, and so on, without repeats. With one earlier question, searches 1 and 3 are the same, so two are enough. With none, everything is exactly as today.

### What we measured

On 26 December 2026, with keyword search and the 190 demo pages. We wrote 17 pairs of questions: the first names the topic, the second does not. "Found" means that the passage with the answer is among the ten.

| Method | Follow-up | Other topic before it | Two follow-ups in a row | New topic |
| --- | --- | --- | --- | --- |
| New question alone (today) | 5 of 17 | 5 of 17 | 5 of 17 | 61 of 61 |
| All questions as one text | 16 | 14 | 15 | **54** |
| Two searches: last and new together, new alone | 16 | 16 | **5** | 61 |
| Two searches: all together, new alone, merged by rank (RRF) | 13 | 11 | 14 | 61 |
| **Three searches taking turns (proposed)** | **16** | **15** | **13** | **61** |

- "Other topic before it": an unrelated question, then the pair.
- "Two follow-ups in a row": the first question, then "Who decides that?", then the follow-up.
- "New topic": a complete question after an unrelated one. Memory must not make it worse.

**Why the proposed one:** it is the only method here that does well in all four columns and loses nothing when the topic changes. One search took about 1.5 ms.

**What this does not show:** the set is small, in English, and was written by us and used to choose the method. It says nothing about search by meaning, or whether a model understands the follow-up. Section 8 closes these gaps.

## 4. Where the memory is kept

**The chat page keeps the conversation and sends the last questions along. The server keeps nothing between questions.**

- There is no store of conversations on the server that could leak, needs a deletion period, or must be shared between servers (`docs/08-shared-state-design.md`).
- A person could send invented "earlier questions". That gives them nothing: it is text they could type into the question itself, and each search uses the role from the signed token.
- **The cost:** the conversation ends when the page is closed or the person signs out. A list of old conversations, as ChatGPT has, is a separate feature. It would store confidential text, so each customer has to decide how long.

The chat page must clear the conversation at sign-out, so the next person on the same computer does not see it.

## 5. Interface

`POST /ask` gets one optional field:

```json
{"question": "What is the most it pays?",
 "earlier_questions": ["Does our travel insurance cover baggage?"]}
```

- Oldest first. Without the field, the request and the prompt are exactly what they are today.
- Each earlier question follows the rules of a question: not blank, at most 2,000 characters.
- The server uses at most the last 3, and at most 2,000 characters of them together. It takes the newest first, each one whole or not at all, and ignores the rest.

`QuestionService.search` gets the earlier questions as an optional argument, so the API and the command line keep sharing the same steps. The rules for choosing and combining go into one new file, `src/generation/conversation.py`.

## 6. The prompt

One line is added between the documents and the question:

```text
Earlier questions from the same person, oldest first (a JSON list). Use them only to understand
what the new question refers to. Do not answer them: ["Does our travel insurance cover baggage?"]
```

They are written as JSON, with hidden characters removed, like the question today (FR-20). They count towards the limit of 36,000 bytes for the whole prompt. If there is no room, passages are left out as today, the worst match first.

## 7. Security, privacy and the log

- **Every search hides other departments before it chooses results** (design rule 5). There is no path that skips this, because nothing is remembered except questions.
- **A blocked and a missing page still look the same.** Memory adds no message of its own.
- **Privacy:** earlier questions are sent to the model provider again, up to three times.
- **Log:** it records how many earlier questions were used. Their text is stored only when `QUERY_LOG_CONTENT` is on, like the question itself.
- **Limits:** a follow-up counts as one question.

## 8. Small pull requests, in order

Each one starts with failing tests.

| # | Content | Proof |
| --- | --- | --- |
| 1 | A set of conversations in `eval/`, in English and Urdu, with topic changes. Some are kept apart and not used for tuning | Today's scores are recorded |
| 2 | `conversation.py`, the three searches and the prompt line, in `QuestionService` | The scores of section 3 on the new set. No page of another department, for every role, also after a role change. Without earlier questions, the prompt is byte for byte the same |
| 3 | The field in `POST /ask` and the count in the log | Limits, wrong input, no text in the log by default, hostile earlier questions |

Search by meaning is measured with the same set. It would run its model once for each search, so its speed must be measured too. Whether a real model understands follow-ups is checked in the evaluation with a real model (roadmap item 26).

## 9. Decisions for Abdul

1. **Remember only questions, not answers.** Then "explain your second point" does not work well, because the model does not see its earlier answer. Sending the last answer too would cost more tokens, up to the length of that answer, and could repeat text from a page that is closed by now. **Recommended: questions only in the first version.**
2. **Keep the conversation in the chat page, not on the server.** **Recommended: yes.** A list of old conversations can follow when a customer asks for it.
3. **A new requirement, FR-26 (P1):** "A follow-up question shall be answered using at most the last three questions of the same conversation. Every follow-up shall be searched with the person's current permissions, and the added text shall have a fixed limit."
