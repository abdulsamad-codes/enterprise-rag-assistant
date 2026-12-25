"""Roles, departments and path rules come from a file each customer owns (FR-25).

A file that is set but wrong must stop the program. It must never fall back to the demo
tables, because those would give the customer's roles access nobody decided on.
"""

import json
import os
import re
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from src.core import config
from src.ingestion import departments

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config" / "access.example.toml"

VALID = """
departments = ["staff", "payroll", "zebra"]
excluded_paths = ["money/private"]

[roles]
worker = ["staff"]
accountant = ["staff", "payroll"]
keeper = ["zebra"]

[[paths]]
path = "guide"
department = "staff"

[[paths]]
path = "money"
department = "payroll"

[[paths]]
path = "money/public"
department = "staff"
overrides = "payroll"
"""


def _rule(path, department, overrides=None):
    rule = f"\n[[paths]]\npath = {json.dumps(path)}\ndepartment = {json.dumps(department)}\n"
    return rule + (f"overrides = {json.dumps(overrides)}\n" if overrides else "")


def _changed(old, new):
    assert VALID.count(old) == 1, old
    return VALID.replace(old, new)


def _file(tmp_path, content):
    path = tmp_path / "access.toml"
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def _refusal(path):
    """Load a file that must be refused and return the error."""
    with pytest.raises(ValueError) as caught:
        config.load_access_config(path)
    assert isinstance(caught.value, config.AccessConfigError)
    return caught.value


# --- A correct file ---------------------------------------------------------------


def test_a_correct_file_gives_its_roles_departments_and_paths(tmp_path):
    loaded = config.load_access_config(_file(tmp_path, VALID))

    assert loaded.departments == {"staff", "payroll", "zebra"}
    assert loaded.roles == {
        "worker": {"staff"}, "accountant": {"staff", "payroll"}, "keeper": {"zebra"},
    }
    assert loaded.path_rules == {
        ("guide",): "staff", ("money",): "payroll", ("money", "public"): "staff",
    }
    assert loaded.excluded == (("money", "private"),)


def test_the_loaded_tables_are_read_only(tmp_path):
    loaded = config.load_access_config(_file(tmp_path, VALID))

    with pytest.raises(TypeError):
        loaded.roles["worker"] = frozenset({"payroll"})
    with pytest.raises(TypeError):
        loaded.path_rules[("money",)] = "staff"
    assert isinstance(loaded.departments, frozenset)
    assert all(isinstance(allowed, frozenset) for allowed in loaded.roles.values())


def test_the_example_file_is_exactly_the_built_in_demo():
    # Two copies of one policy. This is what keeps them the same.
    example = config.load_access_config(EXAMPLE)

    assert example.roles == config.ROLE_DEPARTMENTS
    assert example.departments == config.KNOWN_DEPARTMENTS
    assert example.path_rules == departments.DEPARTMENT_MAPPINGS
    assert set(example.excluded) == set(departments.EXCLUDED_PREFIXES)


def test_a_file_saved_by_windows_tools_is_accepted(tmp_path):
    # PowerShell and Notepad can put an invisible mark at the start, and use CRLF.
    content = b"\xef\xbb\xbf" + VALID.replace("\n", "\r\n").encode()

    assert config.load_access_config(_file(tmp_path, content)).departments


def test_no_excluded_paths_can_be_stated_openly(tmp_path):
    text = _changed('["money/private"]', "[]")

    assert config.load_access_config(_file(tmp_path, text)).excluded == ()


def test_overrides_names_the_nearest_rule_above_in_any_order(tmp_path):
    # The deepest rule comes first, so the order in the file cannot matter.
    text = _changed("[[paths]]\npath = \"guide\"", _rule("money/public/pay", "payroll", "staff")
                    + "\n[[paths]]\npath = \"guide\"")

    loaded = config.load_access_config(_file(tmp_path, text))

    assert loaded.path_rules[("money", "public", "pay")] == "payroll"


