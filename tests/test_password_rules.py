"""Damaged hashes, equal work for every name, and which new passwords are accepted (NFR-08)."""

import base64
import json

import argon2
import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.app import create_app
from src.api.auth import TokenAuth
from src.api.passwords import matches
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"
PASSWORD = "test-password"


# --- a damaged hash ---


def loose_end(stored):
    """Change only the unused bits of the last letter, which Argon2 refuses to read."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    return stored[:-1] + letters[letters.index(stored[-1]) + 1]


def in_salt(change):
    def damage(stored):
        head, salt, digest = stored.rsplit("$", 2)
        return f"{head}${change(salt)}${digest}"
    return damage


# Each of these still looks like a hash, but no password can be checked with it as it stands.
DAMAGE = {
    "newline at the end": lambda stored: stored + "\n",
    "space at the end": lambda stored: stored + " ",
    "zero byte at the end": lambda stored: stored + "\0",
    "line break inside": lambda stored: stored[:60] + "\n" + stored[60:],
    "wrong letters in the hash": lambda stored: stored[:-3] + "!!!",
    "wrong letters in the salt": in_salt(lambda salt: salt[:-3] + "!!!"),
    "last letter changed": loose_end,
    "last letter of the salt changed": in_salt(loose_end),
    "one letter too many": lambda stored: stored + "A",
    "padding": lambda stored: stored + "=",
    "zero before a number": lambda stored: stored.replace("m=", "m=0"),
    "space in a number": lambda stored: stored.replace("t=", "t= "),
    "digit of another alphabet": lambda stored: stored.replace("t=2", "t=\u0662"),
    "settings in another order": lambda stored: stored.replace("m=19456,t=2", "t=2,m=19456"),
    "no thread": lambda stored: stored.replace("p=1", "p=0"),
}
damaged = pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())


@damaged
def test_a_damaged_hash_stops_the_start(damage):
    stored = damage(hashed(PASSWORD))
    assert stored != hashed(PASSWORD)

    with pytest.raises(ValueError) as error:
        TokenAuth(SECRET, {"alice": (stored, "finance")})

    # Exactly this type: a UnicodeError is a ValueError too, and it repeats the value.
    assert type(error.value) is ValueError
    assert hashed(PASSWORD)[-20:-5] not in str(error.value)


def test_one_damaged_hash_among_good_ones_stops_the_start():
    with pytest.raises(ValueError):
        TokenAuth(SECRET, {
            "alice": (hashed(PASSWORD), "finance"),
            "bob": (hashed("other-password") + "\n", "hr"),
        })


@pytest.mark.parametrize("stored", [
    hashed(PASSWORD) + "\n",
    argon2.PasswordHasher(memory_cost=19456, time_cost=3, parallelism=1).hash(PASSWORD),
    "zebra-elephant",
    "",
], ids=["damaged", "other settings", "plain password", "empty"])
def test_a_refused_hash_says_how_to_make_a_good_one(monkeypatch, stored):
    monkeypatch.setenv("API_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    monkeypatch.setenv(
        "API_USERS_JSON", json.dumps({"walrus": {"password_hash": stored, "role": "finance"}})
    )

    with pytest.raises(ValueError) as error:
        TokenAuth.from_env()

    message = str(error.value)
    assert message.startswith("API_USERS_JSON")
    assert '"python -m src.cli hash-password"' in message
    assert "walrus" not in message
    # Any piece of the value is too much, not only the whole of it.
    assert not any(stored[n:n + 8] in message for n in range(len(stored) - 7))


def another_digest(stored):
    """A well-formed hash of something else. Nothing can tell that it is not the right one."""
    head, _digest = stored.rsplit("$", 1)
    return head + "$" + base64.b64encode(bytes(32)).decode().rstrip("=")


class NoProvider:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


@pytest.mark.parametrize(
    "damage", [*DAMAGE.values(), another_digest], ids=[*DAMAGE.keys(), "another hash"]
)
def test_the_reply_never_shows_whether_a_name_exists(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("QUERY_LOG_PATH", str(tmp_path / "queries.jsonl"))
    try:
        auth = TokenAuth(SECRET, {
            "alice": (damage(hashed(PASSWORD)), "new_hire"),
            "bob": (hashed(PASSWORD), "new_hire"),
        })
    except ValueError:
        return  # The service does not start, so there is no reply to compare.
    chunks = [Chunk("general/a.md#000", "general/a.md", "general", "holiday form")]
    with TestClient(create_app(client_factory=NoProvider, chunks=chunks, auth=auth)) as client:
        replies = {
            name: client.post("/auth/login", json={"username": name, "password": "wrong"})
            for name in ("alice", "bob", "nobody")
        }

    seen = {name: (reply.status_code, reply.json()) for name, reply in replies.items()}
    assert seen["alice"] == seen["bob"] == seen["nobody"]
    assert seen["nobody"][0] == 401


# --- the same work for every name ---


def made_with(**change):
    settings = {"memory_cost": 19456, "time_cost": 2, "parallelism": 1, **change}
    return argon2.PasswordHasher(**settings).hash(PASSWORD)


OTHER_SETTINGS = {
    "more passes": {"time_cost": 3},
    "more memory": {"memory_cost": 38912},
    "more threads": {"parallelism": 2},
    "longer salt": {"salt_len": 24},
    "longer hash": {"hash_len": 48},
}
other_settings = pytest.mark.parametrize(
    "change", OTHER_SETTINGS.values(), ids=OTHER_SETTINGS.keys()
)


def work_for(auth, name, monkeypatch):
    """Return the settings of every Argon2 check that one failed sign-in causes."""
    done = []

    def verify(_hasher, stored, _password):
        done.append(argon2.extract_parameters(stored))
        raise argon2.exceptions.VerifyMismatchError

    with monkeypatch.context() as patch:
        # At the library, so it counts whichever way our own code gets there.
        patch.setattr(argon2.PasswordHasher, "verify", verify)
        assert auth.login(name, "wrong") is None
    return done


@pytest.mark.parametrize("first", ["ours", "other"])
@pytest.mark.parametrize(
    "change", [{}, *OTHER_SETTINGS.values()], ids=["no change", *OTHER_SETTINGS.keys()]
)
def test_every_name_causes_the_same_work(monkeypatch, change, first):
    entries = [("alice", (hashed(PASSWORD), "hr")), ("bob", (made_with(**change), "hr"))]
    try:
        auth = TokenAuth(SECRET, dict(entries if first == "ours" else reversed(entries)))
    except ValueError:
        assert change, "hashes with the same settings must be accepted"
        return  # The service does not start, so there is nothing to compare.

    unknown = work_for(auth, "nobody", monkeypatch)
    assert len(unknown) == 1
    assert work_for(auth, "alice", monkeypatch) == unknown
    assert work_for(auth, "bob", monkeypatch) == unknown


@other_settings
def test_only_a_hash_with_exactly_our_settings_is_accepted(change):
    TokenAuth(SECRET, {"alice": (made_with(), "hr")})
    with pytest.raises(ValueError):
        TokenAuth(SECRET, {"alice": (made_with(**change), "hr")})


# --- choosing a password ---


@pytest.fixture
def choose(monkeypatch, capsys):
    """Type a password twice into the command. Returns the exit code, the output and the error."""
    def run(password):
        monkeypatch.setattr("getpass.getpass", lambda _prompt: password)
        code = cli.main(["hash-password"])
        shown = capsys.readouterr()
        return code, shown.out, shown.err
    return run


@pytest.mark.parametrize("password", [
    "a",
    "greyboa",
    "greyboatsatnoo",
    "Gr3y!b0at$&No0",
    # 14 letters, but 26 bytes.
    "\u0646\u06cc\u0644\u06cc \u06a9\u0634\u062a\u06cc \u067e\u0627\u0646\u06cc",
], ids=["1", "7", "14", "14 of every kind", "14 in Urdu"])
def test_a_password_under_15_characters_is_refused(choose, password):
    assert len(password) < 15

    code, out, error = choose(password)

    assert (code, out) == (1, "")
    assert "15" in error
    # A single letter is in every message.
    assert len(password) == 1 or password not in error


@pytest.mark.parametrize("password", [
    "password1234567",
    "PASSWORD1234567",
    "P@ssw0rd1234567",
    "passwordpassword",
    "Administrator2026!",
    "Thalven-Password-2026",
    "welcome to thalven",
    "123456789012345",
    "aaaaaaaaaaaaaaa",
    "abcabcabcabcabc",
    "qwertyuiopasdfghjkl",
])
def test_a_password_that_is_guessed_first_is_refused(choose, password):
    assert len(password) >= 15

    code, out, error = choose(password)

    assert (code, out) == (1, "")
    # The reason must be given, and it is not the length.
    assert "guess" in error and "15" not in error
    assert password not in error


@pytest.mark.parametrize("password", [
    "greyboatsatnoon",
    "seven grey boats at noon",
    "902741863550917",
    # A common word inside a longer password is allowed: only the whole password counts.
    "my password is a grey boat",
    "\u0633\u0627\u062a \u0646\u06cc\u0644\u06cc \u06a9\u0634\u062a\u06cc\u0627\u06ba \u062f\u0631\u06cc\u0627 \u0645\u06cc\u06ba",
    "x9" + "\U0001f6a3" + "Kq2-vT7_mLw4z",
], ids=["15 letters", "words", "digits", "common word inside", "Urdu", "mixed"])
def test_a_long_password_needs_no_special_kinds_of_characters(choose, password):
    assert len(password) >= 15

    code, out, _error = choose(password)

    assert code == 0
    assert matches(out.strip(), password)


def test_two_different_passwords_are_refused(monkeypatch, capsys):
    # Both are good, so only the difference can be the reason.
    answers = ["seven grey boats at noon", "seven grey goats at noon"]
    monkeypatch.setattr("getpass.getpass", lambda _prompt: answers.pop(0))

    assert cli.main(["hash-password"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert "differ" in shown.err
    assert "noon" not in shown.err
