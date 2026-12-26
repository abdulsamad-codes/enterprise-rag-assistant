"""Sign-in through the customer's own identity provider, with OpenID Connect (FR-16)."""

import hmac
import json
import os
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx
import jwt

from src.api.auth import ISSUER
from src.core.config import ROLE_DEPARTMENTS

# Public-key signatures only. Accepting HS256 would let anyone who knows a shared value sign.
ALGORITHMS = ("RS256", "ES256")
# Differs from the API audience, so this cookie can never be used as an API token.
COOKIE_AUDIENCE = "enterprise-rag-assistant-oidc-cookie"
SIGN_IN_TIME = timedelta(minutes=10)
# Keys are read again after this time, so a key the provider withdraws stops being trusted.
REFRESH_AFTER = timedelta(hours=1)
# An unknown key ID triggers an early read, but not more often than this.
RETRY_KEYS_AFTER = timedelta(minutes=1)
TIMEOUT_SECONDS = 5.0
CLOCK_DIFFERENCE_SECONDS = 60


class SignInRefused(Exception):
    """This person may not sign in. The reason is for the audit log, never for the reply."""

    def __init__(self, reason: str, user: str | None = None) -> None:
        super().__init__("Sign-in refused")
        self.reason = reason
        # Set only when the provider has proved who it is.
        self.user = user


