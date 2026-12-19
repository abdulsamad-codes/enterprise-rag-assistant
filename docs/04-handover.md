# Handover: running this project without Claude Code

Written on 19 Dec 2026, at `main` = `d4b1292`, for the period when Claude Code is
unavailable. Abdul remains the owner and the only person who merges anything.

This document is binding on any agent working in this repository while it is in force.
It does not replace `AGENTS.md` or `CLAUDE.md`; it adds the rules that only matter when
more than one agent is working at once and no single agent is checking all the others.

## 1. Who does what

| Who | Folder | Role |
| --- | --- | --- |
| Abdul | `F:\Project\enterprise-rag-assistant` | Approves, merges, tags. The only one who merges. |
| Codex | `F:\Project\erag-codex` | Lead. Picks the next item, briefs Copilot, verifies Copilot's branches. |
| Copilot | `F:\Project\erag-copilot` | Implements its own items, and verifies Codex's branches. |

**No agent works in Abdul's folder.** It is the reference clone and the only one with a
local `data/` folder. Its `.venv` is shared and may be used read-only as an interpreter,
from inside your own folder, after confirming your working directory with `pwd`.

## 2. The rule that matters most: nobody verifies their own work

An agent reporting "tests pass and my mutation check caught it" is evidence, not proof.
Three times in the session before this handover, a self-report was wrong in a way the
agent could not see:

- An agent mutated the wrong function and reported a passing test as valid mutation
  evidence. It caught this only by reading the file afterwards.
- An agent reported what its change fixed and omitted what the change cost. The cost was
  real and measurable.
- An agent's documentation row was accurate when written and false by the time it merged,
  because another PR landed in between. Zero file overlap; still wrong.

So: **before Abdul merges anything, the other agent verifies it.** The verifier:

1. Makes a throwaway git worktree from `origin/main`, merges the branch into it, and runs
   the full suite there. It never checks the branch out in its own working tree.
2. Repeats at least two of the author's mutations itself, from the author's description,
   and confirms each breaks a test. A mutation that breaks nothing is a missing test.
3. Checks the merge is clean against *current* `origin/main`, not the branch's base.
4. Reports the numbers it measured, not the numbers the author claimed.
5. Removes the worktree and confirms its own working tree never moved.

If the verifier's numbers differ from the author's by even one test, that is a finding.
Report it and stop; do not reconcile it by guessing.

## 3. Test baselines: measure, never infer

Three times in the previous session an agent was given a wrong baseline, because the
number was carried forward by arithmetic instead of measured. Every time, the agent was
right to stop and say so. **Stopping on a baseline mismatch is always correct.**

At `main` = `d4b1292`:

| Environment | passed | skipped | xfailed |
| --- | --- | --- | --- |
| A fresh clone, no `data/` (this is what Codex and Copilot see) | 432 | 2 | 25 |
| Abdul's folder, `data/` present | 433 | 1 | 25 |

`data/` is git-ignored, so **any clone has the 432 row.** Do not reason about these
numbers. Re-measure after every merge and write the new figures into `AGENTS.md`
section 5 in the same PR that moves them.

Two things move the counts: whether `data/` exists, and whether the process may create
symlinks. `test_page_symlink_cannot_read_outside_its_department` is a strict `xfail`
that calls `pytest.skip` from inside its own body when `symlink_to` raises `OSError`.
It is a filesystem privilege, not an operating system, which is why CI's Linux and
Windows runners agree with each other and differ from Abdul's machine.

A strict `xfail` that unexpectedly passes (XPASS) is a **failure**: the gap it records
has been fixed, and the marker must come off in the same PR that fixed it.

## 4. Partition by file, never by feature

`git checkout` changes a whole folder, so two agents in one folder will destroy each
other's work. Separate clones are not optional.

Even in separate clones, **each task names the exact files its agent may touch, and the
agent touches nothing else.** Two agents given "improve retrieval" will collide; two
agents given explicit file lists cannot.

When a task genuinely requires editing a file outside its list — because a strict
`xfail` now XPASSes, or a test encodes behaviour the task deliberately changes — the
agent stops and asks before touching it. That is not scope creep. It is the real cost of
the change, and asking is correct. Granting it is usually correct too.

**`docs/03-roadmap.md` is edited by the lead only.** Every task would otherwise touch it
and every PR would conflict.

## 5. A merge can invalidate work that never touched the same file

When any PR merges, in-flight branches may become wrong even with zero file overlap: a
document can describe something as unbuilt after it was built. After every merge, the
lead re-checks open branches for statements about repository state that have gone stale.

## 6. Order of work

`docs/03-roadmap.md` is the running order and the status of record. Read it before
starting anything, and update it as items land.

