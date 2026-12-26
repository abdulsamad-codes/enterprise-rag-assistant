"""Where signed-in tokens and sign-in tickets are kept (docs/08-shared-state-design.md, step 1).

The contract tests use only the interface, so a PostgreSQL version runs the same ones: add it
to TOKEN_STORES and TICKET_STORES. The tests after them are about the in-memory version, and
about TokenAuth using whatever store it is given.
"""

import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from importlib import import_module
from threading import Barrier

import jwt
import pytest

from src.api.auth import AUDIENCE, ISSUER, TICKET_TIME, TOKEN_TIME, TokenAuth
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"
AT_ONCE = 20
# A race does not show every time, so each one is repeated.
ROUNDS = 50
# Seconds. Only a test that fails waits this long.
PATIENCE = 30


def part(name):
    # Imported by each test, so that every test fails by itself while the module is missing.
    return getattr(import_module("src.api.token_store"), name)


def utc_now():
    return datetime.now(timezone.utc)


def entry(user="alice", role="new_hire", lasts=timedelta(minutes=5)):
    return part("Entry")(user, role, utc_now() + lasts)


def expired(user="alice"):
    return entry(user, lasts=timedelta(seconds=-1))


@pytest.fixture
def busy_threads():
    """Switch between threads as often as possible, so that a race shows."""
    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    yield
    sys.setswitchinterval(before)


def all_at_once(action, values):
    """Run action(value) for every value in its own thread, all starting together."""
    values = list(values)
    start = Barrier(len(values))

    def run(value):
        start.wait(PATIENCE)
        return action(value)

    with ThreadPoolExecutor(len(values)) as pool:
        return list(pool.map(run, values))


# --- the contract: every version of the stores must pass these ---


TOKEN_STORES = {"memory": lambda: part("InMemoryTokenStore")()}
TICKET_STORES = {"memory": lambda: part("InMemoryTicketStore")()}


@pytest.fixture(params=TOKEN_STORES)
def tokens(request):
    return TOKEN_STORES[request.param]()


@pytest.fixture(params=TICKET_STORES)
def tickets(request):
    return TICKET_STORES[request.param]()


@pytest.mark.parametrize("user", ["alice", "oidc:O'Brien; --", "oidc:علی احمد"])
def test_a_token_is_found_until_it_is_removed(tokens, user):
    kept = entry(user, "finance")
    tokens.add("token-1", kept)

    # Finding does not use it up.
    assert tokens.find("token-1") == kept
    assert tokens.find("token-1") == kept
    assert tokens.remove("token-1") is True
    assert tokens.find("token-1") is None


def test_an_unknown_token_is_not_found_or_removed(tokens):
    tokens.add("token-1", entry())

    for unknown in ("token-2", "TOKEN-1", "token-", ""):
        assert tokens.find(unknown) is None
        assert tokens.remove(unknown) is False
    assert tokens.count() == 1


def test_removing_a_token_keeps_the_users_other_tokens(tokens):
    laptop, phone = entry(), entry()
    tokens.add("laptop", laptop)
    tokens.add("phone", phone)

    tokens.remove("laptop")

    assert tokens.find("phone") == phone


def test_an_expired_token_is_refused(tokens):
    tokens.add("old", expired())

    assert tokens.find("old") is None


def test_expired_tokens_are_not_kept(tokens):
    live = entry()
    tokens.add("live", live)
    for number in range(5):
        tokens.add(f"old-{number}", expired())

    tokens.add("new", entry())

    assert tokens.count() == 2
    assert tokens.find("live") == live


def test_of_many_removals_at_once_one_succeeds(tokens, busy_threads):
    for number in range(ROUNDS):
        token_id = f"token-{number}"
        tokens.add(token_id, entry())
        results = all_at_once(tokens.remove, [token_id] * AT_ONCE)
        assert results.count(True) == 1
        assert results.count(False) == AT_ONCE - 1


def test_tokens_added_at_once_are_all_kept(tokens, busy_threads):
    # Forgetting expired tokens must not lose one that another thread is adding.
    for number in range(ROUNDS):
        ids = [f"{number}-{place}" for place in range(AT_ONCE)]
        all_at_once(lambda token_id: tokens.add(token_id, entry()), ids)
        assert [token_id for token_id in ids if tokens.find(token_id) is None] == []


