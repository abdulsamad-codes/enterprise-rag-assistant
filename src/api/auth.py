"""Signed, short-lived tokens for the demo API."""

import hmac
import json
import os
from datetime import datetime, timedelta, timezone

import jwt

from src.core.config import ROLE_DEPARTMENTS


class TokenAuth:
    """Authenticate configured demo users and issue server-assigned role tokens."""

    def __init__(self, secret: str, users: dict[str, tuple[str, str]]) -> None:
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
        expires = datetime.now(timezone.utc) + timedelta(minutes=30)
        return jwt.encode(
            {"sub": username, "role": entry[1], "exp": expires},
            self._secret,
            algorithm="HS256",
        )

    def knows(self, username: str) -> bool:
        """Tell whether this name is configured. For the log only, never for a reply."""
        return username in self._users

    def verify(self, token: str) -> str:
        """Return the role from a valid token."""
        return self.identify(token)[1]

    def identify(self, token: str) -> tuple[str, str]:
        """Return the user ID and role from a valid token."""
        try:
            claims = jwt.decode(
                token, self._secret, algorithms=["HS256"],
                options={"require": ["sub", "role", "exp"]},
            )
        except (jwt.PyJWTError, ValueError, TypeError) as error:
            raise ValueError("Invalid token") from error
        # Check current configuration too, so removed users and changed roles fail closed.
        entry = self._users.get(claims["sub"])
        if not entry or claims["role"] != entry[1]:
            raise ValueError("Invalid token")
        return claims["sub"], entry[1]
