"""Store and check local passwords as Argon2id hashes (NFR-08)."""

import base64
import re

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
# NIST SP 800-63B-4, section 3.1.1.2: the least for a password that is the only proof.
MIN_PASSWORD_LENGTH = 15

# Short on purpose: few common passwords are as long as our minimum. Leaked passwords are not
# checked (docs/known-limits.md).
_COMMON_WORDS = (
    "password", "passwort", "passcode", "administrator", "admin", "welcome", "letmein", "changeme",
    "login", "secret", "user", "test", "iloveyou", "qwertyuiop", "qwerty", "asdfghjkl", "zxcvbnm",
    "abcdefghijklmnopqrstuvwxyz", "thalven", "enterprise", "assistant", "to", "my", "the",
)
# So "P@ssw0rd" is seen as "password".
_SWAPS = {"a": "[a@4]", "e": "[e3]", "i": "[i1!]", "o": "[o0]", "s": "[s$5]"}
_WORD = "|".join("".join(_SWAPS.get(letter, letter) for letter in word) for word in _COMMON_WORDS)
# The whole password must be common words with digits and signs around them, or one short piece
# repeated. NIST forbids refusing a password for a word that is only a part of it.
_GUESSED_FIRST = re.compile(
    rf"[\W\d_]*(?:(?:{_WORD})[\W\d_]*)+|(.{{1,5}}?)\1{{2,}}.{{0,4}}", re.DOTALL
)
_COUNTING = "1234567890" * (MAX_PASSWORD_LENGTH // 10 + 2)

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


def problem_with(password: str) -> str | None:
    """Say why a new password is not accepted, or return None.

    Only for choosing a password. At sign-in this would tell a stranger which guesses to skip.
    """
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        return f"a password must have {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters"
    if _GUESSED_FIRST.fullmatch(password.casefold()) or password in _COUNTING:
        return "attackers guess a password like this first: use several unrelated words"
    return None


def _decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _encode(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii").rstrip("=")


def require_strong_hash(stored: str) -> None:
    """Raise ValueError unless this is an undamaged Argon2id hash with exactly our settings.

    Everybody has the same settings, so no name takes less work to check than another. The
    message never repeats the value, because the likely mistake is a plain password in its place.
    """
    settings = f"$argon2id$v={argon2.low_level.ARGON2_VERSION}$m={MEMORY_KIB},t={PASSES},p={THREADS}"
    try:
        found, salt, digest = stored.rsplit("$", 2)
        # Written again from what was read, because Argon2 can check only that one spelling. With
        # any other, such as a line break at the end, each sign-in would end in an error.
        good = (
            found == settings
            and _encode(_decode(salt)) == salt and len(_decode(salt)) == SALT_BYTES
            and _encode(_decode(digest)) == digest and len(_decode(digest)) == HASH_BYTES
        )
    except (AttributeError, TypeError, ValueError):
        good = False
    if not good:
        raise ValueError("Not an undamaged Argon2id password hash with the required settings")
