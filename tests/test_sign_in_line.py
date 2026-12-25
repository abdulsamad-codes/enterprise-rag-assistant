"""Sign-ins wait in a line instead of being refused at once.

Password sign-in and company sign-in each have their own places and their own line, so a flood
of false passwords cannot keep company users out. A line is bounded in length and in time, and
nobody in it holds a worker thread. Everything goes through the HTTP addresses, so these tests
do not depend on where the code lives.
"""

import asyncio
import json
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import argon2
import httpx
import pytest
import uvicorn
from anyio import to_thread

from src.api.app import create_app
from src.api.auth import MAX_CHECKS_AT_ONCE, TokenAuth
from src.api.limits import MAX_FAILED_SIGN_INS, MAX_SIGN_INS_AT_ONCE as PLACES, Limits
from src.ingestion.chunking import Chunk
from tests.hashes import hashed
from tests.test_oidc import Clock, Provider, new_client

SECRET = "test-only-signing-secret-at-least-32-bytes"
PASSWORD = "test-password"
LENGTH, WAIT = "LIMIT_SIGN_INS_WAITING", "LIMIT_SIGN_IN_WAIT_SECONDS"
TOO_MANY = {"detail": "too many sign-in attempts, try again later"}
UI = "https://chat.example.com/"
UNAVAILABLE = UI + "?error=sign_in_unavailable"
PEOPLE = [f"person{number}" for number in range(530)]
# Longer than any test may take, so nobody who is held gets free before the test says so.
HELD = 120


class Checks:
    """Stand in for the slow password check, and hold it for as long as a test needs."""

    def __init__(self):
        self.open = threading.Event()
        self.open.set()
        self.seconds = 0
        self.most = self._running = 0
        self.seen = []
        self._lock = threading.Lock()

    def verify(self, password):
        with self._lock:
            self._running += 1
            self.most = max(self.most, self._running)
            self.seen.append(password)
        try:
            # Ends by itself, so a broken test fails instead of hanging.
            self.open.wait(HELD)
            time.sleep(self.seconds)
        finally:
            with self._lock:
                self._running -= 1
        if password != PASSWORD:
            raise argon2.exceptions.VerifyMismatchError
        return True


@pytest.fixture
def checks(monkeypatch):
    # Replaced in the library, so it does not matter which of our modules calls it.
    held = Checks()
    monkeypatch.setattr(
        argon2.PasswordHasher, "verify", lambda _self, _stored, password: held.verify(password)
    )
    return held


@pytest.fixture(autouse=True)
def log(tmp_path, monkeypatch):
    path = tmp_path / "queries.jsonl"
    monkeypatch.setenv("QUERY_LOG_PATH", str(path))
    for name in (LENGTH, WAIT):
        monkeypatch.delenv(name, raising=False)
    return path


@pytest.fixture
def line(monkeypatch):
    # Nobody's wait is over during a test, unless the test asks for a short one.
    def configure(length, seconds=HELD):
        monkeypatch.setenv(LENGTH, str(length))
        monkeypatch.setenv(WAIT, str(seconds))

    return configure


def events(log):
    if not log.exists():
        return []
    return [json.loads(row) for row in log.read_text(encoding="utf-8").splitlines()]


class NoProvider:
    def generate(self, _prompt):
        raise AssertionError("the model must not be called")


def api(provider=None):
    stored = hashed(PASSWORD)
    company = {} if provider is None else {"oidc": new_client(provider, Clock()), "ui_url": UI}
    return create_app(
        client_factory=NoProvider,
        chunks=[Chunk("general/a.md#000", "general/a.md", "general", "holiday form")],
        auth=TokenAuth(
            SECRET, {name: (stored, "new_hire") for name in PEOPLE},
            company_sign_in=provider is not None,
        ),
        **company,
    )


@asynccontextmanager
async def service(checks, app=None):
    app = app or api()
    async with app.router.lifespan_context(app):
        # https, because the company sign-in cookie is only sent over an encrypted connection.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver", timeout=30
        ) as client:
            try:
                yield client
            finally:
                checks.open.set()


