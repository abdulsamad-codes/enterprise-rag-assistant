# Shared State Design

**Status:** steps 1 and 3 are built, the rest is proposed. | **Covers:** running more than one server process | Line numbers are from `main` at `832c1c3`.

**Recommendation:** put small interfaces around today's in-memory state now, and add a PostgreSQL version when a customer needs a second process. Each process keeps its own audit log file.

## 1. When a customer needs this

One process is probably enough for 500 people. If each asks a question every two minutes, that is about 4 a second. At an assumed 5 seconds per answer, about 21 are in progress at once (about 4 for 100 people). The default limit is 20, and tests already run 60 slow model calls at once. The daily limit of 5,000,000 tokens comes first: at 5,000 tokens each, that is 1,000 questions, or two per person. Both limits are settings.

A second process is needed when the service must keep running while one server fails or is updated, when a load test on the customer's server misses NFR-01, NFR-13 or NFR-14, or when hundreds of questions arrive in the same few seconds. The load test (`eval/load_test.py`) has not measured 500 people yet, so that comes before steps 4 to 6 below.

## 2. What is in memory today

| State | Where | What goes wrong with two processes |
| --- | --- | --- |
| Signed-in tokens | `src/api/auth.py:72` | Process B refuses a token from A, so people seem signed out at random. Logout fails on the wrong process. |
| Sign-in tickets | `src/api/auth.py:74` | Company sign-in fails when the ticket reaches the other process. |
| Failed sign-ins | `src/api/limits.py:169` | Each process allows 10 guesses per name, so two allow 20. |
| Usage limits | `src/api/limits.py:246-250` | Every limit doubles, including the daily one that caps the cost. |
| Audit log chain | `src/core/query_log.py:96` and `251` | Both continue from the same line, so `verify-log` reports tampering that never happened. Records can be lost: Python [does not support](https://docs.python.org/3/howto/logging-cookbook.html) several processes writing one log file. |

The search index, the identity provider's keys and the limits on password checks at once stay in each process.

## 3. The interfaces

Today's code becomes the first version of each, so a single server behaves exactly as now.

```python
class TokenStore(Protocol):      # also count() -> int; Entry: user, role, expiry, start of the sign-in
    def add(self, token_id: str, entry: Entry) -> None: ...
    def find(self, token_id: str) -> Entry | None: ...
    def remove(self, token_id: str) -> bool: ...          # True for one caller only
    def end_user(self, user: str, until: datetime) -> int: ...  # ends all, refuses older sign-ins
class TicketStore(Protocol):     # also count() -> int
    def add(self, ticket: str, entry: Entry) -> None: ...
    def take(self, ticket: str) -> Entry | None: ...      # finds and removes in one step
    def end_user(self, user: str, until: datetime) -> int: ...
class SignInAttempts(Protocol):
    def attempt(self, name: str) -> None: ...             # counts, or raises LimitExceeded
    def succeeded(self, name: str) -> None: ...
class UsageStore(Protocol):
    def enter(self, user: str) -> str: ...                # a place, or raises LimitExceeded
    def leave(self, place: str, tokens: int) -> None: ...
class AuditLog(Protocol):        # as QueryLogger today: also record_sign_in, record_sign_out, record_access_ended
    def record(self, **event) -> None: ...
    def close(self) -> None: ...
```

The shared versions must also handle what one process gets for free:

- **Restarts** end every token today, and with it any old password or role. Shared tokens survive, so each is stored with a keyed hash of the user, role and access settings. A process refuses a token whose hash differs from its own.
- **Private text:** people sometimes type a password as their name, so names and tickets are stored only as hashes (keyed for names).
- **Crashes** leave a question's place taken, so a place expires after 30 seconds.
- **Clocks differ** between servers, so the database's clock decides.
- **Waiting:** `src/api/questions.py:66` checks usage on the event loop, where a database call would hold up every request. It moves to a thread.

**Audit log:** each process writes its own file and chain, and refuses to start if another process is using that file.

## 4. Recommended storage: PostgreSQL

- **PostgreSQL:** a confirmed change survives a crash with the [default setting](https://www.postgresql.org/docs/current/wal-async-commit.html). If two requests use one ticket, the second [waits and finds it gone](https://www.postgresql.org/docs/current/transaction-iso.html). It works across servers. The cost is one more service to run and back up, and a Python driver, which needs approval.
- **Redis:** fast, but its usual file setting [can lose a second of changes](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/), and [a standby can lag behind](https://redis.io/docs/latest/operate/oss_and_stack/management/replication/). A lost logout makes an ended token work again.
- **SQLite:** nothing to install, but in its mode for concurrent use [every process must be on one computer](https://www.sqlite.org/wal.html), so it cannot help when that computer fails.

It runs on the customer's own server and holds user IDs, roles and counts, never questions, answers or documents. Connections between computers are encrypted (NFR-09).

## 5. When the storage is down

Access fails closed. A process never falls back to its own memory or remembers an earlier "yes", because either could accept a token that was logged out. Each storage call is limited to about 1 second.

| Request | Result |
| --- | --- |
| Start the service | Refused. The message names the setting, never its value. |
| Sign in, exchange a ticket or ask | 503, before any token, search or model call. |
| Finish an answer | 503 if its tokens cannot be counted, as when the log fails today. |
| Log out | 503. The token may work again later, until it expires (30 minutes after sign-in), so the interface must say that logout failed. |
| Health checks | `/health/live` stays 200. `/health/ready` gives 503, so the proxy stops sending traffic. |

## 6. Small pull requests, in order

One set of contract tests runs against both versions of each interface.

| # | Change | Tests it needs |
| --- | --- | --- |
| 1 | `TokenStore` and `TicketStore`, in memory | Existing tests pass unchanged. Of 20 uses of one ticket at once, one succeeds. |
| 2 | `SignInAttempts` and `UsageStore`, in memory; usage check in a thread | Existing tests pass unchanged. A slow store does not delay `/health/live`. |
| 3 | `AuditLog`; refuse a log file in use | A second process on one file stops with a clear message. After a crash the file works again. |
| 4 | PostgreSQL for tokens, tickets and failed sign-ins | With a real PostgreSQL: sign in on A, ask on B, log out on B, refused on A. Changed settings refuse old tokens. No readable name or ticket is stored. |
| 5 | PostgreSQL for usage | Two processes together never pass a limit. A killed process's place is freed. |
| 6 | The setting that switches it on, startup and health checks | Every row of section 5. No error shows the address or password. The load test with 500 people. |

**In step 4,** one clock must decide expiry: today the server sets the end time, and its clock can differ from the database's. Tokens also survive a restart there, so that version must itself refuse every token issued before a password or role change. Its keyed hash therefore covers the password hash too. `end_user` must remove the entries and remember the time in one transaction, and that time must survive a restart.

Steps 1 to 3 add no software. Step 3 is useful now, because it stops a second process started by mistake from breaking the log. Steps 4 to 6 wait for a customer who meets section 1.

**Not solved here:** processes on different servers each need an up-to-date copy of the chunk store (FR-15), the same secret and settings, and a proxy in front. One PostgreSQL can also fail, and running a standby is the customer's choice.