def test_a_rule_inside_another_may_repeat_its_department(tmp_path):
    loaded = config.load_access_config(_file(tmp_path, VALID + _rule("money/tax", "payroll")))

    assert loaded.path_rules[("money", "tax")] == "payroll"


# --- Files that must be refused ---------------------------------------------------

STAFF_ROLE = 'worker = ["staff"]'
LIST = 'departments = ["staff", "payroll", "zebra"]'

REFUSED = {
    # Departments
    "role uses an undeclared department":
        (_changed(STAFF_ROLE, 'worker = ["staff", "zebro"]'), "role 1.*not declared"),
    "path uses an undeclared department":
        (VALID + _rule("extra", "zebro"), "path rule 4.*not declared"),
    "a department no role can read":
        (_changed(LIST, 'departments = ["staff", "payroll", "zebra", "zebro"]'),
         "department 4.*no role"),
    "a department declared twice":
        (_changed(LIST, 'departments = ["staff", "payroll", "zebra", "zebra"]'),
         "department 4.*repeated"),
    "no departments": (_changed(LIST, "departments = []"), "departments.*empty"),
    # Roles
    "a role with no departments": (_changed(STAFF_ROLE, "worker = []"), "role 1.*no departments"),
    "a role that lists a department twice":
        (_changed(STAFF_ROLE, 'worker = ["staff", "staff"]'), "role 1.*repeated"),
    "no roles":
        (re.sub(r"(?s)\[roles\].*?\n\n", "[roles]\n\n", VALID), "roles.*empty"),
    # Path rules that repeat or disagree
    "the same path twice, disagreeing":
        (VALID + _rule("guide", "zebra"), "path rule 4.*repeats path rule 1"),
    "the same path twice, agreeing":
        (VALID + _rule("guide", "staff"), "path rule 4.*repeats path rule 1"),
    "the same path in another case":
        (VALID + _rule("Guide", "zebra"), "path rule 4.*repeats path rule 1"),
    "a rule inside another that disagrees silently":
        (VALID + _rule("money/zebra", "zebra"), "path rule 4.*path rule 2.*overrides"),
    "a silent disagreement with the nearest rule":
        (VALID + _rule("money/public/pay", "payroll"), "path rule 4.*path rule 3.*overrides"),
    "a silent disagreement hidden by case":
        (VALID + _rule("Money/zebra", "zebra"), "path rule 4.*path rule 2.*overrides"),
    "overrides names the wrong department":
        (VALID + _rule("money/zebra", "zebra", "staff"), "path rule 4.*overrides"),
    "overrides with no rule above":
        (VALID + _rule("extra", "zebra", "staff"), "path rule 4.*overrides"),
    "overrides that changes nothing":
        (VALID + _rule("money/tax", "payroll", "payroll"), "path rule 4.*overrides"),
    "a rule for an excluded path":
        (VALID + _rule("money/private", "payroll"), "path rule 4.*excluded path 1"),
    "a rule inside an excluded path, in another case":
        (VALID + _rule("money/PRIVATE/x", "payroll"), "path rule 4.*excluded path 1"),
    "an excluded path repeated in another case":
        (_changed('["money/private"]', '["money/private", "Money/private"]'),
         "excluded path 2.*repeated"),
    "no path rules":
        (VALID.split("[[paths]]")[0].replace("[roles]", "paths = []\n[roles]"), "paths.*empty"),
    # Fields
    "an unknown field at the top": ("zebra_mode = true\n" + VALID, "unknown field"),
    "an unknown field in a path rule":
        (VALID + _rule("extra", "zebra") + "zebra_note = 1\n", "path rule 4.*unknown field"),
    "a rule without a department":
        (VALID + '\n[[paths]]\npath = "extra"\n', "path rule 4.*department"),
    "a rule without a path":
        (VALID + '\n[[paths]]\ndepartment = "zebra"\n', "path rule 4.*path"),
    "departments missing": (_changed(LIST, ""), "departments.*missing"),
    "excluded_paths missing":
        (_changed('excluded_paths = ["money/private"]', ""), "excluded_paths.*missing"),
    "roles missing": (re.sub(r"(?s)\[roles\].*?\n\n", "", VALID), "roles.*missing"),
    "paths missing": (VALID.split("[[paths]]")[0], "paths.*missing"),
    # Values of the wrong kind. A plain string would otherwise be read letter by letter.
    "departments is a string": (_changed(LIST, 'departments = "staff"'), "departments.*list"),
    "a department is a number": (_changed(LIST, 'departments = ["staff", 7]'), "department 2"),
    "a role is a string": (_changed(STAFF_ROLE, 'worker = "staff"'), "role 1.*list"),
    "a role holds a number": (_changed(STAFF_ROLE, "worker = [7]"), "role 1"),
    "roles is a list": (re.sub(r"(?s)\[roles\].*?\n\n", "", VALID).replace(
        "excluded_paths", 'roles = ["worker"]\nexcluded_paths'), "roles.*table"),
    "a path is a number": (VALID + '\n[[paths]]\npath = 7\ndepartment = "zebra"\n', "path rule 4"),
    "paths is not a list of tables":
        (VALID.split("[[paths]]")[0].replace("[roles]", 'paths = ["guide"]\n[roles]'), "path rule 1.*table"),
    "excluded_paths is a string":
        (_changed('["money/private"]', '"money/private"'), "excluded_paths.*list"),
    # Not TOML at all
    "an empty file": ("", "missing"),
    "broken syntax": (VALID + "\n[[paths]\n", "not valid TOML.*line"),
    "a role defined twice": (_changed(STAFF_ROLE, STAFF_ROLE + '\nworker = ["zebra"]'), "not valid TOML"),
    "a key TOML would quote in its error":
        (VALID + "\nx = {zebra_key = 1, zebra_key = 2}\n", "not valid TOML.*line"),
}