def sign_in(client, name, password=PASSWORD):
    return asyncio.create_task(
        client.post("/auth/login", json={"username": name, "password": password})
    )


async def settled(tasks):
    """Wait until no more replies arrive, and return the tasks that are still waiting."""
    # Several quiet moments in a row: on a busy computer the first replies can be late, and
    # people who are about to be refused would look as if they were waiting.
    before, quiet = -1, 0
    while quiet < 4:
        now = sum(task.done() for task in tasks)
        before, quiet = now, quiet + 1 if now == before else 0
        await asyncio.sleep(0.15)
    return [task for task in tasks if not task.done()]


async def answered(tasks, count):
    """Wait until this many people have a reply, however long a busy computer needs."""
    while sum(task.done() for task in tasks) < count:
        await asyncio.sleep(0.05)


async def fill(client, checks, waiting, people=PEOPLE):
    """Take every place and put this many people in the line behind them."""
    checks.open.clear()
    tasks = [sign_in(client, name) for name in people[:PLACES + waiting]]
    assert len(await settled(tasks)) == PLACES + waiting, "these people should all be waiting"
    return tasks


def finish(work):
    """Run a test, and end it with a failure if somebody waits for ever.

    Sooner than HELD, so nobody who is held can get free first.
    """
    async def limited():
        async with asyncio.timeout(HELD / 2):
            return await work

    return asyncio.run(limited())


def statuses(replies):
    return Counter(reply.status_code for reply in replies)


# --- waiting instead of being refused ---


def test_500_people_can_sign_in_at_the_same_moment(checks):
    checks.seconds = 0.005

    async def run():
        async with service(checks) as client:
            return await asyncio.gather(*(sign_in(client, name) for name in PEOPLE[:500]))

    assert statuses(finish(run())) == {200: 500}


def test_the_line_does_not_check_more_passwords_at_once(checks, line):
    line(100)
    checks.seconds = 0.005

    async def run():
        async with service(checks) as client:
            return await asyncio.gather(*(sign_in(client, name) for name in PEOPLE[:100]))

    assert statuses(finish(run())) == {200: 100}
    assert checks.most == MAX_CHECKS_AT_ONCE


def test_questions_and_health_checks_are_answered_while_the_line_is_full(checks, line):
    # More people than there are worker threads, so a waiting person must not hold one.
    line(100)

    async def run():
        async with service(checks) as client:
            token = (await sign_in(client, "person529")).json()["token"]
            waiting = await fill(client, checks, waiting=100)
            headers = {"Authorization": f"Bearer {token}"}
            async with asyncio.timeout(5):
                replies = [
                    await client.get("/health/live"),
                    await client.get("/health/ready"),
                    await client.post("/ask", json={"question": "zebra"}, headers=headers),
                ]
            assert not any(task.done() for task in waiting), "nobody was waiting"
            return replies

    assert [reply.status_code for reply in finish(run())] == [200, 200, 200]


# --- the line has an end ---


def test_a_full_line_refuses_the_next_person(checks, line):
    line(3)

    async def run():
        async with service(checks) as client:
            waiting = await fill(client, checks, waiting=3)
            async with asyncio.timeout(5):
                refused = await sign_in(client, "person100")
            checks.open.set()
            return refused, await asyncio.gather(*waiting)

    refused, others = finish(run())
    assert (refused.status_code, refused.json()) == (429, TOO_MANY)
    assert int(refused.headers["Retry-After"]) >= 1
    assert statuses(others) == {200: PLACES + 3}