class ProviderUnavailable(Exception):
    """The provider cannot be used now. It says nothing about the person signing in."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_https(url: object) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and bool(parts.hostname)
    except ValueError:
        return False


def _is_local(url: str) -> bool:
    """Plain http inside one computer, for development."""
    try:
        parts = urlsplit(url)
        return parts.scheme == "http" and parts.hostname == "localhost"
    except ValueError:
        return False  # Python's own message can quote the address.


def ui_address_from_env() -> str:
    """Read OIDC_UI_URL, where the browser goes after signing in, carrying a ticket."""
    address = os.environ.get("OIDC_UI_URL", "")
    local = _is_local(address)
    # We add the query ourselves, so an address that already has one is refused.
    if not (local or _is_https(address)) or "?" in address or "#" in address:
        raise ValueError("OIDC_UI_URL must be an https address without a query")
    return address


@dataclass(frozen=True)
class OidcSettings:
    """Checked settings for one provider. Error messages name a setting, never its value."""

    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    # Ordered (group, role) pairs: the first group the user belongs to decides.
    group_roles: tuple[tuple[str, str], ...]
    groups_claim: str = "groups"
    user_claim: str = "sub"

    def __post_init__(self) -> None:
        for name in (
            "issuer", "client_id", "client_secret", "redirect_uri", "groups_claim", "user_claim",
        ):
            value = getattr(self, name)
            # Outer spaces are a copying mistake that would otherwise fail at the first sign-in.
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"OIDC_{name.upper()} is missing or has spaces around it")
        if not _is_https(self.issuer):
            raise ValueError("OIDC_ISSUER must be an https address")
        # The code travels to this address. Plain http is safe only inside one computer.
        if not _is_local(self.redirect_uri) and not _is_https(self.redirect_uri):
            raise ValueError("OIDC_REDIRECT_URI must be an https address")
        if not self.group_roles:
            raise ValueError("OIDC_GROUP_ROLES must list at least one group")
        seen = set()
        for group, role in self.group_roles:
            if not isinstance(group, str) or not group.strip() or group in seen:
                raise ValueError("OIDC_GROUP_ROLES has a blank or repeated group")
            if not isinstance(role, str) or role not in ROLE_DEPARTMENTS:
                raise ValueError("OIDC_GROUP_ROLES has an unknown role")
            seen.add(group)

    @classmethod
    def from_env(cls) -> "OidcSettings | None":
        """Read the OIDC_* settings. None means company sign-in is off."""
        names = {
            "issuer": "OIDC_ISSUER",
            "client_id": "OIDC_CLIENT_ID",
            "client_secret": "OIDC_CLIENT_SECRET",
            "redirect_uri": "OIDC_REDIRECT_URI",
            "groups_claim": "OIDC_GROUPS_CLAIM",
            "user_claim": "OIDC_USER_CLAIM",
        }
        values = {key: os.environ[name] for key, name in names.items() if os.environ.get(name)}
        configured = os.environ.get("OIDC_GROUP_ROLES", "")
        if not values and not configured:
            return None
        # Half a configuration is a mistake, and must not look like "switched off".
        for key in ("issuer", "client_id", "client_secret", "redirect_uri"):
            if key not in values:
                raise ValueError(f"{names[key]} is missing")
        try:
            pairs = tuple((entry["group"], entry["role"]) for entry in json.loads(configured))
        except (ValueError, TypeError, KeyError):
            raise ValueError(
                'OIDC_GROUP_ROLES must be a JSON list of {"group": ..., "role": ...}'
            ) from None
        return cls(group_roles=pairs, **values)


class OidcClient:
    """The authorization code flow with PKCE. Remembers nothing about unfinished sign-ins."""

    def __init__(
        self, settings: OidcSettings, cookie_secret: str,
        http: httpx.Client | None = None, now: Callable[[], datetime] = _utc_now,
    ) -> None:
        if not isinstance(cookie_secret, str) or len(cookie_secret.encode("utf-8")) < 32:
            raise ValueError("A signing secret of at least 32 bytes is required")
        self._settings = settings
        self._cookie_secret = cookie_secret
        self._http = http or httpx.Client()
        self._now = now
        # Each is (when it was read, value), replaced as a whole. Two threads may both read
        # them at once, which costs one extra request but never mixes old and new.
        self._metadata: tuple[datetime, dict] | None = None
        self._keys: tuple[datetime, dict[str | None, jwt.PyJWK]] | None = None

    def start(self) -> tuple[str, str]:
        """Return the provider's address to send the browser to, and the cookie to set."""
        address = self._provider()["authorization_endpoint"]
        state, nonce, verifier = token_urlsafe(32), token_urlsafe(32), token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode({
            "response_type": "code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._settings.redirect_uri,
            "scope": "openid",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        cookie = jwt.encode(
            {
                "iss": ISSUER, "aud": COOKIE_AUDIENCE, "exp": self._now() + SIGN_IN_TIME,
                "state": state, "nonce": nonce, "verifier": verifier,
            },
            self._cookie_secret,
            algorithm="HS256",
        )
        # The provider's address may already carry a query of its own.
        return f"{address}{'&' if '?' in address else '?'}{query}", cookie

    def finish(self, cookie: str | None, state: str | None, code: str | None) -> tuple[str, str]:
        """Return the user ID and role, or raise SignInRefused or ProviderUnavailable."""
        started = self._read_cookie(cookie)
        # The state came through the address bar and the cookie from this browser. They agree
        # only if this browser started the sign-in.
        if not isinstance(state, str) or not hmac.compare_digest(
            state.encode("utf-8", "replace"), started["state"].encode()
        ):
            raise SignInRefused("invalid_state")
        if not isinstance(code, str) or not code:
            raise SignInRefused("code_missing")
        claims = self._read_id_token(self._exchange(code, started["verifier"]), started["nonce"])
        user = self._user(claims)
        return user, self._role(claims, user)

    def started_at(self, cookie: str | None) -> datetime:
        """When the sign-in of this cookie began. The time is signed, so nobody can change it."""
        return datetime.fromtimestamp(self._read_cookie(cookie)["exp"], timezone.utc) - SIGN_IN_TIME

    def _read_cookie(self, cookie: str | None) -> dict:
        try:
            started = jwt.decode(
                cookie, self._cookie_secret, algorithms=["HS256"],
                issuer=ISSUER, audience=COOKIE_AUDIENCE,
                # Expiry is checked below against our own clock.
                options={
                    "require": ["iss", "aud", "exp", "state", "nonce", "verifier"],
                    "verify_exp": False,
                },
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            raise SignInRefused("invalid_cookie") from None
        if started["exp"] <= self._now().timestamp():
            raise SignInRefused("expired")
        return started

    def _exchange(self, code: str, verifier: str) -> str:
        """Swap the one-time code for the ID token."""
        provider = self._provider()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._settings.redirect_uri,
            "code_verifier": verifier,
        }
        client_id, secret = self._settings.client_id, self._settings.client_secret
        # A provider that lists nothing accepts Basic: it is the default in the standard.
        methods = provider.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        auth = None
        if "client_secret_basic" in methods:
            # OAuth requires both parts to be form-encoded first (RFC 6749, 2.3.1).
            auth = httpx.BasicAuth(quote_plus(client_id), quote_plus(secret))
        elif "client_secret_post" in methods:
            form |= {"client_id": client_id, "client_secret": secret}
        else:
            raise ProviderUnavailable("The provider accepts no supported client authentication")

        status, body = self._request("POST", provider["token_endpoint"], data=form, auth=auth)
        # Only this error is about the code itself. Any other means our settings are wrong or
        # the provider is failing, which must not look like a refused person.
        if status == 400 and body.get("error") == "invalid_grant":
            raise SignInRefused("code_rejected")
        if status != 200:
            raise ProviderUnavailable("The provider did not accept the token request")
        token = body.get("id_token")
        if not isinstance(token, str):
            raise SignInRefused("invalid_token")
        return token

    def _read_id_token(self, token: str, nonce: str) -> dict:
        try:
            key = self._key(jwt.get_unverified_header(token).get("kid"))
            claims = jwt.decode(
                token, key, algorithms=list(ALGORITHMS), issuer=self._settings.issuer,
                leeway=CLOCK_DIFFERENCE_SECONDS,
                # The audience is checked below, more strictly than the library does.
                options={
                    "require": ["iss", "aud", "sub", "nonce", "exp", "iat"], "verify_aud": False,
                },
            )
        except (jwt.PyJWTError, ValueError, TypeError):
            raise SignInRefused("invalid_token") from None
        client_id = self._settings.client_id
        if (
            # A second audience could be a service that replays the token to us.
            claims["aud"] not in (client_id, [client_id])
            or claims.get("azp", client_id) != client_id
            # Ties the token to this sign-in, so an older token cannot be used again.
            or claims["nonce"] != nonce
        ):
            raise SignInRefused("invalid_token")
        return claims

    def _user(self, claims: dict) -> str:
        user = claims.get(self._settings.user_claim)
        if not isinstance(user, str) or not user.strip():
            raise SignInRefused("invalid_token")
        return user

    def _role(self, claims: dict, user: str) -> str:
        groups = claims.get(self._settings.groups_claim)
        # Entra leaves the list out for a user in too many groups. That is not "no groups".
        if not isinstance(groups, list):
            raise SignInRefused("groups_missing", user)
        for group, role in self._settings.group_roles:
            if group in groups:
                return role
        raise SignInRefused("no_role", user)

    def _key(self, key_id: str | None) -> jwt.PyJWK:
        now = self._now()
        if self._keys is None or now - self._keys[0] >= REFRESH_AFTER:
            self._keys = (now, self._fetch_keys())
        if key_id not in self._keys[1] and now - self._keys[0] >= RETRY_KEYS_AFTER:
            # The provider may have started using a new key since the last read.
            self._keys = (now, self._fetch_keys())
        key = self._keys[1].get(key_id)
        if key is None:
            raise SignInRefused("invalid_token")
        return key

    def _fetch_keys(self) -> dict[str | None, jwt.PyJWK]:
        status, body = self._request("GET", self._provider()["jwks_uri"])
        entries = body.get("keys")
        if status != 200 or not isinstance(entries, list):
            raise ProviderUnavailable("The provider's keys could not be read")
        keys = {}
        for entry in entries:
            try:
                key = jwt.PyJWK(entry)
            except (jwt.PyJWTError, ValueError, TypeError, AttributeError, KeyError):
                # Providers may publish kinds of key we do not use, next to ones we do.
                continue
            # The key's own kind is checked, not only what the token says about itself.
            if key.algorithm_name in ALGORITHMS and entry.get("use", "sig") == "sig":
                keys[key.key_id] = key
        if not keys:
            raise ProviderUnavailable("The provider publishes no usable key")
        return keys

    def _provider(self) -> dict:
        """Return the provider's published addresses, checked."""
        now = self._now()
        if self._metadata is None or now - self._metadata[0] >= REFRESH_AFTER:
            address = self._settings.issuer.rstrip("/") + "/.well-known/openid-configuration"
            status, body = self._request("GET", address)
            if (
                status != 200
                or body.get("issuer") != self._settings.issuer
                or not all(
                    _is_https(body.get(name))
                    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")
                )
            ):
                raise ProviderUnavailable("The provider's configuration is not usable")
            self._metadata = (now, body)
        return self._metadata[1]

    def _request(self, method: str, url: str, **options) -> tuple[int, dict]:
        try:
            # Redirects are never followed: one could carry the client secret elsewhere.
            reply = self._http.request(
                method, url, timeout=TIMEOUT_SECONDS, follow_redirects=False, **options
            )
            body = reply.json()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            # "from None" keeps addresses and network details out of any printed error.
            raise ProviderUnavailable("The provider could not be reached") from None
        if not isinstance(body, dict):
            raise ProviderUnavailable("The provider sent an unexpected reply")
        return reply.status_code, body
