"""Sign-in through the customer's identity provider (FR-16). The provider is faked: no network."""

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from src.api.auth import AUDIENCE, TokenAuth
from src.api.oidc import OidcClient, OidcSettings, ProviderUnavailable, SignInRefused
from tests.hashes import hashed

ISSUER = "https://login.example.com/tenant"
CLIENT_ID = "rag-client"
CLIENT_SECRET = "test-client-secret"
REDIRECT = "https://rag.example.com/auth/oidc/callback"
COOKIE_SECRET = "test-only-signing-secret-at-least-32-bytes"
GROUPS = (("grp-hr", "hr"), ("grp-finance", "finance"), ("grp-new", "new_hire"))

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def settings(**changes):
    values = dict(
        issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
        redirect_uri=REDIRECT, group_roles=GROUPS,
    )
    return OidcSettings(**{**values, **changes})


def public(key, kid):
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig"}


class Provider:
    """A fake identity provider that behaves correctly unless a test changes it."""

    def __init__(self):
        self.metadata = {
            "issuer": ISSUER,
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/token",
            "jwks_uri": ISSUER + "/keys",
        }
        self.keys = [public(KEY, "key-1")]
        self.key, self.kid, self.algorithm = KEY, "key-1", "RS256"
        self.claims = {}
        self.drop = ()
        self.reply = None
        self.down = ()
        self.calls = []
        self.nonce = None

    def id_token(self):
        now = datetime.now(timezone.utc)
        claims = {
            "iss": ISSUER, "aud": CLIENT_ID, "sub": "user-1", "nonce": self.nonce,
            "iat": now, "exp": now + timedelta(minutes=5), "groups": ["grp-finance"], **self.claims,
        }
        for name in self.drop:
            del claims[name]
        return jwt.encode(claims, self.key, algorithm=self.algorithm, headers={"kid": self.kid})

    def __call__(self, request):
        path = request.url.path.removeprefix("/tenant")
        self.calls.append((path, request))
        if path in self.down:
            raise httpx.ConnectError("private network details", request=request)
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.metadata)
        if path == "/keys":
            return httpx.Response(200, json={"keys": self.keys})
        assert path == "/token"
        return self.reply or httpx.Response(200, json={"id_token": self.id_token()})

    def count(self, path):
        return sum(called == path for called, _ in self.calls)


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def provider():
    return Provider()


@pytest.fixture
def clock():
    return Clock()


def new_client(provider, clock, **changes):
    http = httpx.Client(transport=httpx.MockTransport(provider))
    return OidcClient(settings(**changes), COOKIE_SECRET, http=http, now=clock)


@pytest.fixture
def client(provider, clock):
    return new_client(provider, clock)


def start(client, provider):
    """Start a sign-in and return the cookie and the state, as the browser would carry them."""
    url, cookie = client.start()
    query = parse_qs(urlsplit(url).query)
    provider.nonce = query["nonce"][0]
    return cookie, query["state"][0]


def finish(client, provider):
    cookie, state = start(client, provider)
    return client.finish(cookie=cookie, state=state, code="code-1")


def refused(client, provider):
    with pytest.raises(SignInRefused) as error:
        finish(client, provider)
    return error.value.reason


# --- starting ---


def test_start_sends_the_browser_to_the_provider(client):
    url, _cookie = client.start()

    address, query = url.split("?")[0], parse_qs(urlsplit(url).query)
    assert address == ISSUER + "/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT]
    assert "openid" in query["scope"][0].split()
    assert query["code_challenge_method"] == ["S256"]
    assert CLIENT_SECRET not in url


def test_every_start_uses_new_random_values(client):
    first, second = (parse_qs(urlsplit(client.start()[0]).query) for _ in range(2))
    for name in ("state", "nonce", "code_challenge"):
        assert first[name] != second[name]
        assert len(first[name][0]) >= 32


# --- a correct sign-in ---


def test_a_member_of_a_listed_group_gets_its_role(client, provider):
    assert finish(client, provider) == ("user-1", "finance")


def test_the_code_is_exchanged_with_the_secret_and_the_matching_verifier(client, provider):
    url, cookie = client.start()
    query = parse_qs(urlsplit(url).query)
    provider.nonce = query["nonce"][0]
    client.finish(cookie=cookie, state=query["state"][0], code="code-1")

    request = next(request for path, request in provider.calls if path == "/token")
    sent = parse_qs(request.content.decode())
    challenge = base64.urlsafe_b64encode(hashlib.sha256(sent["code_verifier"][0].encode()).digest())
    assert challenge.rstrip(b"=").decode() == query["code_challenge"][0]
    assert sent["grant_type"] == ["authorization_code"]
    assert sent["code"] == ["code-1"]
    assert sent["redirect_uri"] == [REDIRECT]
    basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {basic}"
    assert "client_secret" not in sent