@pytest.mark.parametrize(("text", "problem"), REFUSED.values(), ids=REFUSED.keys())
def test_a_wrong_file_is_refused_with_the_problem_and_not_the_contents(tmp_path, text, problem):
    error = _refusal(_file(tmp_path, text))
    message = str(error)

    assert re.search(problem, message, re.IGNORECASE), message
    assert "ACCESS_CONFIG_PATH" in message
    # Numbers point at the mistake. The names are the customer's and stay out of logs.
    shown = "".join(traceback.format_exception(error, chain=True)).split("AccessConfigError", 1)[1]
    names = {name for name in re.findall(r'"([^"\n]+)"', text) if len(name) > 2}
    assert not [name for name in names | {"zebr", "worker", "accountant"} if name in shown]
    # An error report may follow these links even when a traceback hides them.
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("name", ["", " ", " staff", "Staff", "sta ff", "staff\n", "$taff", "s" * 65, "ſtaff"])
def test_a_name_that_is_easy_to_misread_is_refused(tmp_path, name):
    # "Staff" next to "staff", or a space at the end, looks the same to a reader.
    as_department = _changed(LIST, f'departments = ["staff", "payroll", "zebra", {json.dumps(name)}]')
    as_role = _changed(STAFF_ROLE, f"{STAFF_ROLE}\n{json.dumps(name)} = [\"staff\"]")

    assert "department 4" in str(_refusal(_file(tmp_path, as_department))).lower()
    assert "role 2" in str(_refusal(_file(tmp_path, as_role))).lower()


@pytest.mark.parametrize(
    "path",
    ["", "/extra", "extra/", "extra//x", "../extra", "extra/../x", "./extra", "extra\\x",
     "C:/extra", "extra.", "extra ", "extra\n", "extra/*"],
)
def test_a_path_that_no_document_could_match_is_refused(tmp_path, path):
    # department_for refuses such a document path, so the rule would silently do nothing.
    as_rule = VALID + _rule(path, "zebra")
    as_excluded = _changed('["money/private"]', f'["money/private", {json.dumps(path)}]')

    assert "path rule 4" in str(_refusal(_file(tmp_path, as_rule))).lower()
    assert "excluded path 2" in str(_refusal(_file(tmp_path, as_excluded))).lower()