def test_waiting_too_long_is_refused(checks, line):
    line(3, seconds=1)

    async def run():
        async with service(checks) as client:
            # Not fill(): its pause would hide a refusal that comes too early.
            checks.open.clear()
            inside = [sign_in(client, name) for name in PEOPLE[:PLACES]]
            await settled(inside)
            started = time.monotonic()
            # Nobody inside is finished before HELD, so only the time limit can end this.
            refused = await sign_in(client, "person100")
            waited = time.monotonic() - started
            checks.open.set()
            return refused, waited, await asyncio.gather(*inside)

    refused, waited, inside = finish(run())
    assert (refused.status_code, refused.json()) == (429, TOO_MANY)
    assert int(refused.headers["Retry-After"]) >= 1
    # Below the ten seconds that apply without the setting.
    assert 0.9 <= waited < 9
    assert statuses(inside) == {200: PLACES}


def test_refusals_of_a_full_line_are_quick_and_logged_once(checks, line, log):
    line(2)

    async def run():
        async with service(checks) as client:
            await fill(client, checks, waiting=2)
            started = time.monotonic()
            async with asyncio.timeout(10):
                replies = await asyncio.gather(*(sign_in(client, name) for name in PEOPLE[100:400]))
            return replies, time.monotonic() - started

    replies, seconds = finish(run())
    assert statuses(replies) == {429: 300}
    assert seconds < 3
    assert [event["status"] for event in events(log)].count("busy") == 1


def test_people_who_waited_too_long_are_logged_once(checks, line, log):
    line(50, seconds=1)

    async def run():
        async with service(checks) as client:
            # Not fill(): it needs quiet moments, and the wait may be over before they come.
            checks.open.clear()
            started = time.monotonic()
            tasks = [sign_in(client, name) for name in PEOPLE[:PLACES + 50]]
            await answered(tasks, 1)
            waited = time.monotonic() - started
            await answered(tasks, 50)
            checks.open.set()
            return waited, await asyncio.gather(*tasks)

    waited, replies = finish(run())
    assert waited >= 0.9, "nobody was waiting"
    assert statuses(replies) == {200: PLACES, 429: 50}
    assert Counter(event["status"] for event in events(log)) == {"success": PLACES, "busy": 1}


def test_a_person_who_gives_up_frees_the_place_and_is_not_checked(checks, line):
    line(1)

    async def run():
        # A real server, because only a real connection can be closed by the other side.
        async with real_server(checks) as (client, _server, _thread):
            inside = await fill(client, checks, waiting=0)
            leaving = sign_in(client, "person100", "password-of-the-one-who-left")
            assert await settled([leaving]), "this person should be waiting"
            leaving.cancel()
            async with asyncio.timeout(5):
                while True:
                    following = sign_in(client, "person101")
                    if await settled([following]):
                        break
            checks.open.set()
            return await asyncio.gather(*inside, following)

    assert statuses(finish(run())) == {200: PLACES + 1}
    assert "password-of-the-one-who-left" not in checks.seen


# --- the ten attempts for each name ---


def test_being_turned_away_does_not_use_up_attempts(checks, line):
    line(MAX_FAILED_SIGN_INS, seconds=1)

    async def run():
        async with service(checks) as client:
            checks.open.clear()
            inside = [sign_in(client, name) for name in PEOPLE[1:PLACES + 1]]
            await settled(inside)
            started = time.monotonic()
            tries = [sign_in(client, "person0") for _ in range(MAX_FAILED_SIGN_INS)]
            await answered(tries, 1)
            waited = time.monotonic() - started
            turned_away = await asyncio.gather(*tries)
            checks.open.set()
            await asyncio.gather(*inside)
            return waited, turned_away, await sign_in(client, "person0")

    waited, turned_away, afterwards = finish(run())
    assert waited >= 0.9, "these tries should all have waited"
    assert statuses(turned_away) == {429: MAX_FAILED_SIGN_INS}
    assert afterwards.status_code == 200