def test_special_characters_in_the_secret_are_encoded(provider, clock):
    finish(new_client(provider, clock, client_secret="a:b%c d"), provider)
    request = next(request for path, request in provider.calls if path == "/token")
    basic = base64.b64encode(f"{CLIENT_ID}:a%3Ab%25c+d".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {basic}"


def test_an_unsupported_way_to_prove_who_we_are_is_an_outage(client, provider):
    provider.metadata["token_endpoint_auth_methods_supported"] = ["private_key_jwt"]
    with pytest.raises(ProviderUnavailable):
        finish(client, provider)


def test_the_secret_is_sent_in_the_body_when_the_provider_only_accepts_that(client, provider):
    provider.metadata["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
    finish(client, provider)

    request = next(request for path, request in provider.calls if path == "/token")
    assert parse_qs(request.content.decode())["client_secret"] == [CLIENT_SECRET]
    assert "Authorization" not in request.headers


# --- the browser that finishes must be the one that started ---


def test_another_browsers_state_is_refused(client, provider):
    cookie, _state = start(client, provider)
    _other_cookie, other_state = start(client, provider)

    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=other_state, code="code-1")
    assert provider.count("/token") == 0


@pytest.mark.parametrize("cookie", [None, "", "not-a-cookie"])
def test_a_missing_or_damaged_cookie_is_refused(client, provider, cookie):
    _cookie, state = start(client, provider)
    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=state, code="code-1")
    assert provider.count("/token") == 0


def test_a_cookie_signed_with_another_secret_is_refused(provider, clock, client):
    http = httpx.Client(transport=httpx.MockTransport(provider))
    forger = OidcClient(settings(), "another-signing-secret-of-32-bytes-or-more", http=http, now=clock)
    cookie, state = start(forger, provider)
    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=state, code="code-1")


def test_a_sign_in_must_finish_within_ten_minutes(client, provider, clock):
    cookie, state = start(client, provider)
    clock.now += timedelta(minutes=11)
    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=state, code="code-1")
    assert provider.count("/token") == 0


def test_the_cookie_is_not_an_api_token(client, provider):
    cookie, _state = start(client, provider)
    auth = TokenAuth(COOKIE_SECRET, {"alice": (hashed("test-password"), "hr")})
    with pytest.raises(ValueError):
        auth.verify(cookie)
    # The missing token ID would also stop it, so the audience is checked by itself.
    claims = jwt.decode(cookie, options={"verify_signature": False})
    assert claims["aud"] != AUDIENCE


# --- the ID token ---


@pytest.mark.parametrize("change", [
    {"iss": "https://login.example.com/another-tenant"},
    {"iss": ISSUER + "/"},
    {"aud": "another-client"},
    {"aud": [CLIENT_ID, "another-client"]},
    {"azp": "another-client"},
    {"nonce": "another-nonce"},
    {"exp": datetime(2020, 1, 1, tzinfo=timezone.utc)},
    {"iat": datetime(2100, 1, 1, tzinfo=timezone.utc)},
    {"sub": ""},
    {"sub": 7},
])
def test_an_id_token_with_a_wrong_claim_is_refused(client, provider, change):
    provider.claims = change
    assert refused(client, provider) == "invalid_token"


@pytest.mark.parametrize("claim", ["iss", "aud", "sub", "nonce", "exp", "iat"])
def test_an_id_token_without_a_required_claim_is_refused(client, provider, claim):
    provider.drop = (claim,)
    assert refused(client, provider) == "invalid_token"


def test_an_id_token_signed_with_another_key_is_refused(client, provider):
    provider.key = OTHER_KEY
    assert refused(client, provider) == "invalid_token"


@pytest.mark.parametrize("algorithm,key", [("none", None), ("HS256", CLIENT_SECRET * 2)])
def test_an_unsigned_or_shared_secret_id_token_is_refused(client, provider, algorithm, key):
    provider.algorithm, provider.key = algorithm, key
    assert refused(client, provider) == "invalid_token"


