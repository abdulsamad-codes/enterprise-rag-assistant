import re
from collections.abc import Mapping
from types import MappingProxyType

from src.core.config import ACCESS_CONFIG

# Demo exclusions (stored in lowercase for case-insensitive matching)
_DEMO_EXCLUDED: tuple[tuple[str, ...], ...] = (
    ("finance", "readmes"),
    ("finance", "jihu-support"),
)

# Demo folder mapping table (path tuple -> department)
_DEMO_MAPPINGS: dict[tuple[str, ...], str] = {
    ("people-group", "general-onboarding"): "onboarding",
    ("people-group", "general-onboarding", "tanewki-tips.md"): "people",
    ("people-group", "general-onboarding", "_index.md"): "people",
    ("eta", "corporate-it", "end-user-services", "onboarding101"): "onboarding",
    ("people-group",): "people",
    ("people-policies",): "people",
    ("total-rewards",): "people",
    ("hiring",): "people",
    ("labor-and-employment-notices",): "people",
    ("finance",): "finance",
    ("engineering",): "engineering",
    ("company",): "general",
    ("about",): "general",
    ("values",): "general",
    ("communication",): "general",
    ("leadership",): "general",
    ("tools-and-tips",): "general",
}

# A customer's file replaces both demo tables completely. Mixing them would give access
# to folders the customer never listed.
EXCLUDED_PREFIXES: tuple[tuple[str, ...], ...] = (
    _DEMO_EXCLUDED if ACCESS_CONFIG is None else ACCESS_CONFIG.excluded
)
# Immutable mapping exposed for inspection and cross-module testing
DEPARTMENT_MAPPINGS: Mapping[tuple[str, ...], str] = (
    MappingProxyType(_DEMO_MAPPINGS) if ACCESS_CONFIG is None else ACCESS_CONFIG.path_rules
)

# Pre-sort mappings by tuple length descending once at module load
_SORTED_MAPPINGS: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(DEPARTMENT_MAPPINGS.items(), key=lambda item: len(item[0]), reverse=True)
)


def department_for(source_path: str) -> str:
    """Resolves the allowed department for a given relative handbook path.

    Args:
        source_path: Forward-slash relative path (e.g. 'people-group/time-off/page.md')

    Returns:
        The department of the most specific rule, e.g. 'people' with the demo tables

    Raises:
        ValueError: If path is malformed, contains control characters, attempts path traversal,
                    falls outside the mapped folders, or matches its most specific rule
                    only when upper and lower case are ignored.
    """
    if not isinstance(source_path, str) or not source_path:
        raise ValueError("Source path must be a non-empty string.")

    # Reject backslashes and leading slashes to enforce forward-slash relative paths
    if "\\" in source_path or source_path.startswith("/"):
        raise ValueError(f"Path must be forward-slash relative: {source_path!r}")

    # Reject control characters or newlines
    if any(ord(char) < 32 or ord(char) == 127 for char in source_path):
        raise ValueError(f"Path contains invalid or control characters: {source_path!r}")

    segments = source_path.split("/")

    # Defend against path traversal, empty segments, dot segments, or trailing slashes
    if ".." in segments or "." in segments or "" in segments:
        raise ValueError(f"Invalid path segments detected in: {source_path!r}")

    # Windows silently strips trailing dots and spaces, which could bypass exclusions.
    if any(segment.endswith((".", " ")) for segment in segments):
        raise ValueError(f"Path segments cannot end with dots or spaces: {source_path!r}")

    # Restrict segments to characters observed in the pinned handbook checkout.
    if any(re.fullmatch(r"[A-Za-z0-9._-]+", segment) is None for segment in segments):
        raise ValueError(f"Path contains unsupported characters: {source_path!r}")

    # Casefold segments so neither an exclusion nor a rule is missed because of case
    casefolded_segments = tuple(seg.casefold() for seg in segments)

    # Reject explicitly excluded subfolders (case-insensitive)
    for excluded in EXCLUDED_PREFIXES:
        if len(casefolded_segments) >= len(excluded) and casefolded_segments[: len(excluded)] == excluded:
            raise ValueError(f"Path is explicitly excluded from ingestion: {source_path!r}")

    # Longest first, so the first match is the most specific rule. It decides alone: falling
    # back to a wider rule could give a restricted page to every role.
    for prefix_segments, department in _SORTED_MAPPINGS:
        size = len(prefix_segments)
        if casefolded_segments[:size] != tuple(seg.casefold() for seg in prefix_segments):
            continue
        if tuple(segments[:size]) != prefix_segments:
            raise ValueError(f"Path differs from its mapping rule in upper or lower case: {source_path!r}")
        return department

    raise ValueError(f"Unmapped handbook path: {source_path!r}")