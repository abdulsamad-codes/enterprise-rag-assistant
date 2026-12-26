import hashlib
import os
import re
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from src.core.look_alikes import FolderIndex, look_alike_key

ACCESS_CONFIG_VARIABLE = "ACCESS_CONFIG_PATH"
# The one value that is not a path. A file with this name is still reachable as "./demo".
DEMO = "demo"

# Lowercase only, so two names can never differ in a way a reader would miss.
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# Allowed in a path next to letters and digits. "#" is not: it separates the chunk number.
_PATH_SIGNS = frozenset(" ._-()&',\u2019")
# Names that Windows keeps for devices, with any ending.
_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"} | {f"{port}{n}" for port in ("com", "lpt") for n in range(1, 10)}
)
# Unicode counts these as letters or accents, but they show nothing: Hangul fillers, Khmer
# inherent vowels, the grapheme joiner, and Mongolian and other variation selectors.
_INVISIBLE = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0") | frozenset(
    chr(code)
    for start, end in ((0x180B, 0x180F), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF))
    for code in range(start, end + 1)
)
_TOP_FIELDS = ("departments", "excluded_paths", "roles", "paths")


def valid_segment(segment: str) -> bool:
    """Tell whether one folder or file name is safe to use in a path or a path rule."""
    # Windows drops a dot or space at the end, and one at the start is easy to miss.
    if not segment or segment[-1] in ". " or segment[0] == " ":
        return False
    # An accent with no letter before it would join the "/" in front of it.
    if unicodedata.category(segment[0]).startswith("M"):
        return False
    if segment.split(".")[0].rstrip(" ").casefold() in _RESERVED:
        return False
    return all(_valid_character(character) for character in segment)


def _valid_character(character: str) -> bool:
    if character in _PATH_SIGNS:
        return True
    category = unicodedata.category(character)
    # Letters, accents and digits. This leaves out control, invisible, text-reversing,
    # private and unassigned characters, and every other kind of space.
    if character in _INVISIBLE or not (category[0] in "LM" or category == "Nd"):
        return False
    # A tag such as <wide> or <font> marks a styled copy of another letter. <compat> stays
    # allowed, because ordinary Thai letters carry it.
    decomposition = unicodedata.decomposition(character)
    return not decomposition.startswith("<") or decomposition.startswith("<compat>")


def same_form(segment: str) -> str:
    """Return the name in one Unicode form. Only for comparing: a file opens by its own name."""
    return unicodedata.normalize("NFC", segment)


class AccessConfigError(ValueError):
    """The access file is wrong. The text gives positions, never names from the file."""

    def __init__(self, problem: str) -> None:
        super().__init__(f"{ACCESS_CONFIG_VARIABLE}: {problem}")


@dataclass(frozen=True)
class AccessConfig:
    departments: frozenset[str]
    roles: Mapping[str, frozenset[str]]
    path_rules: Mapping[tuple[str, ...], str]
    # Look-alike keys, because an exclusion applies in every spelling.
    excluded: tuple[tuple[str, ...], ...]
    # Of the file's exact bytes, so it can be compared with a saved copy.
    sha256: str


def load_access_config(path: str | Path) -> AccessConfig:
    """Read and check one customer's access file. Raises AccessConfigError if it is wrong."""
    data, sha256 = _read_toml(path)

    # Missing before unknown: a misspelled field is both, and the missing one says what to write.
    for field in _TOP_FIELDS:
        if field not in data:
            raise AccessConfigError(f"{field} is missing")
    if len(data) > len(_TOP_FIELDS):
        raise AccessConfigError(f"unknown field; only {', '.join(_TOP_FIELDS)} are allowed")

    departments = _read_departments(data["departments"])
    roles = _read_roles(data["roles"], departments)
    readable = frozenset().union(*roles.values())
    for number, department in enumerate(departments, 1):
        # Its documents would be stored and never found, which looks like missing content.
        if department not in readable:
            raise AccessConfigError(f"department {number} can be read by no role")

    excluded = _read_excluded(data["excluded_paths"])
    return AccessConfig(
        departments=frozenset(departments),
        roles=MappingProxyType(roles),
        path_rules=MappingProxyType(_read_path_rules(data["paths"], departments, excluded)),
        excluded=excluded,
        sha256=sha256,
    )