def test_a_token_signed_with_a_published_shared_secret_is_refused(client, provider):
    secret = b"a-shared-secret-that-was-published-by-mistake"
    encoded = base64.urlsafe_b64encode(secret).rstrip(b"=").decode()
    provider.keys = [{"kty": "oct", "k": encoded, "kid": "shared"}, public(KEY, "key-1")]
    provider.key, provider.kid, provider.algorithm = secret, "shared", "HS256"
    assert refused(client, provider) == "invalid_token"


def test_the_subject_is_required_even_when_another_claim_names_the_user(provider, clock):
    provider.claims, provider.drop = {"oid": "object-1"}, ("sub",)
    assert refused(new_client(provider, clock, user_claim="oid"), provider) == "invalid_token"


def test_a_single_audience_in_a_list_is_accepted(client, provider):
    provider.claims = {"aud": [CLIENT_ID], "azp": CLIENT_ID}
    assert finish(client, provider) == ("user-1", "finance")


@pytest.mark.parametrize("code", [None, ""])
def test_a_missing_code_is_refused_without_asking_the_provider(client, provider, code):
    cookie, state = start(client, provider)
    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=state, code=code)
    assert provider.count("/token") == 0


def test_a_missing_state_is_refused(client, provider):
    cookie, _state = start(client, provider)
    with pytest.raises(SignInRefused):
        client.finish(cookie=cookie, state=None, code="code-1")


def test_an_elliptic_curve_key_is_accepted(client, provider):
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    provider.keys = [{**jwk, "kid": "key-1"}]
    provider.key, provider.algorithm = key, "ES256"
    assert finish(client, provider) == ("user-1", "finance")


def test_a_token_without_the_configured_user_claim_is_refused(provider, clock):
    assert refused(new_client(provider, clock, user_claim="oid"), provider) == "invalid_token"


# --- groups and roles ---


def test_the_first_listed_group_decides(client, provider):
    # The order of the configuration counts, not the order in the token.
    provider.claims = {"groups": ["grp-new", "grp-finance", "grp-hr"]}
    assert finish(client, provider) == ("user-1", "hr")


@pytest.mark.parametrize("groups", [[], ["grp-unknown"], ["GRP-HR"], ["hr"], [7, None]])
def test_a_user_in_no_listed_group_is_refused(client, provider, groups):
    provider.claims = {"groups": groups}
    assert refused(client, provider) == "no_role"


@pytest.mark.parametrize("groups", ["grp-hr", {"grp-hr": True}, None])
def test_groups_that_are_not_a_list_are_refused(client, provider, groups):
    provider.claims = {"groups": groups}
    assert refused(client, provider) == "groups_missing"


@pytest.mark.parametrize("extra", [
    {}, {"hasgroups": True}, {"_claim_names": {"groups": "src1"}},
])
def test_a_token_without_groups_is_refused(client, provider, extra):
    provider.drop, provider.claims = ("groups",), extra
    assert refused(client, provider) == "groups_missing"


def test_the_group_and_user_claims_are_configurable(provider, clock):
    client = new_client(
        provider, clock, groups_claim="roles", user_claim="oid", group_roles=(("Rag.HR", "hr"),)
    )
    provider.claims = {"roles": ["Rag.HR"], "oid": "object-1"}
    assert finish(client, provider) == ("object-1", "hr")


# --- the provider's keys and failures ---


def test_keys_and_metadata_are_reused(client, provider):
    finish(client, provider)
    finish(client, provider)
    assert provider.count("/keys") == 1
    assert provider.count("/.well-known/openid-configuration") == 1


def test_a_new_signing_key_is_picked_up(client, provider, clock):
    finish(client, provider)
    clock.now += timedelta(minutes=2)
    provider.keys = [public(OTHER_KEY, "key-2")]
    provider.key, provider.kid = OTHER_KEY, "key-2"
    assert finish(client, provider) == ("user-1", "finance")


def test_a_withdrawn_key_stops_being_trusted(client, provider, clock):
    finish(client, provider)
    provider.keys = [public(OTHER_KEY, "key-2")]
    clock.now += timedelta(hours=1)
    assert refused(client, provider) == "invalid_token"


@pytest.mark.parametrize("unusable", [
    {"kty": "oct", "k": "c2VjcmV0", "kid": "key-1"},
    {"kty": "unheard-of", "kid": "key-1"},
    {**public(KEY, "key-1"), "use": "enc"},
    {**public(KEY, "key-1"), "alg": "RS512"},
    "not-a-key",
])
def test_unusable_published_keys_are_skipped(client, provider, unusable):
    provider.keys = [unusable, public(OTHER_KEY, "key-2")]
    assert refused(client, provider) == "invalid_token"
    provider.key, provider.kid = OTHER_KEY, "key-2"
    assert finish(client, provider) == ("user-1", "finance")


