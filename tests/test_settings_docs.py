"""Every setting is written down, with the default that the code really uses (NFR-06).

docs/settings.md has the table and .env.example the names. A setting that nobody can find is
either missed or guessed, and a wrong one can stop the service or open it.
"""

import ast
import re
from dataclasses import fields
from pathlib import Path

from src.api.limits import Limits

ROOT = Path(__file__).resolve().parents[1]
NAME = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
# Names in the code that a person does not set.
NOT_SETTINGS = {
    "ORT_DISABLE_TELEMETRY",  # We set this one ourselves, for a library.
}


def settings_in_the_code():
    """Every text in src/ that is written like the name of a setting."""
    found = set()
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(NAME, node.value):
                    found.add(node.value)
    return found - NOT_SETTINGS


def table():
    """The rows of docs/settings.md: name -> (needed, default)."""
    text = (ROOT / "docs" / "settings.md").read_text(encoding="utf-8")
    rows = re.findall(rf"^\| `({NAME})` \| ([^|]+) \| ([^|]+) \|", text, re.M)
    assert len(rows) == len({name for name, *_ in rows}), "a setting has two rows"
    return {name: (needed.strip(), default.strip()) for name, needed, default in rows}


def example_lines():
    return (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()


def test_the_search_for_settings_finds_them():
    # Without this, a search that finds nothing would make the tests below pass.
    assert {"API_TOKEN_SECRET", "OIDC_ISSUER", "LIMIT_QUESTIONS_AT_ONCE"} <= settings_in_the_code()


def test_every_setting_has_a_row_and_no_row_is_left_over():
    assert set(table()) == settings_in_the_code()


def test_every_setting_is_in_the_example_file_and_no_other():
    names = [match[1] for line in example_lines() if (match := re.match(rf"#?({NAME})=", line))]

    assert sorted(names) == sorted(settings_in_the_code())


def test_the_example_file_holds_no_value():
    # The file is public, and people copy it, so an example value would end up in use.
    with_value = [line for line in example_lines() if line and not re.fullmatch(rf"# .*|#|#?{NAME}=", line)]

    assert with_value == []


def test_the_limits_in_the_table_are_the_ones_in_the_code(monkeypatch):
    rows = {name: default for name, (_needed, default) in table().items() if name.startswith("LIMIT_")}
    assert len(rows) == len(fields(Limits))

    # Read back through the code, so the row of one limit cannot hold the number of another.
    for name, default in rows.items():
        monkeypatch.setenv(name, default.replace(",", ""))
    assert Limits.from_env() == Limits()


def test_the_settings_that_are_always_needed_are_in_the_steps_of_the_readme():
    # Somebody who follows the steps must end with a service that starts.
    needed = {name for name, (needed, _default) in table().items() if needed == "Yes"}
    assert needed == {"ACCESS_CONFIG_PATH", "API_TOKEN_SECRET", "GROQ_API_KEY"}

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    steps = readme.split("\n## Run the service\n")[1].split("\n## ")[0]
    assert needed <= set(re.findall(rf"\$env:({NAME}) = ", steps))
    # Filled in by everybody, so not hidden behind a "#" in the example file.
    assert needed == {line[:-1] for line in example_lines() if re.fullmatch(f"{NAME}=", line)}


def test_the_readme_leads_to_the_settings_and_starts_one_worker():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "(docs/settings.md)" in readme
    # A second worker would refuse the first one's tokens (AGENTS.md section 4, rule 10).
    assert re.findall(r"uvicorn .*", readme) == ["uvicorn src.api.app:app --workers 1"]