def _read_toml(path: str | Path) -> tuple[dict[str, object], str]:
    """Return what the file says, and the SHA-256 of its bytes."""
    # Every raise is outside the except blocks. Raising inside one attaches the original
    # error, and those carry file contents: UnicodeDecodeError holds the whole file.
    problem = None
    data: dict[str, object] = {}
    content = b""
    try:
        # Read once, so the fingerprint always belongs to the rules that are checked here.
        content = Path(path).read_bytes()
        # utf-8-sig also accepts the invisible mark that Windows tools put at the start.
        data = tomllib.loads(content.decode("utf-8-sig"))
    except OSError:
        problem = "the file cannot be read"
    except UnicodeDecodeError:
        problem = "the file is not UTF-8 text"
    except (ValueError, RecursionError) as error:
        # tomllib can quote a key from the file, so keep only the position it reports.
        position = re.search(r"at (line \d+, column \d+|end of document)\)$", str(error))
        problem = "the file is not valid TOML" + (f" ({position[0]}" if position else "")
    if problem is not None:
        raise AccessConfigError(problem)
    return data, hashlib.sha256(content).hexdigest()


def _filled_list(value: object, name: str) -> list[object]:
    # A plain string would otherwise be read letter by letter.
    if not isinstance(value, list):
        raise AccessConfigError(f"{name} must be a list")
    if not value:
        raise AccessConfigError(f"{name} is empty")
    return value


def _check_name(value: object, place: str) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise AccessConfigError(
            f"{place} is not a valid name (a lowercase letter, then up to 63 of a-z, 0-9, _ and -)"
        )
    return value


def _read_departments(value: object) -> tuple[str, ...]:
    departments: list[str] = []
    for number, item in enumerate(_filled_list(value, "departments"), 1):
        department = _check_name(item, f"department {number}")
        if department in departments:
            raise AccessConfigError(f"department {number} is repeated")
        departments.append(department)
    return tuple(departments)


def _read_roles(value: object, departments: tuple[str, ...]) -> dict[str, frozenset[str]]:
    if not isinstance(value, dict):
        raise AccessConfigError("roles must be a table")
    if not value:
        raise AccessConfigError("roles is empty")

    roles: dict[str, frozenset[str]] = {}
    for number, (role, allowed) in enumerate(value.items(), 1):
        place = f"role {number}"
        _check_name(role, place)
        if not isinstance(allowed, list):
            raise AccessConfigError(f"{place} must be a list of departments")
        if not allowed:
            raise AccessConfigError(f"{place} has no departments")
        # Checked by value, not with a set, because a wrong item may be a list or a table.
        if any(item not in departments for item in allowed):
            raise AccessConfigError(f"{place} uses a department that is not declared")
        if len(set(allowed)) != len(allowed):
            raise AccessConfigError(f"{place} has a repeated department")
        roles[role] = frozenset(allowed)
    return roles


def _path_segments(value: object, place: str) -> tuple[str, ...]:
    segments = tuple(value.split("/")) if isinstance(value, str) else ()
    # department_for refuses the same names, so such a rule could never match.
    if not segments or not all(valid_segment(segment) for segment in segments):
        raise AccessConfigError(
            f"{place} is not a valid path (names of letters, digits, spaces and . _ - ( ) & ' , "
            "joined by /; no space at the start, no dot or space at the end, "
            "and no name that Windows reserves)"
        )
    return tuple(same_form(segment) for segment in segments)


