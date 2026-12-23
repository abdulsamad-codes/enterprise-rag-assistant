"""Store and check local passwords as Argon2id hashes (NFR-08)."""

import argon2

# OWASP's minimum: 19 MiB of memory, 2 passes, 1 thread. More memory makes guessing from a
# stolen hash dearer, but every sign-in needs that much too.
MEMORY_KIB = 19 * 1024
PASSES = 2
THREADS = 1
SALT_BYTES = 16
HASH_BYTES = 32

# The API accepts no longer password, so the command must not make a hash for one.
MAX_PASSWORD_LENGTH = 1024

_hasher = argon2.PasswordHasher(
    time_cost=PASSES, memory_cost=MEMORY_KIB, parallelism=THREADS,
    salt_len=SALT_BYTES, hash_len=HASH_BYTES, type=argon2.Type.ID,
)


def hash_password(password: str) -> str:
    """Return a salted hash that is safe to keep in the configuration."""
    return _hasher.hash(password)


def matches(stored: str, password: str) -> bool:
    """Check a password. Any failure other than a wrong password is raised."""
    try:
        return _hasher.verify(stored, password)
    except argon2.exceptions.VerifyMismatchError:
        return False


def require_strong_hash(stored: str) -> int:
    """Raise ValueError unless this is an Argon2id hash of at least our strength.

    Returns how costly it is to check. The message never repeats the value, because the
    likely mistake is a plain password in its place.
    """
    try:
        found = argon2.extract_parameters(stored)
    except (argon2.exceptions.InvalidHashError, AttributeError, TypeError, ValueError):
        raise ValueError("Not an Argon2id password hash") from None
    if (
        found.type is not argon2.Type.ID
        or found.version != argon2.low_level.ARGON2_VERSION
        or found.memory_cost < MEMORY_KIB
        or found.time_cost < PASSES
        or found.salt_len < SALT_BYTES
        or found.hash_len < HASH_BYTES
    ):
        raise ValueError("Not an Argon2id password hash of the required strength")
    return found.memory_cost * found.time_cost