def test_a_name_without_attempts_left_is_refused_before_it_joins(checks, line):
    line(5)

    async def run():
        async with service(checks) as client:
            for _ in range(MAX_FAILED_SIGN_INS):
                assert (await sign_in(client, "person0", "wrong")).status_code == 401
            await fill(client, checks, waiting=0, people=PEOPLE[1:])
            async with asyncio.timeout(5):
                refused = await asyncio.gather(*(sign_in(client, "person0") for _ in range(20)))
            others = [sign_in(client, name) for name in PEOPLE[100:105]]
            return refused, len(await settled(others))

    refused, waiting = finish(run())
    assert statuses(refused) == {429: 20}
    # The rest of the fifteen minutes, not the second that a busy service asks for.
    assert all(int(reply.headers["Retry-After"]) > 60 for reply in refused)
    assert waiting == 5


def test_many_guesses_at_once_cannot_fill_the_line_with_one_name(checks, line):
    line(MAX_FAILED_SIGN_INS + 5)

    async def run():
        async with service(checks) as client:
            # Every place is taken first, so all the guesses have to join the line.
            people = await fill(client, checks, waiting=0, people=PEOPLE[1:])
            guesses = [sign_in(client, "person0", "wrong") for _ in range(30)]
            assert len(await settled(guesses)) == MAX_FAILED_SIGN_INS
            others = [sign_in(client, name) for name in PEOPLE[100:105]]
            assert len(await settled(others)) == 5, "there should be room for these people"
            people += others
            checks.open.set()
            return await asyncio.gather(*guesses), await asyncio.gather(*people)

    guesses, people = finish(run())
    assert statuses(guesses) == {401: MAX_FAILED_SIGN_INS, 429: 30 - MAX_FAILED_SIGN_INS}
    assert statuses(people) == {200: PLACES + 5}
    assert checks.seen.count("wrong") == MAX_FAILED_SIGN_INS


# --- what a reply or a log gives away ---


def visible(reply):
    headers = {name: value for name, value in reply.headers.items() if name != "x-request-id"}
    return reply.status_code, reply.content, headers


def test_unknown_and_known_names_wait_and_are_answered_alike(checks, line):
    line(2)

    async def run():
        async with service(checks) as client:
            inside = await fill(client, checks, waiting=0)
            pair = [sign_in(client, name, "wrong") for name in ("person100", "nobody")]
            assert len(await settled(pair)) == 2, "both names should be waiting"
            full = [await sign_in(client, name, "wrong") for name in ("person101", "no-one")]
            checks.open.set()
            await asyncio.gather(*inside)
            return await asyncio.gather(*pair), full

    waited, full = finish(run())
    assert [reply.status_code for reply in (*waited, *full)] == [401, 401, 429, 429]
    assert visible(waited[0]) == visible(waited[1])
    assert visible(full[0]) == visible(full[1])


@pytest.mark.parametrize("length, seconds, refused", [
    pytest.param(2, HELD, 3, id="the line is full"),
    pytest.param(5, 1, 5, id="the wait is too long"),
])
def test_passwords_of_waiting_people_are_never_shown(
    checks, line, log, caplog, capfd, length, seconds, refused
):
    # Apart, so it does not matter whether everyone arrives before the first wait is over.
    line(length, seconds=seconds)
    caplog.set_level("DEBUG")

    async def run():
        async with service(checks) as client:
            checks.open.clear()
            started = time.monotonic()
            tasks = [
                sign_in(client, name, f"private-{name}") for name in PEOPLE[:PLACES + 5]
            ]
            await answered(tasks, 1)
            waited = time.monotonic() - started
            await answered(tasks, refused)
            # The others are still inside or in the line, with their passwords.
            assert len(await settled(tasks)) == PLACES + 5 - refused
            checks.open.set()
            return waited, await asyncio.gather(*tasks)

    waited, replies = finish(run())
    if seconds == 1:
        assert waited >= 0.9, "nobody was waiting"
    # Those who were not turned away had a wrong password.
    assert statuses(replies) == {429: refused, 401: PLACES + 5 - refused}
    assert [event["status"] for event in events(log)].count("busy") == 1
    printed = capfd.readouterr()
    shown = [log.read_text(encoding="utf-8"), caplog.text, printed.out, printed.err]
    shown += [reply.text + str(reply.headers) for reply in replies]
    assert not any("private-" in text for text in shown)