@pytest.mark.parametrize("user", ["oidc:user-1", "oidc:O'Brien; --", "oidc:علی احمد"])
def test_a_ticket_works_once(tickets, user):
    kept = entry(user, "finance")
    tickets.add("ticket-1", kept)

    assert tickets.take("ticket-1") == kept
    assert tickets.take("ticket-1") is None
    assert tickets.count() == 0


def test_an_unknown_ticket_uses_up_nothing(tickets):
    kept = entry()
    tickets.add("ticket-1", kept)

    for unknown in ("ticket-2", "TICKET-1", "ticket-", ""):
        assert tickets.take(unknown) is None
    assert tickets.take("ticket-1") == kept


def test_an_expired_ticket_is_refused_and_not_kept(tickets):
    tickets.add("old", expired())

    assert tickets.take("old") is None
    assert tickets.count() == 0


def test_expired_tickets_are_not_kept(tickets):
    live = entry()
    tickets.add("live", live)
    for number in range(5):
        tickets.add(f"old-{number}", expired())

    tickets.add("new", entry())

    assert tickets.count() == 2
    assert tickets.take("live") == live


def test_of_many_uses_of_one_ticket_at_once_one_succeeds(tickets, busy_threads):
    for number in range(ROUNDS):
        ticket, kept = f"ticket-{number}", entry()
        tickets.add(ticket, kept)
        results = all_at_once(tickets.take, [ticket] * AT_ONCE)
        assert results.count(kept) == 1
        assert results.count(None) == AT_ONCE - 1


def test_tickets_added_at_once_are_all_kept(tickets, busy_threads):
    for number in range(ROUNDS):
        names = [f"{number}-{place}" for place in range(AT_ONCE)]
        all_at_once(lambda ticket: tickets.add(ticket, entry()), names)
        assert [ticket for ticket in names if tickets.take(ticket) is None] == []


# --- the in-memory version: its clock can be set, so the exact moment is tested here ---


@pytest.mark.parametrize("name, use", [("InMemoryTokenStore", "find"), ("InMemoryTicketStore", "take")])
def test_an_entry_ends_exactly_at_its_expiry(name, use):
    now = [utc_now()]
    store = part(name)(now=lambda: now[0])
    ends = now[0] + timedelta(minutes=5)
    for key in ("before", "at"):
        store.add(key, part("Entry")("alice", "new_hire", ends))

    now[0] = ends - timedelta(microseconds=1)
    assert getattr(store, use)("before") is not None
    now[0] = ends
    assert getattr(store, use)("at") is None


# --- TokenAuth without a store: as today ---


def new_auth(**settings):
    return TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}, company_sign_in=True, **settings)


def claims_of(token):
    return jwt.decode(token, SECRET, algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER)


def test_without_a_store_each_token_auth_keeps_its_own():
    # Stores created once as a default value would be shared by accident.
    first, second = new_auth(), new_auth()
    token, ticket = first.login("alice", "test-password"), first.issue_ticket("user-1", "finance")

    assert (second.live_tokens(), second.waiting_tickets()) == (0, 0)
    with pytest.raises(ValueError):
        second.verify(token)
    with pytest.raises(ValueError):
        second.redeem(ticket)
    assert first.verify(token) == "new_hire"
    assert first.redeem(ticket) == ("user-1", "finance")


def test_without_a_store_one_ticket_used_many_times_at_once_works_once(busy_threads):
    auth = new_auth()

    def redeem(ticket):
        try:
            return auth.redeem(ticket)
        except ValueError:
            return None

    for _ in range(ROUNDS):
        results = all_at_once(redeem, [auth.issue_ticket("user-1", "finance")] * AT_ONCE)
        assert results.count(("user-1", "finance")) == 1
        assert results.count(None) == AT_ONCE - 1


# --- TokenAuth with a store ---


class Tokens(dict):
    """A second token store, so TokenAuth can rely on the interface only.

    Being a dict, it counts as false while empty. TokenAuth must use it all the same.
    """

    def add(self, token_id, kept):
        self[token_id] = kept

    def find(self, token_id):
        return self.get(token_id)

    def remove(self, token_id):
        return self.pop(token_id, None) is not None

    def count(self):
        return len(self)


