"""Signed, short-lived tokens, for local accounts and for company users."""

import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from threading import BoundedSemaphore, Lock
from uuid import uuid4

import jwt

from src.api.passwords import matches, require_strong_hash
from src.core.config import ROLE_DEPARTMENTS

# Each check uses 19 MiB on purpose, so a burst of sign-ins waits instead of filling memory.
MAX_CHECKS_AT_ONCE = 4

# Both are checked, so a token signed with the same secret for another service is refused.
ISSUER = "enterprise-rag-assistant"
AUDIENCE = "enterprise-rag-assistant-api"

# Put before a company user's ID, so nobody becomes the local account with the same name.
COMPANY_PREFIX = "oidc:"
TOKEN_TIME = timedelta(minutes=30)
# A ticket passes through the browser's address bar, so it must be useless soon after.
TICKET_TIME = timedelta(seconds=60)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TokenAuth:
    """Check local accounts, and issue and check tokens for them and for company users."""

    def __init__(
        self, secret: str, users: dict[str, tuple[str, str]],
        now: Callable[[], datetime] = _utc_now, company_sign_in: bool = False,
    ) -> None:
        # A long secret prevents accidentally running with a guessable demo default.
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise ValueError("A signing secret of at least 32 bytes is required")
        if not isinstance(users, dict) or not (users or company_sign_in):
            raise ValueError("At least one configured user is required")
        costs = {}
        for username, entry in users.items():
            if (
                not isinstance(username, str) or not username
                or username.startswith(COMPANY_PREFIX)
                or not isinstance(entry, (tuple, list)) or len(entry) != 2
                or not isinstance(entry[1], str) or entry[1] not in ROLE_DEPARTMENTS
            ):
                raise ValueError("Invalid user configuration")
            costs[entry[0]] = require_strong_hash(entry[0])
        # Checked for an unknown name, so that takes as long as a real one.
        self._decoy = max(costs, key=costs.get) if costs else None
        self._checks = BoundedSemaphore(MAX_CHECKS_AT_ONCE)
        self._secret = secret
        # Copy the mapping so callers cannot change the role policy after validation.
        self._users = {name: (stored, role) for name, (stored, role) in users.items()}
        self._now = now
        # Token ID -> user, role and expiry. Only a token listed here is accepted, so logout is a
        # removal. The list is lost on restart, which is also the only time users are read:
        # a changed password or role therefore ends every token issued before it.
        self._live: dict[str, tuple[str, str, datetime]] = {}
        # Ticket -> user, role and expiry, for company users on their way back to the UI.
        self._tickets: dict[str, tuple[str, str, datetime]] = {}
        self._lock = Lock()

    @classmethod
    def from_env(cls, company_sign_in: bool = False) -> "TokenAuth":
        """Read API_TOKEN_SECRET, API_LOCAL_ACCOUNTS and API_USERS_JSON.

        Local accounts are for development and emergencies, so they are off unless
        API_LOCAL_ACCOUNTS is 1. API_USERS_JSON maps a username to password_hash and role.
        An error names the setting that is wrong, never what it holds.
        """
        # No default credentials or signing key are safe for a running service.
        secret = os.environ.get("API_TOKEN_SECRET", "")
        if len(secret.encode("utf-8")) < 32:
            raise ValueError("API_TOKEN_SECRET must be at least 32 bytes")
        switch = os.environ.get("API_LOCAL_ACCOUNTS", "")
        if switch not in ("", "0", "1"):
            raise ValueError("API_LOCAL_ACCOUNTS must be 1 or 0")
        if switch != "1":
            if not company_sign_in:
                raise ValueError(
                    "Nobody can sign in: set the OIDC_* settings, or API_LOCAL_ACCOUNTS=1"
                )
            return cls(secret, {}, company_sign_in=True)
        try:
            configured = json.loads(os.environ.get("API_USERS_JSON", ""))
            if not isinstance(configured, dict) or not configured:
                raise ValueError("Invalid user configuration")
            if any("password" in entry for entry in configured.values()):
                # Refused even next to a hash, so a plain password cannot be left behind.
                raise ValueError("Plain passwords are not accepted")
            users = {name: (entry["password_hash"], entry["role"]) for name, entry in configured.items()}
            return cls(secret, users, company_sign_in=company_sign_in)
        except (ValueError, TypeError, KeyError):
            raise ValueError(
                "API_USERS_JSON must give each username a password_hash and a known role"
            ) from None

    @property
    def has_local_accounts(self) -> bool:
        return bool(self._users)

    def login(self, username: str, password: str) -> str | None:
        """Return a token for a local account, or None."""
        if not self._users:
            return None
        entry = self._users.get(username)
        with self._checks:
            valid = matches(entry[0] if entry else self._decoy, password)
        if not entry or not valid:
            return None
        return self._token(username, entry[1])

    def issue(self, user: str, role: str) -> str:
        """Return a token for a user the company's identity provider has already checked."""
        return self._token(COMPANY_PREFIX + user, role)

    def _token(self, user: str, role: str) -> str:
        if role not in ROLE_DEPARTMENTS:
            raise ValueError("Unknown role")
        issued, token_id = self._now(), uuid4().hex
        expires = issued + TOKEN_TIME
        token = jwt.encode(
            {
                "iss": ISSUER, "aud": AUDIENCE, "sub": user, "role": role,
                "jti": token_id, "iat": issued, "exp": expires,
            },
            self._secret,
            algorithm="HS256",
        )
        with self._lock:
            # Forget expired tokens here, so the list cannot grow without end.
            self._live = {key: item for key, item in self._live.items() if item[2] > issued}
            self._live[token_id] = (user, role, expires)
        return token

    def issue_ticket(self, user: str, role: str) -> str:
        """Return a value that can be exchanged once, within a minute, for a token.

        The browser carries it to the UI in an address. A token must not travel that way,
        because addresses are kept in histories and server logs.
        """
        ticket, now = token_urlsafe(32), self._now()
        with self._lock:
            self._tickets = {key: item for key, item in self._tickets.items() if item[2] > now}
            self._tickets[ticket] = (user, role, now + TICKET_TIME)
        return ticket

    def redeem(self, ticket: str) -> tuple[str, str]:
        """Use up a ticket and return its user and role, or raise ValueError."""
        with self._lock:
            # Removing is the test, so of two uses at once only one succeeds.
            entry = self._tickets.pop(ticket, None)
        if entry is None or entry[2] <= self._now():
            raise ValueError("Invalid ticket")
        return entry[0], entry[1]

    def waiting_tickets(self) -> int:
        """How many tickets are being remembered."""
        with self._lock:
            return len(self._tickets)

    def logout(self, token: str) -> str:
        """End this token and return its user. The user's other tokens keep working."""
        claims = self._claims(token)
        with self._lock:
            # Removing is the test, so of two logouts at once only one succeeds.
            if self._live.pop(claims["jti"], None) is None:
                raise ValueError("Invalid token")
        return claims["sub"]

    def live_tokens(self) -> int:
        """How many tokens are being remembered."""
        with self._lock:
            return len(self._live)

    def knows(self, username: str) -> bool:
        """Tell whether this name is configured. For the log only, never for a reply."""
        return username in self._users

    def verify(self, token: str) -> str:
        """Return the role from a valid token."""
        return self.identify(token)[1]

    def identify(self, token: str) -> tuple[str, str]:
        """Return the user ID and role from a valid token."""
        claims = self._claims(token)
        return claims["sub"], claims["role"]

    def _claims(self, token: str) -> dict:
        """Return the claims of a valid token, or raise ValueError."""
        try:
            claims = jwt.decode(
                token, self._secret, algorithms=["HS256"],
                issuer=ISSUER, audience=AUDIENCE,
                options={"require": ["iss", "aud", "sub", "role", "jti", "exp"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError) as error:
            raise ValueError("Invalid token") from error
        with self._lock:
            live = self._live.get(claims["jti"])
        if live is None or live[:2] != (claims["sub"], claims["role"]):
            raise ValueError("Invalid token")
        if not claims["sub"].startswith(COMPANY_PREFIX):
            # Check current configuration too, so removed users and changed roles fail closed.
            entry = self._users.get(claims["sub"])
            if not entry or claims["role"] != entry[1]:
                raise ValueError("Invalid token")
        return claims
