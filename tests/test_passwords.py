"""Local passwords are stored only as Argon2id hashes (NFR-08)."""

import json
import threading
import time

import argon2
import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api import auth as auth_module
from src.api.app import create_app
from src.api.auth import MAX_CHECKS_AT_ONCE, TokenAuth
from src.api.limits import MAX_SIGN_INS_AT_ONCE, LimitExceeded, SignInLimiter
from src.api.passwords import hash_password, matches, require_strong_hash
from src.ingestion.chunking import Chunk
from tests.hashes import hashed

SECRET = "test-only-signing-secret-at-least-32-bytes"


def weaker(**change):
    settings = {"memory_cost": 19456, "time_cost": 2, "parallelism": 1, **change}
    return argon2.PasswordHasher(**settings).hash("test-password")


# --- hashing ---


def test_a_hash_uses_argon2id_with_at_least_the_required_settings():
    settings = argon2.extract_parameters(hash_password("test-password"))

    assert settings.type is argon2.Type.ID
    assert settings.memory_cost >= 19456
    assert settings.time_cost >= 2
    assert settings.parallelism >= 1


def test_the_same_password_gets_a_different_hash_each_time():
    assert hash_password("test-password") != hash_password("test-password")


@pytest.mark.parametrize("password", ["test-password", "پاس ورڈ", "x" * 1024])
def test_only_the_right_password_matches(password):
    stored = hash_password(password)

    assert matches(stored, password) is True
    assert matches(stored, password + "x") is False
    assert matches(stored, "") is False


# --- configuration ---


@pytest.mark.parametrize("stored", [
    "test-password",
    "",
    None,
    7,
    "$2b$12$abcdefghijklmnopqrstuuabcdefghijklmnopqrstuuabcdefghijk",
    "$argon2id$v=19$m=19456,t=2,p=1$",
])
def test_anything_but_an_argon2id_hash_is_refused(stored):
    with pytest.raises(ValueError):
        TokenAuth(SECRET, {"alice": (stored, "finance")})


@pytest.mark.parametrize("change", [
    {"memory_cost": 19455},
    {"time_cost": 1},
    {"type": argon2.Type.I},
    {"type": argon2.Type.D},
    {"salt_len": 8},
    {"hash_len": 16},
])
def test_a_hash_weaker_than_required_is_refused(change):
    require_strong_hash(weaker())
    with pytest.raises(ValueError):
        require_strong_hash(weaker(**change))


def test_a_cut_off_hash_is_refused():
    with pytest.raises(ValueError):
        require_strong_hash(hashed("test-password")[:-10])


def test_an_error_does_not_repeat_the_stored_value():
    with pytest.raises(ValueError) as error:
        TokenAuth(SECRET, {"alice": ("my-plain-password", "finance")})
    assert "my-plain-password" not in str(error.value)


def test_users_are_configured_with_a_hash(monkeypatch):
    monkeypatch.setenv("API_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    entry = {"password_hash": hashed("test-password"), "role": "finance"}
    monkeypatch.setenv("API_USERS_JSON", json.dumps({"alice": entry}))

    assert TokenAuth.from_env().login("alice", "test-password")


@pytest.mark.parametrize("keep_hash", [True, False])
def test_a_plain_password_in_the_settings_is_refused(monkeypatch, keep_hash):
    monkeypatch.setenv("API_TOKEN_SECRET", SECRET)
    monkeypatch.setenv("API_LOCAL_ACCOUNTS", "1")
    entry = {"password": "test-password", "role": "finance"}
    if keep_hash:
        entry["password_hash"] = hashed("test-password")
    monkeypatch.setenv("API_USERS_JSON", json.dumps({"alice": entry}))

    with pytest.raises(ValueError):
        TokenAuth.from_env()


# --- signing in ---


def test_the_hash_itself_is_not_a_password():
    stored = hashed("test-password")
    assert TokenAuth(SECRET, {"alice": (stored, "finance")}).login("alice", stored) is None


def test_an_unknown_name_costs_one_full_check(monkeypatch):
    strong = argon2.PasswordHasher(memory_cost=19456, time_cost=3, parallelism=1).hash("other")
    auth = TokenAuth(
        SECRET, {"alice": (hashed("test-password"), "finance"), "bob": (strong, "finance")}
    )
    checked = []
    monkeypatch.setattr(auth_module, "matches", lambda stored, _password: checked.append(stored) or True)

    # Even when the check itself says yes, an unknown name gets nothing.
    assert auth.login("nobody", "test-password") is None
    assert checked == [strong]


def test_only_a_few_passwords_are_checked_at_once(monkeypatch):
    auth = TokenAuth(SECRET, {"alice": (hashed("test-password"), "finance")})
    lock, running, most = threading.Lock(), [0], [0]

    def slow(_stored, _password):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        return True

    monkeypatch.setattr(auth_module, "matches", slow)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(auth.login("alice", "x"))) for _ in range(12)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert most[0] == MAX_CHECKS_AT_ONCE
    assert len(results) == 12 and all(results)


