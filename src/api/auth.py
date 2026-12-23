"""Signed, short-lived tokens for the demo API."""

import hmac
import json
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from threading import Lock
from uuid import uuid4

import jwt

from src.core.config import ROLE_DEPARTMENTS

# Both are checked, so a token signed with the same secret for another service is refused.
ISSUER = "enterprise-rag-assistant"
AUDIENCE = "enterprise-rag-assistant-api"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TokenAuth:
    """Authenticate configured demo users and issue server-assigned role tokens."""

    def __init__(
        self, secret: str, users: dict[str, tuple[str, str]],
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        # A long secret prevents accidentally running with a guessable demo default.
        if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
            raise ValueError("A signing secret of at least 32 bytes is required")
        if not isinstance(users, dict) or not users:
            raise ValueError("At least one configured user is required")
        for username, entry in users.items():
            if (
                not isinstance(username, str) or not username
                or not isinstance(entry, (tuple, list)) or len(entry) != 2
                or not isinstance(entry[0], str) or not entry[0]
                or not isinstance(entry[1], str) or entry[1] not in ROLE_DEPARTMENTS
            ):
                raise ValueError("Invalid user configuration")
        self._secret = secret
        # Copy the mapping so callers cannot change the role policy after validation.
        self._users = {name: (password, role) for name, (password, role) in users.items()}
        self._now = now
        # Token ID -> user and expiry. Only a token listed here is accepted, so logout is a
        # removal. The list is lost on restart, which is also the only time users are read:
        # a changed password or role therefore ends every token issued before it.
        self._live: dict[str, tuple[str, datetime]] = {}
        self._lock = Lock()

    @classmethod
    def from_env(cls) -> "TokenAuth":
        """Read API_TOKEN_SECRET and API_USERS_JSON (username -> password and role)."""
        # No default credentials or signing key are safe for a running service.
        try:
            configured = json.loads(os.environ.get("API_USERS_JSON", ""))
            if not isinstance(configured, dict):
                raise ValueError("Invalid user configuration")
            users = {name: (entry["password"], entry["role"]) for name, entry in configured.items()}
            return cls(os.environ.get("API_TOKEN_SECRET", ""), users)
        except (ValueError, TypeError, KeyError) as error:
            raise ValueError("Invalid API authentication configuration") from error

    def login(self, username: str, password: str) -> str | None:
        entry = self._users.get(username)
        # Compare bytes for Unicode passwords and avoid an early return for unknown users.
        expected = entry[0] if entry else "invalid-user-placeholder"
        valid = hmac.compare_digest(expected.encode("utf-8"), password.encode("utf-8"))
        if not entry or not valid:
            return None
        issued, token_id = self._now(), uuid4().hex
        expires = issued + timedelta(minutes=30)
        token = jwt.encode(
            {
                "iss": ISSUER, "aud": AUDIENCE, "sub": username, "role": entry[1],
                "jti": token_id, "iat": issued, "exp": expires,
            },
            self._secret,
            algorithm="HS256",
        )
        with self._lock:
            # Forget expired tokens here, so the list cannot grow without end.
            self._live = {key: item for key, item in self._live.items() if item[1] > issued}
            self._live[token_id] = (username, expires)
        return token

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
        if live is None or live[0] != claims["sub"]:
            raise ValueError("Invalid token")
        # Check current configuration too, so removed users and changed roles fail closed.
        entry = self._users.get(claims["sub"])
        if not entry or claims["role"] != entry[1]:
            raise ValueError("Invalid token")
        return claims