def test_a_missing_file_is_refused(tmp_path):
    assert "cannot be read" in str(_refusal(tmp_path / "zebra.toml"))


def test_a_folder_is_refused(tmp_path):
    assert "cannot be read" in str(_refusal(tmp_path))


def test_a_file_that_is_not_utf8_is_refused(tmp_path):
    error = _refusal(_file(tmp_path, VALID.encode("utf-16")))

    assert "UTF-8" in str(error)
    # UnicodeDecodeError carries the whole file, so it must not be attached.
    assert error.__context__ is None


# --- The whole program, started with the setting ----------------------------------
# A new process each time, because the tables are read once, when Python loads them.


def _run(code, setting=None, *arguments):
    environment = {k: v for k, v in os.environ.items() if k != "ACCESS_CONFIG_PATH"}
    if setting is not None:
        environment["ACCESS_CONFIG_PATH"] = str(setting)
    command = [sys.executable, "-c", code] if code else [sys.executable, *arguments]
    return subprocess.run(command, cwd=ROOT, env=environment, capture_output=True,
                          text=True, encoding="utf-8", timeout=60)


SHOW = """
import json
from src.core.config import KNOWN_DEPARTMENTS, ROLE_DEPARTMENTS, allowed_departments
from src.ingestion.departments import department_for
def ask(function, value):
    try:
        found = function(value)
        return found if isinstance(found, str) else sorted(found)
    except ValueError:
        return "refused"
print(json.dumps({
    "known": sorted(KNOWN_DEPARTMENTS),
    "roles": sorted(ROLE_DEPARTMENTS),
    "worker": ask(allowed_departments, "worker"),
    "hr": ask(allowed_departments, "hr"),
    "paths": [ask(department_for, path) for path in (
        "guide/a.md", "money/a.md", "money/public/a.md", "money/publicity/a.md",
        "money/Private/a.md", "people-group/a.md")],
}))
"""


def test_the_demo_tables_are_used_only_when_they_are_chosen():
    # tests/test_access_choice.py checks what happens without a choice.
    assert _run(SHOW).returncode != 0

    shown = json.loads(_run(SHOW, "demo").stdout)

    assert shown["known"] == ["engineering", "finance", "general", "onboarding", "people"]
    assert shown["roles"] == ["engineer", "finance", "hr", "new_hire"]
    assert shown["paths"][-1] == "people"


def test_with_the_setting_only_the_customers_tables_are_used(tmp_path):
    shown = json.loads(_run(SHOW, _file(tmp_path, VALID)).stdout)

    assert shown == {
        "known": ["payroll", "staff", "zebra"],
        "roles": ["accountant", "keeper", "worker"],
        "worker": ["staff"],
        # Nothing of the demo is left behind, neither its roles nor its paths.
        "hr": "refused",
        "paths": ["staff", "payroll", "staff", "payroll", "refused", "refused"],
    }


def test_a_customers_strict_rule_is_not_missed_because_of_case(tmp_path):
    # "money/public" is wide, and "money/public/Pay" inside it is strict.
    path = _file(tmp_path, VALID + _rule("money/public/Pay", "payroll", "staff"))
    code = """
import json, sys
from src.ingestion.departments import department_for
def ask(path):
    try:
        return department_for(path)
    except ValueError:
        return "refused"
print(json.dumps([ask(path) for path in (
    "money/public/Pay/a.md", "money/public/pay/a.md", "money/public/PAY/a.md",
    "money/Public/Pay/a.md", "money/Public/a.md", "money/public/A.md")]))
"""
    done = _run(code, path)

    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [
        "payroll", "refused", "refused", "refused", "refused", "staff"]