def _look_alike(segments: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(look_alike_key(segment) for segment in segments)


def _read_excluded(value: object) -> tuple[tuple[str, ...], ...]:
    # An empty list is allowed here: it says openly that nothing is excluded.
    if not isinstance(value, list):
        raise AccessConfigError("excluded_paths must be a list")
    excluded: FolderIndex[None] = FolderIndex()
    folders: list[tuple[str, ...]] = []
    for number, item in enumerate(value, 1):
        segments = _look_alike(_path_segments(item, f"excluded path {number}"))
        if any(len(other) == len(segments) for other, _ in excluded.find(segments)):
            raise AccessConfigError(f"excluded path {number} is repeated")
        excluded.add(segments, None)
        folders.append(segments)
    return tuple(folders)


def _read_path_rules(
    value: object, departments: tuple[str, ...], excluded: tuple[tuple[str, ...], ...]
) -> dict[tuple[str, ...], str]:
    rules: dict[tuple[str, ...], str] = {}
    # Look-alike key -> (rule number, department, overrides). Rules are compared by key, so
    # two that differ only in case or spelling cannot hide a disagreement.
    seen: dict[tuple[str, ...], tuple[int, str, object]] = {}
    # The same in an index: a customer can have thousands of rules.
    known: FolderIndex[int] = FolderIndex()
    closed: FolderIndex[int] = FolderIndex()
    for position, prefix in enumerate(excluded, 1):
        closed.add(prefix, position)

    for number, rule in enumerate(_filled_list(value, "paths"), 1):
        place = f"path rule {number}"
        if not isinstance(rule, dict):
            raise AccessConfigError(f"{place} must be a table")
        for field in ("path", "department"):
            if field not in rule:
                raise AccessConfigError(f"{place} has no {field}")
        if not rule.keys() <= {"path", "department", "overrides"}:
            raise AccessConfigError(
                f"{place} has an unknown field; only path, department and overrides are allowed"
            )

        segments = _path_segments(rule["path"], place)
        folded = _look_alike(segments)
        department = rule["department"]
        if department not in departments:
            raise AccessConfigError(f"{place} uses a department that is not declared")
        for other, earlier in known.find(folded):
            if len(other) == len(folded):
                raise AccessConfigError(f"{place} repeats path rule {earlier}")
        around = [position for _, position in closed.find(folded)]
        if around:
            raise AccessConfigError(f"{place} is inside excluded path {min(around)}")

        rules[segments] = department
        seen[folded] = (number, department, rule.get("overrides"))
        known.add(folded, number)

    # A second pass, because the rule above may come later in the file.
    for folded, (number, department, overrides) in seen.items():
        outer = [other for other, _ in known.find(folded) if len(other) < len(folded)]
        # The first one is the longest, so it is the rule this one would otherwise fall under.
        above = seen[outer[0]] if outer else None
        if above is None or above[1] == department:
            if overrides is not None:
                raise AccessConfigError(f"path rule {number} has an overrides that replaces nothing")
        elif overrides != above[1]:
            raise AccessConfigError(
                f"path rule {number} changes the department of path rule {above[0]}, "
                "so its overrides must name the department it replaces"
            )
    return rules


def _configured_access() -> AccessConfig | None:
    """Return the customer's access rules, or None if somebody chose the demo."""
    setting = os.environ.get(ACCESS_CONFIG_VARIABLE)
    # Absent does not mean the demo. A customer who forgets or misspells the setting would run
    # with roles that nobody there decided on, and nothing would say so.
    if setting is None:
        raise AccessConfigError(
            f'set it to the path of your access file, or to "{DEMO}" for the demo rules'
        )
    # Only this exact word. Guessing at "Demo" or "true" would open the demo rules by mistake.
    if setting == DEMO:
        return None
    if not setting.strip():
        raise AccessConfigError("the setting is empty")
    return load_access_config(setting)


# Read once, on import, so a wrong file stops every program before it serves anything.
ACCESS_CONFIG: AccessConfig | None = _configured_access()

# Which rules this program uses: the fingerprint of the customer's file, or the word for the demo.
ACCESS_RULES: str = DEMO if ACCESS_CONFIG is None else ACCESS_CONFIG.sha256

_DEMO_ROLE_DEPARTMENTS: Mapping[str, frozenset[str]] = MappingProxyType({
    "new_hire": frozenset({"onboarding", "general"}),
    "hr": frozenset({"people", "onboarding", "general"}),
    "finance": frozenset({"finance", "onboarding", "general"}),
    "engineer": frozenset({"engineering", "onboarding", "general"}),
})

# Keep every role's access policy in one source-of-truth table.
ROLE_DEPARTMENTS: Mapping[str, frozenset[str]] = (
    _DEMO_ROLE_DEPARTMENTS if ACCESS_CONFIG is None else ACCESS_CONFIG.roles
)

# Derive valid labels from the access table so a second department list cannot drift.
KNOWN_DEPARTMENTS = frozenset({
    department
    for departments in ROLE_DEPARTMENTS.values()
    for department in departments
})


def allowed_departments(role: object) -> frozenset[str]:
    # Reject missing, non-string, wrongly formatted, and unknown roles before lookup.
    if not isinstance(role, str) or role not in ROLE_DEPARTMENTS:
        raise ValueError(f"Unknown role: {role!r}")

    # Return the immutable policy value so callers cannot change the shared table.
    return ROLE_DEPARTMENTS[role]