# --- company sign-in has places and a line of its own ---


class HeldProvider(Provider):
    """A company provider that can be slow to check a code, for as long as a test needs."""

    def __init__(self):
        super().__init__()
        self.open = threading.Event()
        self.open.set()
        self.nonces = {}
        self._lock = threading.Lock()

    def __call__(self, request):
        if not request.url.path.endswith("/token"):
            return super().__call__(request)
        self.open.wait(HELD)
        code = parse_qs(request.content.decode())["code"][0]
        with self._lock:
            self.nonce = self.nonces[code]
            return super().__call__(request)


@pytest.fixture
def provider():
    held = HeldProvider()
    yield held
    held.open.set()


async def go_to_provider(client, provider, count):
    """Start this many company sign-ins, each in a browser of its own."""
    browsers = []
    for number in range(count):
        reply = await client.get("/auth/oidc/start")
        query = parse_qs(urlsplit(reply.headers["Location"]).query)
        code = f"code-{number}"
        provider.nonces[code] = query["nonce"][0]
        browsers.append((query["state"][0], code, reply.cookies["oidc_sign_in"]))
        client.cookies.clear()
    return browsers


def come_back(client, browser):
    state, code, cookie = browser
    return asyncio.create_task(client.get(
        "/auth/oidc/callback", params={"state": state, "code": code},
        headers={"Cookie": f"oidc_sign_in={cookie}"},
    ))


def signed_in(reply):
    return reply.status_code == 303 and reply.headers["Location"].startswith(UI + "?ticket=")


def test_a_full_password_line_does_not_delay_company_sign_in(checks, line, provider):
    line(3)

    async def run():
        async with service(checks, api(provider)) as client:
            browser, = await go_to_provider(client, provider, 1)
            passwords = await fill(client, checks, waiting=3)
            assert (await sign_in(client, "person100")).status_code == 429, "the line is not full"
            # The order is the proof, not the speed: company sign-in ends while everyone in the
            # password line is still held. Waiting for one of them would take until HELD.
            start = await client.get("/auth/oidc/start")
            back = await come_back(client, browser)
            assert not any(task.done() for task in passwords)
            return start, back

    start, back = finish(run())
    assert start.headers["Location"].startswith("https://login.example.com/")
    assert signed_in(back)


def test_a_full_company_line_does_not_delay_password_sign_in(checks, line, provider):
    line(3)

    async def run():
        async with service(checks, api(provider)) as client:
            browsers = await go_to_provider(client, provider, PLACES + 4)
            provider.open.clear()
            company = [come_back(client, browser) for browser in browsers[:-1]]
            assert len(await settled(company)) == PLACES + 3, "these people should all be waiting"
            full = await come_back(client, browsers[-1])
            async with asyncio.timeout(3):
                password = await sign_in(client, "person0")
            assert not any(task.done() for task in company)
            provider.open.set()
            return full, password, await asyncio.gather(*company)

    full, password, company = finish(run())
    assert full.headers["Location"] == UNAVAILABLE
    assert password.status_code == 200
    # Nobody who waited was refused.
    assert all(signed_in(reply) for reply in company)


def test_a_company_user_who_waits_too_long_returns_to_the_interface(checks, line, provider, log):
    line(2, seconds=1)

    async def run():
        async with service(checks, api(provider)) as client:
            browsers = await go_to_provider(client, provider, PLACES + 2)
            provider.open.clear()
            inside = [come_back(client, browser) for browser in browsers[:PLACES]]
            await settled(inside)
            started = time.monotonic()
            slow = await asyncio.gather(*(come_back(client, item) for item in browsers[PLACES:]))
            waited = time.monotonic() - started
            provider.open.set()
            await asyncio.gather(*inside)
            return slow, waited

    slow, waited = finish(run())
    assert [reply.headers["Location"] for reply in slow] == [UNAVAILABLE] * 2
    # Below the ten seconds that apply without the setting.
    assert 0.9 <= waited < 9
    assert [event["status"] for event in events(log)] == ["busy"]


