"""Company sign-in from end to end: the real service, and a stand-in provider over real https (FR-16)."""

import json
import re
import shutil
import ssl
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from src.api.sign_in import OIDC_COOKIE
from tests.identity_provider import CLIENT_ID, CLIENT_SECRET, IdentityProvider, make_certificate
from tests.test_whole_system import (  # noqa: F401  (the fixtures are used by name)
    PATIENCE, University, loaded, provider, wait_until,
)

LIBRARY = "How many library books may students borrow?"
PHRASE = "What is the waiver committee phrase?"
SECRET = "silver heron"
GROUP_ROLES = [
    {"group": "grp-registry", "role": "registrar"},
    {"group": "grp-teachers", "role": "lecturer"},
    {"group": "grp-students", "role": "student"},
]
PEOPLE = {
    "ali": ["grp-students", "grp-football"],
    "hina": ["grp-registry"],
    "omar": ["grp-students", "grp-teachers"],
    "sana": ["grp-registry"],  # The local account "sana" is a student.
    "visitor": ["grp-football"],
    "crowded": None,
}


class CompanyUniversity(University):
    """A university whose people sign in at the stand-in provider."""

    def __init__(self, folder, provider, identity):
        super().__init__(folder, provider)
        self.identity, self.earlier = identity, 0
        self.settings |= {
            "OIDC_ISSUER": identity.address, "OIDC_CLIENT_ID": CLIENT_ID,
            "OIDC_CLIENT_SECRET": CLIENT_SECRET, "OIDC_GROUP_ROLES": json.dumps(GROUP_ROLES),
            "SSL_CERT_FILE": str(identity.certificate),
        }

    @property
    def address(self):
        return self._address

    @address.setter
    def address(self, value):
        """start() has chosen a port, and the provider must know the exact address."""
        self._address = value
        if "OIDC_UI_URL" in self.settings:
            return  # After a restart people use the same address, as behind a customer's proxy.
        # Without encryption the service accepts only this name.
        page = value.replace("127.0.0.1", "localhost")
        self.identity.returns_to = page + "/auth/oidc/callback"
        self.settings |= {"OIDC_REDIRECT_URI": self.identity.returns_to, "OIDC_UI_URL": page + "/"}

    # --- the way of a browser, one step at a time ---

    def get(self, path, **options):
        return httpx.get(self.address + path, timeout=PATIENCE, **options)

    def begin(self):
        """Return the provider's address for this sign-in, and the browser's cookie."""
        reply = self.get("/auth/oidc/start")
        assert reply.status_code == 303, reply.text
        return reply.headers["location"], reply.cookies.get(OIDC_COOKIE)

    def choose(self, address, person):
        """Sign in at the provider. Returns what it sends back through the browser."""
        reply = httpx.get(f"{address}&person={person}", timeout=PATIENCE, verify=self.identity.trust)
        assert reply.status_code == 302, reply.text
        return urlsplit(reply.headers["location"]).query

    def come_back(self, query, cookie):
        """Return what the chat page finds in its address."""
        cookies = {"Cookie": f"{OIDC_COOKIE}={cookie}"} if cookie else {}
        reply = self.get(f"/auth/oidc/callback?{query}", headers=cookies)
        assert reply.status_code == 303, reply.text
        assert reply.headers["location"].startswith(self.settings["OIDC_UI_URL"] + "?")
        return {k: v[0] for k, v in parse_qs(urlsplit(reply.headers["location"]).query).items()}

    def visit(self, person):
        address, cookie = self.begin()
        return self.come_back(self.choose(address, person), cookie)

    def redeem(self, ticket):
        return httpx.post(f"{self.address}/auth/ticket", json={"ticket": ticket}, timeout=PATIENCE)

    def company_sign_in(self, person):
        reply = self.redeem(self.visit(person)["ticket"])
        assert reply.status_code == 200, reply.text
        return reply.json()["token"]

    def who(self, token):
        return self.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).json()

    def all_records(self):
        return super().records() if self.log.exists() else []

    def records(self):
        return self.all_records()[self.earlier:]

    def events(self):
        """The records in short: who, what happened and why."""
        return [(r["user"], r.get("status"), r.get("reason")) for r in self.records()]


