import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

ACCESS_CONFIG_VARIABLE = "ACCESS_CONFIG_PATH"

# Lowercase only, so two names can never differ in a way a reader would miss.
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# The characters department_for accepts in a document path. Any other rule could never match.
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._-]*[A-Za-z0-9_-]")
_TOP_FIELDS = ("departments", "excluded_paths", "roles", "paths")


class AccessConfigError(ValueError):
    """The access file is wrong. The text gives positions, never names from the file."""

    def __init__(self, problem: str) -> None:
        super().__init__(f"{ACCESS_CONFIG_VARIABLE}: {problem}")


@dataclass(frozen=True)
class AccessConfig:
    departments: frozenset[str]
    roles: Mapping[str, frozenset[str]]
    path_rules: Mapping[tuple[str, ...], str]
    # Casefolded, because exclusions ignore upper and lower case.
    excluded: tuple[tuple[str, ...], ...]


def load_access_config(path: str | Path) -> AccessConfig:
    """Read and check one customer's access file. Raises AccessConfigError if it is wrong."""
    data = _read_toml(path)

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
    )


def _read_toml(path: str | Path) -> dict[str, object]:
    # Every raise is outside the except blocks. Raising inside one attaches the original
    # error, and those carry file contents: UnicodeDecodeError holds the whole file.
    problem = None
    data: dict[str, object] = {}
    try:
        # utf-8-sig also accepts the invisible mark that Windows tools put at the start.
        data = tomllib.loads(Path(path).read_bytes().decode("utf-8-sig"))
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
    return data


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
    if not segments or any(_PATH_SEGMENT.fullmatch(segment) is None for segment in segments):
        raise AccessConfigError(
            f"{place} is not a valid path (folder names of A-Z, a-z, 0-9, . _ and -, joined by /)"
        )
    return segments


def _casefolded(segments: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(segment.casefold() for segment in segments)


def _read_excluded(value: object) -> tuple[tuple[str, ...], ...]:
    # An empty list is allowed here: it says openly that nothing is excluded.
    if not isinstance(value, list):
        raise AccessConfigError("excluded_paths must be a list")
    excluded: list[tuple[str, ...]] = []
    for number, item in enumerate(value, 1):
        segments = _casefolded(_path_segments(item, f"excluded path {number}"))
        if segments in excluded:
            raise AccessConfigError(f"excluded path {number} is repeated")
        excluded.append(segments)
    return tuple(excluded)


def _read_path_rules(
    value: object, departments: tuple[str, ...], excluded: tuple[tuple[str, ...], ...]
) -> dict[tuple[str, ...], str]:
    rules: dict[tuple[str, ...], str] = {}
    # Casefolded path -> (rule number, department, overrides). Rules are compared ignoring
    # case, so two that differ only in case cannot hide a disagreement.
    seen: dict[tuple[str, ...], tuple[int, str, object]] = {}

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
        folded = _casefolded(segments)
        department = rule["department"]
        if department not in departments:
            raise AccessConfigError(f"{place} uses a department that is not declared")
        if folded in seen:
            raise AccessConfigError(f"{place} repeats path rule {seen[folded][0]}")
        for position, prefix in enumerate(excluded, 1):
            if folded[: len(prefix)] == prefix:
                raise AccessConfigError(f"{place} is inside excluded path {position}")

        rules[segments] = department
        seen[folded] = (number, department, rule.get("overrides"))

    # A second pass, because the rule above may come later in the file.
    for folded, (number, department, overrides) in seen.items():
        above = next(
            (seen[folded[:size]] for size in range(len(folded) - 1, 0, -1) if folded[:size] in seen),
            None,
        )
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
    setting = os.environ.get(ACCESS_CONFIG_VARIABLE)
    # Only a setting that is absent means the demo. An empty one is a mistake, and falling
    # back would give the customer's roles access that nobody decided on.
    if setting is None:
        return None
    if not setting.strip():
        raise AccessConfigError("the setting is empty")
    return load_access_config(setting)


# Read once, on import, so a wrong file stops every program before it serves anything.
ACCESS_CONFIG: AccessConfig | None = _configured_access()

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