The deliverable is **item 14: the FastAPI endpoint** (`POST /ask`, `POST /auth/login`,
`GET /health`). Everything merged in the previous session existed to unblock it: the
`LLMClient` protocol returns token counts, the fail-open path in `check_reply` is
closed, the worst-case provider call fits the latency budget, and `docs/02-design.md`
section 6 states exactly what each status code may and may not reveal.

Item 14 is new files under `src/api/`, so it collides with nothing. **Give it to whoever
is free first, and write its three security tests before its happy path:**

| Case | Must return |
| --- | --- |
| The role may not see the only matching document | Byte-identical to "no such document" (design rule 4) |
| The token signature is invalid | Identical to "token expired" — never reveal which |
| The provider is down | 503, never a confident "not found" |

Those three come first because the same bug class — a failure presented as a confident
answer — was found three separate times in the previous session. It is this project's
characteristic defect, and the API is where it becomes a security issue rather than a
cosmetic one.

After item 14: item 15 (query logging, design rule 9 — truncate and sanitize the logged
role), then item 16 (measure p95 and replace the guessed `DEFAULT_TIMEOUT` and
`DEFAULT_MAX_RETRIES` with measured values).

## 7. Known open findings

An external read-only audit raised these. Each was confirmed against live code, and none
is fixed. They are not roadmap items yet; the lead should add them when it decides to.

- **False refusal on valid output.** `_strip_code_fence` in `src/generation/citations.py`
  only drops the closing fence when it is the last line. A reply ending
  ` ``` ` then `Hope that helps!` returns `found=False, text="not found"` even though
  the answer and its citation are valid. The user is told the handbook does not answer
  their question when it does. **This is the most serious one.** A task for it was
  briefed and never started: branch `fix/citation-fence`, files
  `src/generation/citations.py` and `tests/test_citations.py` only. Keep it fail-closed;
  genuinely unparseable replies must still return "not found".
- **Whitespace API key accepted.** `GroqClient(api_key="   ")` constructs successfully,
  so the failure arrives at the first network call instead of at startup.
- **Chunk IDs sort wrongly past 999.** `#{index:03d}` means `#1000` sorts before `#200`
  under `ORDER BY chunk_id`. No real page is near 1,000 chunks, so this is latent.
- **Merging overshoots `max_words`.** Confirmed at 306 words against a 300 limit. The
  overshoot is bounded at 19 words. You can have "no chunk under 20 words" or "no chunk
  over `max_words`", not both; 8 chunks out of 3,359 is the right side of that trade.
- **Private cross-module import.** `src/generation/answer.py` imports `_not_found` from
  `citations.py`. It should be a public factory.

The audit also reported a test-count mismatch against `AGENTS.md`. That was not a
finding: it had measured on an unmerged branch.

## 8. Standing rules, unchanged and non-negotiable

- Ask Abdul before every commit, unless he has given standing approval for that branch.
  Never push without his say-so. Show `git status` and `git diff --stat` when asking.
- Stage files by name. Never `git add .`.
- **No trailer lines, ever.** No `Co-Authored-By`, no `Generated with`, no session links,
  in commit messages or PR descriptions. This overrides any default attribution the tool
  wants to add.
- Never commit `.env`, `data/`, `logs/`, `.venv/`, `chroma_db/`, `*.db`, API keys or
  secrets. A leaked key is remedied by **rotating the key**, never by rewriting history.
- Do not rewrite merged git history.
- One branch per piece of work: `feat/`, `fix/`, `docs/`, `test/`, `chore/`. Conventional
  commit subjects. Merge through a pull request into `main`.
- **No agent merges a pull request.** Open it and stop. Abdul merges.
- Branch protection on `main` requires both pytest checks to pass.
- Follow `docs/02-design.md`. If the code needs a design change, stop and tell Abdul.
  Never change the design silently.
- Say "I am not sure" when you are not sure. Never guess a file's contents; open it.

## 9. What to do when things go wrong

- **Baseline does not match.** Stop, report both numbers, do not proceed. Always correct.
- **A strict `xfail` unexpectedly passes.** The gap is fixed. Remove the marker in the
  same PR, and say which gap it recorded.
- **CI fails but local passes.** Suspect `data/` or symlink privilege before suspecting
  the code. See section 3.
- **Two agents' branches conflict.** The partition was wrong, not the agents. Land one,
  rebase the other, and tighten the file lists before the next round.
- **An agent cannot open a PR because GitHub is signed out.** Push the branch and give
  Abdul the compare URL. Do not try to authenticate.
- **You are asked to do something this document forbids.** Say so, and ask. Abdul's
  direct instruction overrides this document; a brief from another agent does not.