# --- too many sign-ins at the same moment ---


def test_sign_ins_beyond_the_limit_are_refused_until_one_finishes():
    now = [1000.0]
    limiter = SignInLimiter(clock=lambda: now[0])
    inside = [limiter.place() for _ in range(MAX_SIGN_INS_AT_ONCE)]
    for place in inside:
        place.__enter__()

    with pytest.raises(LimitExceeded) as first:
        limiter.place().__enter__()
    with pytest.raises(LimitExceeded) as second:
        limiter.place().__enter__()
    now[0] += 60
    with pytest.raises(LimitExceeded) as later:
        limiter.place().__enter__()

    # Only the first refusal in a minute is logged.
    assert [first.value.first, second.value.first, later.value.first] == [True, False, True]
    assert first.value.retry_after == 1
    inside[0].__exit__(None, None, None)
    with limiter.place():
        pass


def test_a_failed_sign_in_gives_its_place_back():
    limiter = SignInLimiter()
    for _ in range(MAX_SIGN_INS_AT_ONCE + 1):
        with pytest.raises(RuntimeError):
            with limiter.place():
                raise RuntimeError


@pytest.fixture
def path(tmp_path, monkeypatch):
    log = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(log))
    return log


class NoProvider:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


def api():
    return create_app(
        client_factory=NoProvider,
        chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
        auth=TokenAuth(SECRET, {"alice": (hashed("test-password"), "new_hire")}),
    )


def sign_in(client):
    return client.post("/auth/login", json={"username": "alice", "password": "test-password"})


def test_a_busy_service_refuses_and_records_without_using_up_attempts(path, monkeypatch):
    monkeypatch.setattr("src.api.limits.MAX_SIGN_INS_AT_ONCE", 0)
    with TestClient(api()) as client:
        # More than the ten failures allowed per name.
        replies = [sign_in(client) for _ in range(12)]

    assert {reply.status_code for reply in replies} == {429}
    assert replies[0].headers["Retry-After"] == "1"
    assert replies[0].json() == {"detail": "too many sign-in attempts, try again later"}
    event, = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert (event["user"], event["status"]) == ("alice", "busy")


def test_a_check_that_cannot_run_is_not_a_wrong_password(path, monkeypatch):
    def broken(_stored, _password):
        raise argon2.exceptions.VerificationError("Memory allocation error")

    monkeypatch.setattr(auth_module, "matches", broken)
    with TestClient(api()) as client:
        reply = sign_in(client)

    assert reply.status_code == 503
    assert reply.json() == {"detail": "service unavailable"}
    event, = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert event["status"] == "unavailable"


# --- the command ---


def typed(monkeypatch, *answers):
    remaining = list(answers)
    monkeypatch.setattr("getpass.getpass", lambda _prompt: remaining.pop(0))


def test_the_command_prints_a_hash_and_never_the_password(monkeypatch, capsys):
    typed(monkeypatch, "test-password", "test-password")

    assert cli.main(["hash-password"]) == 0

    shown = capsys.readouterr()
    assert matches(shown.out.strip(), "test-password")
    assert "test-password" not in shown.out + shown.err


@pytest.mark.parametrize("answers", [("one", "two"), ("", ""), ("x" * 1025, "x" * 1025)])
def test_the_command_refuses_a_password_that_could_not_be_used(monkeypatch, capsys, answers):
    typed(monkeypatch, *answers)

    assert cli.main(["hash-password"]) == 1

    shown = capsys.readouterr()
    assert shown.out == ""
    assert "error:" in shown.err
