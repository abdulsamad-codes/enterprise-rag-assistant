"""A customer with thousands of folder rules must not wait for minutes.

Each page and each rule was compared with every rule. FolderIndex finds the few rules that can
match first, and only those are compared. It may never miss one: a page whose folder only looks
like a strict one would then get the wider rule above it.

The tests count comparisons, not seconds, so a busy computer cannot make them fail.
"""

import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from src.core import config, look_alikes

ROOT = Path(__file__).resolve().parents[1]
BETA = "\u03b2"


@pytest.fixture
def new_index():
    # Imported here, so the other tests still run while the class does not exist.
    from src.core.look_alikes import FolderIndex

    return FolderIndex


def _slow_find(folders, path):
    """The rule in its simplest form: compare the path with every folder."""
    found = [(folder, value) for value, folder in enumerate(folders)
             if look_alikes.starts_like(path, folder)]
    return sorted(found, key=lambda item: -len(item[0]))


def _filled(new_index, folders):
    index = new_index()
    for value, folder in enumerate(folders):
        index.add(folder, value)
    return index


# --- The index gives the same answer as comparing everything ---


def test_it_returns_every_folder_around_a_path_the_most_specific_first(new_index):
    folders = [("a",), ("a", "b"), ("c",), ("a", "b", "c"), ("a", "x")]
    index = _filled(new_index, folders)

    assert list(index.find(("a", "b", "page.md"))) == [(("a", "b"), 1), (("a",), 0)]
    assert list(index.find(("a", "b"))) == [(("a", "b"), 1), (("a",), 0)]
    assert list(index.find(("b", "a"))) == []


def test_folders_of_the_same_depth_come_in_the_order_they_were_added(new_index):
    # Looking alike does not carry over: "o" looks like both, and they do not look alike.
    sigma, zero = "\u03c3", "0"
    looks = look_alikes.looks_like
    assert looks("\u03bf", sigma) and looks("\u03bf", zero) and not looks(sigma, zero)

    for folders in ([(sigma,), (zero,)], [(zero,), (sigma,)]):
        assert list(_filled(new_index, folders).find(("\u03bf",))) == [
            (folders[0], 0), (folders[1], 1)]


def test_an_empty_index_finds_nothing(new_index):
    assert list(new_index().find(("a",))) == []


def test_every_pair_of_characters_that_looks_alike_is_found(new_index):
    characters = sorted(set("".join(look_alikes._ROWS)))
    index = _filled(new_index, [(f"x{character}y",) for character in characters])
    pairs = 0

    for character in characters:
        found = {value for _, value in index.find((f"x{character}y",))}
        expected = {value for value, other in enumerate(characters)
                    if look_alikes.looks_like(f"x{character}y", f"x{other}y")}
        assert found == expected, f"U+{ord(character):04X}"
        pairs += len(expected) - 1
    assert pairs > 500


@pytest.mark.parametrize("first,second", [
    (f"stra{BETA}e", "strasse"),
    (f"{BETA}a{BETA}", f"ssa{BETA}"),
    (f"{BETA}a{BETA}", "bab"),
    (f"{BETA}{BETA}", "ssss"),
])
def test_greek_beta_is_found_as_b_and_as_sharp_s(new_index, first, second):
    assert look_alikes.looks_like(first, second)

    for stored, asked in ((first, second), (second, first)):
        assert list(_filled(new_index, [(stored,)]).find((asked, "page.md"))) == [((stored,), 0)]


def test_random_folders_give_the_same_answer_as_comparing_everything(new_index):
    chance = random.Random(20261226)  # The same folders on every run.
    letters = "ab0o1l5s6n\u03bd\u03bf\u03c3\u0456\u043e\u0431\u0455" + BETA
    matches = several = 0

    for _ in range(60):
        def folder(depth):
            return tuple("".join(chance.choices(letters, k=chance.randint(1, 2)))
                         for _ in range(depth))

        folders = list(dict.fromkeys(folder(chance.randint(1, 3)) for _ in range(60)))
        index = _filled(new_index, folders)
        for _ in range(40):
            path = folder(chance.randint(1, 4))
            expected = _slow_find(folders, path)
            assert list(index.find(path)) == expected, (folders, path)
            matches += bool(expected)
            several += len(expected) > 1
    # Otherwise the test would pass without testing anything.
    assert matches > 300 and several > 100


# --- Thousands of rules ---