@pytest.fixture(scope="module")
def identity(tmp_path_factory):
    server = IdentityProvider(tmp_path_factory.mktemp("identity"), dict(PEOPLE))
    server.trust = ssl.create_default_context(cafile=server.certificate)
    yield server
    server.stop()


@pytest.fixture(scope="module")
def shared(loaded, tmp_path_factory, provider, identity):  # noqa: F811
    folder = tmp_path_factory.mktemp("shared") / "university"
    found = CompanyUniversity(shutil.copytree(loaded, folder), provider, identity)
    found.start()
    yield found
    found.kill()


@pytest.fixture
def service(shared, provider):  # noqa: F811
    """One running university for the tests that change nothing in it. Each sees only its own records."""
    provider.mode, shared.identity.down = "good", False
    provider.prompts.clear()
    shared.identity.returns_to = shared.settings["OIDC_REDIRECT_URI"]
    shared.earlier = len(shared.all_records())
    return shared


@pytest.fixture
def own(loaded, tmp_path, provider, identity):  # noqa: F811
    """A university of its own that is not started yet, for a test with other settings."""
    provider.mode, identity.down = "good", False
    found = CompanyUniversity(shutil.copytree(loaded, tmp_path / "university"), provider, identity)
    yield found
    found.kill()


def test_each_person_gets_the_access_of_their_group_and_nothing_more(service, provider):  # noqa: F811
    ali, hina, omar = (service.company_sign_in(name) for name in ("ali", "hina", "omar"))
    people = [service.who(token) for token in (ali, hina, omar)]
    # Omar is in two groups. The first one in the settings decides.
    assert [(p["user"], p["role"]) for p in people] == [
        ("ali", "student"), ("hina", "registrar"), ("omar", "lecturer"),
    ]
    assert all(p["company"] for p in people)

    assert "six library books" in service.ask(ali, LIBRARY).json()["answer"]
    assert SECRET not in service.ask(ali, PHRASE).text
    assert SECRET not in service.ask(omar, PHRASE).text
    assert not any(SECRET in prompt for prompt in provider.prompts)
    assert SECRET in service.ask(hina, PHRASE).json()["answer"]

    # A company user is never the local account of the same name.
    assert service.who(service.company_sign_in("sana"))["role"] == "registrar"
    assert service.who(service.sign_in("sana"))["role"] == "student"
    assert {r["user"] for r in service.records()} == {"oidc:ali", "oidc:hina", "oidc:omar", "oidc:sana", "sana"}
    assert service.cli("verify-log").returncode == 0


def test_whoever_may_not_sign_in_learns_nothing_and_the_log_knows_why(service):
    refused = {"error": "sign_in_failed"}
    assert [service.visit(who) for who in ("visitor", "crowded", "cancel")] == [refused] * 3
    wait_until(lambda: len(service.records()) == 3)
    assert service.events() == [
        ("oidc:visitor", "failed", "no_role"), ("oidc:crowded", "failed", "groups_missing"),
        (None, "failed", "refused_by_provider"),
    ]


def test_nothing_from_a_sign_in_works_twice_or_in_another_browser(service):
    refused = {"error": "sign_in_failed"}
    address, cookie = service.begin()
    _, stranger = service.begin()
    answer = service.choose(address, "hina")
    assert service.come_back(answer, None) == refused
    assert service.come_back(answer, stranger) == refused
    # The right browser still gets in, once.
    ticket = service.come_back(answer, cookie)["ticket"]
    assert service.come_back(answer, cookie) == refused
    assert [service.redeem(ticket).status_code for _ in range(2)] == [200, 401]
    wait_until(lambda: len(service.records()) == 5)
    assert [reason for _, _, reason in service.events()] == [
        "invalid_cookie", "invalid_state", "code_rejected", None, "invalid_ticket",
    ]


