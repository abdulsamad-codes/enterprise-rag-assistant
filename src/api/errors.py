"""Replies that several parts of the API give."""

from fastapi import HTTPException

from src.api.limits import LimitExceeded


def unavailable() -> HTTPException:
    """Say that something failed here, and nothing about what it was."""
    return HTTPException(status_code=503, detail="service unavailable")


def too_many(detail: str, refused: LimitExceeded) -> HTTPException:
    return HTTPException(
        status_code=429, detail=detail, headers={"Retry-After": str(refused.retry_after)}
    )