class Tickets(dict):
    """A second ticket store."""

    def add(self, ticket, kept):
        self[ticket] = kept

    def take(self, ticket):
        return self.pop(ticket, None)

    def count(self):
        return len(self)


def test_two_services_with_one_store_accept_each_others_tokens():
    shared = Tokens()
    first, second = new_auth(tokens=shared), new_auth(tokens=shared)
    token = first.login("alice", "test-password")

    assert second.identify(token) == ("alice", "new_hire")
    assert second.live_tokens() == 1
    assert second.logout(token) == "alice"

    for auth in (first, second):
        with pytest.raises(ValueError):
            auth.identify(token)
        with pytest.raises(ValueError):
            auth.logout(token)


def test_two_services_with_one_store_use_a_ticket_once():
    shared = Tickets()
    first, second = new_auth(tickets=shared), new_auth(tickets=shared)
    ticket = first.issue_ticket("user-1", "finance")

    assert second.waiting_tickets() == 1
    assert second.redeem(ticket) == ("user-1", "finance")
    for auth in (first, second):
        with pytest.raises(ValueError):
            auth.redeem(ticket)


def test_the_store_gets_the_user_role_and_expiry_but_never_the_token():
    tokens, tickets = Tokens(), Tickets()
    now = utc_now()
    auth = new_auth(tokens=tokens, tickets=tickets, now=lambda: now)

    token = auth.login("alice", "test-password")
    ticket = auth.issue_ticket("user-1", "finance")

    # The token's ID cannot sign anybody in without the secret, so a copy of the store is no key.
    assert tokens == {claims_of(token)["jti"]: ("alice", "new_hire", now + TOKEN_TIME, now)}
    assert tickets == {ticket: ("user-1", "finance", now + TICKET_TIME, now)}


@pytest.mark.parametrize("change", [{"user": "bob"}, {"role": "finance"}])
def test_a_token_that_differs_from_the_store_is_refused(change):
    tokens = Tokens()
    auth = new_auth(tokens=tokens)
    token = auth.login("alice", "test-password")
    (token_id, kept), = tokens.items()
    tokens[token_id] = kept._replace(**change)

    for use in (auth.identify, auth.verify, auth.logout):
        with pytest.raises(ValueError):
            use(token)


class StoreDown(Exception):
    """What a shared store could raise when its database cannot be reached."""


class Broken:
    """A store that cannot be reached."""

    def fail(self, *_args):
        raise StoreDown

    add = find = remove = take = count = fail


def test_nobody_gets_in_while_the_store_is_down():
    # Not reported as a bad token, and never answered from memory instead.
    tokens, tickets = Tokens(), Tickets()
    working = new_auth(tokens=tokens, tickets=tickets)
    token, ticket = working.login("alice", "test-password"), working.issue_ticket("user-1", "finance")
    assert working.identify(token) == ("alice", "new_hire")

    down = new_auth(tokens=Broken(), tickets=Broken())
    for action in (
        lambda: down.login("alice", "test-password"),
        lambda: down.issue("user-1", "finance"),
        lambda: down.identify(token),
        lambda: down.logout(token),
        lambda: down.issue_ticket("user-1", "finance"),
        lambda: down.redeem(ticket),
    ):
        with pytest.raises(StoreDown):
            action()


def test_a_token_accepted_before_is_refused_once_the_store_is_down(monkeypatch):
    tokens = Tokens()
    auth = new_auth(tokens=tokens)
    token = auth.login("alice", "test-password")
    assert auth.identify(token) == ("alice", "new_hire")

    monkeypatch.setattr(tokens, "find", Broken().fail)

    with pytest.raises(StoreDown):
        auth.identify(token)


def test_one_slow_lookup_does_not_hold_up_another():
    # A database call takes time. One lock around it would make every request wait in a line.
    both_inside = Barrier(2)

    class Slow(Tokens):
        def find(self, token_id):
            both_inside.wait(PATIENCE)
            return super().find(token_id)

    auth = new_auth(tokens=Slow())
    token = auth.login("alice", "test-password")

    assert all_at_once(auth.identify, [token, token]) == [("alice", "new_hire")] * 2