def test_an_outage_of_the_provider_stops_only_new_company_sign_ins(own, identity):
    identity.down = True
    own.start()  # It must start without the provider.
    service = own
    away = {"error": "sign_in_unavailable"}

    def start():
        reply = service.get("/auth/oidc/start")
        return {k: v[0] for k, v in parse_qs(urlsplit(reply.headers["location"]).query).items()}

    assert start() == away
    identity.down = False
    ali = service.company_sign_in("ali")  # Without a restart.
    address, cookie = service.begin()
    answer = service.choose(address, "hina")
    identity.down = True
    assert service.come_back(answer, cookie) == away
    assert service.ask(ali, LIBRARY).json()["found"] is True
    assert service.ask(service.sign_in("sana"), LIBRARY).json()["found"] is True
    assert service.get("/health/ready").status_code == 200


def test_a_provider_with_an_unknown_certificate_is_not_believed(own, tmp_path):
    (tmp_path / "other").mkdir()
    other, _ = make_certificate(tmp_path / "other")
    own.settings["SSL_CERT_FILE"] = str(other)
    own.start()
    reply = own.get("/auth/oidc/start")
    assert reply.headers["location"].endswith("?error=sign_in_unavailable")
    assert OIDC_COOKIE not in reply.cookies


def test_an_administrator_ends_a_company_user_and_every_open_sign_in(own):
    done = own.cli("admin-key")
    key, stored = re.findall(r":\s+(\S+)$", done.stdout, re.MULTILINE)
    own.settings["API_ADMIN_KEYS_JSON"] = json.dumps({"sara": stored})
    own.start()
    ali, local = own.company_sign_in("ali"), own.sign_in("sana")
    unused = own.visit("ali")["ticket"]
    address, cookie = own.begin()
    ended = httpx.post(
        f"{own.address}/admin/end-access", json={"user": "oidc:ali"}, timeout=PATIENCE,
        headers={"Authorization": f"Bearer {key}"},
    )
    assert ended.json() == {"user": "oidc:ali", "tokens": 1, "tickets": 1}
    assert own.ask(ali, LIBRARY).status_code == 401
    assert own.redeem(unused).status_code == 401
    # He had the provider's page open already.
    assert own.come_back(own.choose(address, "ali"), cookie) == {"error": "sign_in_failed"}
    assert own.events()[-1] == ("oidc:ali", "failed", "access_ended")
    assert own.ask(local, LIBRARY).status_code == 200


def test_a_sign_in_that_began_before_a_restart_can_still_finish(own):
    own.start()
    address, cookie = own.begin()
    answer = own.choose(address, "hina")
    own.kill()
    own.start()
    assert "ticket" in own.come_back(answer, cookie)


def test_no_secret_of_a_sign_in_is_written_anywhere(service):
    address, cookie = service.begin()
    answer = service.choose(address, "ali")
    ticket = service.come_back(answer, cookie)["ticket"]
    # The browser opens the chat page with the ticket in its address.
    service.get(f"/?ticket={ticket}")
    token = service.redeem(ticket).json()["token"]
    assert service.ask(token, LIBRARY).status_code == 200
    sent = parse_qs(answer)
    asked = parse_qs(urlsplit(address).query)
    written = service.log.read_text(encoding="utf-8") + service.output.read_text(encoding="utf-8", errors="replace")
    secrets = {
        "client secret": CLIENT_SECRET, "cookie": cookie, "ticket": ticket, "token": token,
        "code": sent["code"][0], "state": sent["state"][0], "nonce": asked["nonce"][0],
        "ID token": service.identity.id_tokens[-1],
    }
    assert [name for name, value in secrets.items() if value in written] == []
    assert not re.search(r"Traceback|ERROR", written)
