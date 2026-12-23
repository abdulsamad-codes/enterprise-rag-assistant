"""Password hashes for tests."""

from functools import lru_cache

from src.api.passwords import hash_password


# Hashing is slow on purpose, so each test password is hashed once per run.
hashed = lru_cache(maxsize=None)(hash_password)