@pytest.mark.parametrize("start", ["import src.api.app", "import src.cli", "import src.ingestion.ingest"])
def test_a_wrong_file_stops_every_program_that_uses_it(tmp_path, start):
    path = _file(tmp_path, _changed(STAFF_ROLE, 'worker = ["zebro"]'))

    done = _run(f"{start}\nprint('started')", path)

    assert done.returncode != 0
    assert "started" not in done.stdout
    assert "role 1" in done.stderr.lower()
    assert "zebro" not in done.stderr


@pytest.mark.parametrize(
    ("setting", "problem"),
    [("", "the setting is empty"), ("   ", "the setting is empty"), ("no/such/file.toml", "the file cannot be read")],
    ids=["empty", "spaces", "missing"],
)
def test_a_setting_that_leads_nowhere_does_not_mean_the_demo(setting, problem):
    done = _run("import src.core.config\nprint('started')", setting)

    assert done.returncode != 0
    assert "started" not in done.stdout
    assert f"ACCESS_CONFIG_PATH: {problem}" in done.stderr


# --- Documents that are already stored --------------------------------------------

STORE = """
import csv, hashlib, sys
from pathlib import Path
from src.core.chunk_store import ChunkStore
from src.core.config import KNOWN_DEPARTMENTS
from src.ingestion.departments import department_for
from src.ingestion.ingest import ingest
folder, action = Path(sys.argv[1]), sys.argv[2]
store = ChunkStore(str(folder / "chunks.db"))
if action == "ingest":
    with (folder / "manifest.csv").open("w", encoding="utf-8", newline="") as handle:
        rows = csv.writer(handle)
        rows.writerow(["source_path", "department", "sha256"])
        for name in ("guide/a.md", "money/b.md"):
            page = folder / department_for(name) / name
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_bytes(b"# Page\\n\\nSome text.\\n")
            rows.writerow([name, department_for(name), hashlib.sha256(page.read_bytes()).hexdigest()])
    ingest(folder / "manifest.csv", folder, store)
print(sorted((c.document_id, c.department) for c in store.get_chunks(KNOWN_DEPARTMENTS)))
store.close()
"""


def test_a_changed_mapping_reaches_stored_documents_at_the_next_ingestion(tmp_path):
    script = tmp_path / "store.py"
    script.write_text(f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{STORE}", encoding="utf-8")
    before = tmp_path / "before.toml"
    before.write_text(VALID, encoding="utf-8")
    # The guide moves from staff to payroll, and the money folder to zebra.
    after = tmp_path / "after.toml"
    after.write_text(
        _changed('path = "guide"\ndepartment = "staff"', 'path = "guide"\ndepartment = "payroll"')
        .replace('path = "money"\ndepartment = "payroll"', 'path = "money"\ndepartment = "zebra"')
        .replace('overrides = "payroll"', 'overrides = "zebra"'),
        encoding="utf-8",
    )

    def run(setting, action):
        done = _run(None, setting, str(script), str(tmp_path), action)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    old = "[('guide/a.md', 'staff'), ('money/b.md', 'payroll')]"
    assert run(before, "ingest") == old
    # The label is stored with the text, so a new mapping alone changes nothing yet.
    assert run(after, "show") == old
    assert run(after, "ingest") == "[('guide/a.md', 'payroll'), ('money/b.md', 'zebra')]"


def test_a_removed_department_hides_its_stored_documents_at_once(tmp_path):
    script = tmp_path / "store.py"
    script.write_text(f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{STORE}", encoding="utf-8")
    before = tmp_path / "before.toml"
    before.write_text(VALID, encoding="utf-8")
    after = tmp_path / "after.toml"
    after.write_text(
        'departments = ["staff"]\nexcluded_paths = []\n[roles]\nworker = ["staff"]\n'
        + _rule("guide", "staff"), encoding="utf-8")

    assert _run(None, before, str(script), str(tmp_path), "ingest").returncode == 0
    shown = _run(None, after, str(script), str(tmp_path), "show")

    assert shown.stdout.strip() == "[('guide/a.md', 'staff')]", shown.stderr