def test_health_checks_are_answered_while_both_lines_are_full(checks, line, provider):
    # Together more people than there are worker threads.
    line(40)

    async def run():
        async with service(checks, api(provider)) as client:
            browsers = await go_to_provider(client, provider, PLACES + 40)
            await fill(client, checks, waiting=40)
            provider.open.clear()
            company = [come_back(client, browser) for browser in browsers]
            assert len(await settled(company)) == PLACES + 40, "these people should all be waiting"
            # One shared thread is enough if no sign-in holds any, waiting or not.
            to_thread.current_default_thread_limiter().total_tokens = 1
            try:
                async with asyncio.timeout(3):
                    return [await client.get("/health/live"), await client.get("/health/ready")]
            finally:
                provider.open.set()

    assert [reply.status_code for reply in finish(run())] == [200, 200]


# --- stopping the service ---


@asynccontextmanager
async def real_server(checks):
    server = uvicorn.Server(
        uvicorn.Config(api(), host="127.0.0.1", port=0, log_level="critical", lifespan="on")
    )
    # A daemon, so a server that never stops fails the test and does not block pytest.
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=30, trust_env=False,
            limits=httpx.Limits(max_connections=None),
        ) as client:
            yield client, server, thread
    finally:
        checks.open.set()
        server.should_exit = True
        await asyncio.to_thread(thread.join, 10)


def test_stopping_the_service_does_not_hang_while_people_wait(checks, line):
    line(5, seconds=3)

    async def arrived(server, count):
        while len(server.server_state.tasks) < count:
            await asyncio.sleep(0.01)

    async def run():
        async with real_server(checks) as (client, server, thread):
            checks.open.clear()
            inside = [sign_in(client, name) for name in PEOPLE[:PLACES]]
            await arrived(server, PLACES)
            waiting = [sign_in(client, name) for name in PEOPLE[100:105]]
            # As soon as they are there, so their wait cannot be over before the stop.
            await arrived(server, PLACES + 5)
            assert not any(task.done() for task in waiting), "these people should be waiting"
            server.should_exit = True
            # The server ends open requests before it tells the app, so each one must end alone.
            # Nobody inside is finished before HELD, so they cannot get a place instead.
            turned_away = await asyncio.gather(*waiting)
            checks.open.set()
            finished = await asyncio.gather(*inside)
            await asyncio.to_thread(thread.join, 20)
            return turned_away, finished, thread.is_alive()

    turned_away, finished, still_running = finish(run())
    assert statuses(turned_away) == {429: 5}
    assert statuses(finished) == {200: PLACES}
    assert not still_running


# --- the settings ---


def test_the_line_has_safe_defaults():
    limits = Limits.from_env()

    assert (limits.sign_ins_waiting, limits.sign_in_wait_seconds) == (500, 10)


def test_without_settings_the_line_holds_500(checks, monkeypatch):
    # Only the time is set, because a busy computer may need more than ten seconds for so many.
    monkeypatch.setenv(WAIT, str(HELD))

    async def run():
        async with service(checks) as client:
            checks.open.clear()
            tasks = [sign_in(client, name) for name in PEOPLE[:PLACES + 503]]
            await answered(tasks, 3)
            waiting = len(await settled(tasks))
            checks.open.set()
            return waiting, await asyncio.gather(*tasks)

    waiting, replies = finish(run())
    assert waiting == PLACES + 500
    assert statuses(replies) == {200: PLACES + 500, 429: 3}


@pytest.mark.parametrize("name", [LENGTH, WAIT])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "many", ""])
def test_a_wrong_setting_stops_startup_and_is_named(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError) as error:
        api()
    assert str(error.value) == f"{name} must be a whole number above 0"
