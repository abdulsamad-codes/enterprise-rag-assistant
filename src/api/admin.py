"""The address where an administrator ends all sign-ins of one person."""

import hmac
import json
import os
import re
from collections.abc import Callable
from hashlib import sha256
from secrets import token_urlsafe

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from src.api.records import Records
from src.api.sign_in import SignInWays, bearer

SETTING = "API_ADMIN_KEYS_JSON"
KEY_BYTES = 32
# What token_urlsafe makes of them. A shorter key was invented by a person and can be guessed.
KEY_LENGTH = 43


def _hash(key: str) -> str:
    # A plain hash is enough: nobody can try all values of 32 random bytes.
    return sha256(key.encode("utf-8")).hexdigest()


def new_key() -> tuple[str, str]:
    """Return a new key and the hash of it that the settings hold."""
    key = token_urlsafe(KEY_BYTES)
    return key, _hash(key)


class AdminKeys:
    """Who may end other people's sign-ins. Empty means the address is switched off."""

    def __init__(self, hashes: dict[str, str]) -> None:
        self._hashes = hashes

    @classmethod
    def from_env(cls) -> "AdminKeys":
        """Read each administrator's name and the hash of their key."""
        text = os.environ.get(SETTING, "")
        if not text:
            return cls({})
        problem = ValueError(
            f"{SETTING} must give each administrator's name a different hash "
            'made with "python -m src.cli admin-key"'
        )
        try:
            hashes = json.loads(text)
        except ValueError:
            raise problem from None
        if (
            not isinstance(hashes, dict) or not hashes or not all(hashes)
            or not all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in hashes.values())
            # With one key for two names, the log could not say who it was.
            or len(set(hashes.values())) != len(hashes)
        ):
            raise problem
        return cls(hashes)

    def __bool__(self) -> bool:
        return bool(self._hashes)

    def name_of(self, key: str) -> str | None:
        """Return whose key this is."""
        if len(key) < KEY_LENGTH:
            return None
        given = _hash(key)
        for name, stored in self._hashes.items():
            if hmac.compare_digest(given, stored):
                return name
        return None


class EndAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # As the audit log writes it: "oidc:" and the provider's ID, or a local name.
    user: str = Field(min_length=1, max_length=512)


def admin_router(
    admins: Callable[[], AdminKeys], sign_in: SignInWays, records: Records
) -> APIRouter:
    router = APIRouter()

    def administrator(
        http: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)
    ) -> str:
        # Only this header counts, never a cookie, so no website can use somebody's browser.
        keys = admins()
        if not keys:
            raise HTTPException(status_code=404, detail="Not Found")
        name = keys.name_of(credentials.credentials) if credentials else None
        if name is None:
            # Through the flood protection, so nobody can fill the disk with wrong keys.
            records.anonymous_failure(
                http.state.request_id, "failed", "invalid_admin_key", "admin"
            )
            raise HTTPException(status_code=401, detail="invalid administrator key")
        return name

    @router.post("/admin/end-access")
    def end_access(
        request: EndAccessRequest, http: Request, admin: str = Depends(administrator)
    ) -> dict:
        try:
            tokens, tickets = sign_in.get().auth.end_access(request.user)
        except LookupError:
            raise HTTPException(
                status_code=404,
                detail='no such local account; a company user starts with "oidc:"',
            ) from None
        # Ended first: if the log then fails, the person is still out.
        records.access_ended(admin, request.user, tokens, tickets, http.state.request_id)
        return {"user": request.user, "tokens": tokens, "tickets": tickets}

    return router