def _customer_file(folder, count):
    lines = ['departments = ["staff", "payroll"]',
             "excluded_paths = [" + ", ".join(f'"old-{n}"' for n in range(count // 4)) + "]",
             "[roles]", 'worker = ["staff"]', 'accountant = ["staff", "payroll"]']
    for number in range(count):
        # A few rules inside another one, so that the check of `overrides` has work to do.
        inner = number % 10 == 9
        path = f"unit-{number - 1}/pay" if inner else f"unit-{number}"
        lines += ["[[paths]]", f'path = "{path}"',
                  f'department = "{"payroll" if inner else "staff"}"']
        lines += ['overrides = "staff"'] if inner else []
    path = folder / "access.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_loading_many_rules_does_not_compare_each_with_all_others(tmp_path, monkeypatch):
    count, compared, real = 400, [0], look_alikes._same_looks

    def counting(first, second):
        compared[0] += 1
        return real(first, second)

    path = _customer_file(tmp_path, count)
    monkeypatch.setattr(look_alikes, "_same_looks", counting)

    access = config.load_access_config(path)

    assert len(access.path_rules) == count
    # Comparing all with all needs more than 100,000. Each rule may need a few.
    assert 0 < compared[0] < 20 * count


LOOK_UP = """
import json
from src.core import look_alikes
from src.ingestion.departments import department_for
real, compared = look_alikes._same_looks, [0]
def counting(first, second):
    compared[0] += 1
    return real(first, second)
look_alikes._same_looks = counting
found, most = {}, 0
for path in PATHS:
    before = compared[0]
    try:
        found[path] = department_for(path)
    except ValueError as error:
        found[path] = str(error).split(":")[0]
    most = max(most, compared[0] - before)
print(json.dumps({"found": found, "most": most, "all": compared[0]}))
"""


def test_finding_the_rule_of_a_page_does_not_compare_it_with_all_rules(tmp_path):
    expected = {
        "unit-0/a.md": "staff",
        "unit-398/a.md": "staff",
        "unit-398/pay/a.md": "payroll",
        "unit-398/pays/a.md": "staff",
        "UNIT-398/a.md": "Path differs from its mapping rule in upper or lower case",
        "unit-398/p\u0430y/a.md": "Path looks like its mapping rule but is spelled differently",
        "old-99/a.md": "Path is explicitly excluded from ingestion",
        "\u043eld-99/a.md": "Path is explicitly excluded from ingestion",
        "nowhere/a.md": "Unmapped handbook path",
    }
    environment = {**os.environ, "ACCESS_CONFIG_PATH": str(_customer_file(tmp_path, 400))}

    # A program of its own, because the rules are read once, on import.
    result = subprocess.run(
        [sys.executable, "-c", LOOK_UP.replace("PATHS", ascii(list(expected)))],
        cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=60)

    assert result.returncode == 0, result.stderr
    shown = json.loads(result.stdout)
    assert shown["found"] == expected
    assert shown["all"] > 0
    # Today a page without a rule is compared with all 500.
    assert shown["most"] < 20


# --- The messages still name the right rule ---


def _rules(*rules, excluded=()):
    text = ('departments = ["staff", "payroll", "zebra"]\n'
            f"excluded_paths = {json.dumps(list(excluded))}\n"
            '[roles]\nworker = ["staff", "payroll", "zebra"]\n')
    for path, department, *overrides in rules:
        text += f'[[paths]]\npath = "{path}"\ndepartment = "{department}"\n'
        text += f'overrides = "{overrides[0]}"\n' if overrides else ""
    return text


@pytest.mark.parametrize("text,message", [
    # Between two excluded folders that both match, the message names the first in the file.
    (_rules(("a/b/c", "staff"), excluded=["a", "a/b"]), "path rule 1 is inside excluded path 1"),
    (_rules(("a/b/c", "staff"), excluded=["a/b", "a"]), "path rule 1 is inside excluded path 1"),
    (_rules(("x", "staff"), ("a", "staff"), ("\u0430", "staff")), "path rule 3 repeats path rule 2"),
    # The rule around it that counts is the longest one, wherever it is in the file.
    (_rules(("a/b/c", "staff", "payroll"), ("a", "payroll"), ("a/b", "zebra", "payroll")),
     "path rule 1 changes the department of path rule 3"),
    (_rules(("a", "staff"), ("a/b", "staff", "staff")),
     "path rule 2 has an overrides that replaces nothing"),
])
def test_the_message_names_the_same_rule_as_before(tmp_path, text, message):
    path = tmp_path / "access.toml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(config.AccessConfigError, match=message):
        config.load_access_config(path)