def test_unknown_keys_do_not_cause_a_fetch_every_time(client, provider):
    finish(client, provider)
    provider.kid = "never-published"
    for _ in range(5):
        assert refused(client, provider) == "invalid_token"
    assert provider.count("/keys") <= 2


@pytest.mark.parametrize("path", ["/.well-known/openid-configuration", "/token", "/keys"])
def test_an_unreachable_provider_is_not_a_refusal(client, provider, path):
    cookie = state = "unused"
    if path != "/.well-known/openid-configuration":
        cookie, state = start(client, provider)
    provider.down = (path,)

    with pytest.raises(ProviderUnavailable) as error:
        if path == "/.well-known/openid-configuration":
            client.start()
        else:
            client.finish(cookie=cookie, state=state, code="code-1")
    assert "private network details" not in str(error.value)


@pytest.mark.parametrize("reply,expected", [
    (httpx.Response(400, json={"error": "invalid_grant"}), SignInRefused),
    (httpx.Response(200, json={}), SignInRefused),
    (httpx.Response(401, json={"error": "invalid_client"}), ProviderUnavailable),
    (httpx.Response(400, json={"error": "invalid_client"}), ProviderUnavailable),
    (httpx.Response(200, json=["not", "an", "object"]), ProviderUnavailable),
    (httpx.Response(503), ProviderUnavailable),
    (httpx.Response(200, text="<html>"), ProviderUnavailable),
    (httpx.Response(302, headers={"Location": "https://elsewhere.example.com"}), ProviderUnavailable),
])
def test_a_bad_reply_to_the_code_is_handled(client, provider, reply, expected):
    provider.reply = reply
    with pytest.raises(expected):
        finish(client, provider)


@pytest.mark.parametrize("change", [
    {"issuer": "https://elsewhere.example.com"},
    {"token_endpoint": "http://login.example.com/token"},
    {"jwks_uri": "http://login.example.com/keys"},
    {"authorization_endpoint": None},
])
def test_untrustworthy_metadata_is_refused(client, provider, change):
    provider.metadata.update(change)
    with pytest.raises(ProviderUnavailable):
        client.start()


# --- configuration ---


@pytest.mark.parametrize("change", [
    {"issuer": "http://login.example.com"},
    {"issuer": ""},
    {"client_id": ""},
    {"client_secret": " "},
    {"redirect_uri": "http://rag.example.com/auth/oidc/callback"},
    {"group_roles": ()},
    {"group_roles": (("grp-hr", "admin"),)},
    {"group_roles": (("", "hr"),)},
    {"group_roles": (("grp-hr", "hr"), ("grp-hr", "finance"))},
    {"groups_claim": ""},
    {"user_claim": ""},
])
def test_wrong_settings_are_refused(change):
    with pytest.raises(ValueError) as error:
        settings(**change)
    assert CLIENT_SECRET not in str(error.value)


def test_a_short_cookie_secret_is_refused():
    with pytest.raises(ValueError):
        OidcClient(settings(), "short")


def test_plain_http_is_allowed_for_a_local_redirect_only():
    assert settings(redirect_uri="http://localhost:8000/auth/oidc/callback")


ENVIRONMENT = {
    "OIDC_ISSUER": ISSUER,
    "OIDC_CLIENT_ID": CLIENT_ID,
    "OIDC_CLIENT_SECRET": CLIENT_SECRET,
    "OIDC_REDIRECT_URI": REDIRECT,
    "OIDC_GROUP_ROLES": json.dumps([{"group": group, "role": role} for group, role in GROUPS]),
}


@pytest.fixture
def environment(monkeypatch):
    for name in (*ENVIRONMENT, "OIDC_GROUPS_CLAIM", "OIDC_USER_CLAIM"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_settings_come_from_the_environment(environment):
    for name, value in ENVIRONMENT.items():
        environment.setenv(name, value)
    assert OidcSettings.from_env() == settings(groups_claim="groups", user_claim="sub")


def test_no_settings_means_company_sign_in_is_off(environment):
    assert OidcSettings.from_env() is None


@pytest.mark.parametrize("missing", ENVIRONMENT)
def test_half_a_configuration_is_an_error(environment, missing):
    for name, value in ENVIRONMENT.items():
        if name != missing:
            environment.setenv(name, value)
    with pytest.raises(ValueError):
        OidcSettings.from_env()


def test_the_secret_is_not_shown_when_settings_are_printed():
    assert CLIENT_SECRET not in repr(settings())
