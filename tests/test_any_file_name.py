"""Document paths and path rules may use spaces and the letters of any language (FR-25).

One name can be written in several ways that look the same. A page whose name only looks
like a strict rule must be refused. It must never fall back to a wider rule.

Characters that are easy to confuse are written as escapes, so this file shows them.
"""

import json
import os
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from src.core import config
from src.core.chunk_store import ChunkStore
from src.core.query_log import QueryLogger
from src.ingestion.departments import department_for
from src.ingestion.ingest import ingest
from src.ingestion.manifest import build_manifest

ROOT = Path(__file__).resolve().parents[1]

FRENCH = "R\u00e8glement"  # è as one character
FRENCH_SPLIT = "Re\u0300glement"  # the same name, with e and its accent as two characters
PRIVATE = "Salaires priv\u00e9s"
URDU = "\u0627\u0646\u0633\u0627\u0646\u06cc \u0648\u0633\u0627\u0626\u0644"  # Human resources
URDU_PAY = "\u062a\u0646\u062e\u0648\u0627\u06c1\u06cc\u06ba"  # Salaries

RULES = [
    ("HR", "everyone", None),
    ("HR/Pay", "strict", "everyone"),
    ("HR/Van", "strict", "everyone"),
    ("HR/Blog", "strict", "everyone"),
    ("HR/\u0421\u0435\u043a\u0440\u0435\u0442", "strict", "everyone"),  # Russian: Secret
    ("HR/\u039c\u03b9\u03c3\u03b8\u03bf\u03af", "strict", "everyone"),  # Greek: Salaries
    ("HR/Pay Policy", "strict", "everyone"),
    ("HR/Stra\u00dfe", "strict", "everyone"),  # ß, which is SS in capitals
    ("HR/\u0130K", "strict", "everyone"),  # Turkish capital I with a dot
    ("HR/list.md", "strict", "everyone"),
    ("HR/Ann's Pay", "strict", "everyone"),
    ("HR/\u06f2\u06f0\u06f2\u06f6", "strict", "everyone"),  # 2026 in Urdu digits
    (FRENCH, "everyone", None),
    (f"{FRENCH}/{PRIVATE}", "strict", "everyone"),
    (URDU, "everyone", None),
    (f"{URDU}/{URDU_PAY}", "strict", "everyone"),
    (f"{URDU}/\u06a9\u0627\u0645", "strict", "everyone"),  # Work, with an Urdu kaf
]


def _quoted(text):
    """Write a TOML string with every character escaped, so none can break the file itself."""
    return '"' + "".join(f"\\U{ord(character):08X}" for character in text) + '"'


def _access(rules, excluded=("HR/Caf\u00e9", "HR/Closed")):
    text = (
        'departments = ["everyone", "strict"]\n'
        f"excluded_paths = [{', '.join(_quoted(path) for path in excluded)}]\n"
        '[roles]\nworker = ["everyone"]\nmanager = ["everyone", "strict"]\n'
    )
    for path, department, overrides in rules:
        text += f'[[paths]]\npath = {_quoted(path)}\ndepartment = "{department}"\n'
        text += f'overrides = "{overrides}"\n' if overrides else ""
    return text


def _load(tmp_path, *arguments, **options):
    path = tmp_path / "access.toml"
    path.write_text(_access(*arguments, **options), encoding="utf-8")
    return config.load_access_config(path)


# Each group: a document path, and what the customer above must get for it.
ALLOWED = {
    "HR/HR Policy 2026.md": "everyone",
    "HR/Pay Policy/ranges 2026.md": "strict",
    "HR/R&D (final), Ann's notes.md": "everyone",
    "HR/Ann\u2019s notes.md": "everyone",  # curly apostrophe
    "HR/Ann's Pay/a.md": "strict",
    f"{FRENCH}/{FRENCH}.md": "everyone",
    f"{FRENCH}/{PRIVATE}/Ann\u00e9e 2026.md": "strict",
    f"{URDU}/\u0686\u06be\u0679\u06cc \u06f2\u06f0\u06f2\u06f6.md": "everyone",  # with Urdu digits
    f"{URDU}/{URDU_PAY}/a.md": "strict",
    "HR/\u091b\u0941\u091f\u094d\u091f\u0940 \u0928\u0940\u0924\u093f.md": "everyone",  # Hindi vowel signs
    "HR/\u0e04\u0e33\u0e41\u0e19\u0e30\u0e19\u0e33.md": "everyone",  # Thai, with the letter SARA AM
    "HR/\u5458\u5de5\u624b\u518c.md": "everyone",  # Chinese
    "HR/\u041e\u0442\u043f\u0443\u0441\u043a \u0438 HR.md": "everyone",  # Russian and Latin together
    "HR/\u0420\u0430\u0431\u043e\u0442\u0430/\u0413\u0440\u0430\u0444\u0438\u043a 2026.md": "everyone",  # Russian
    "HR/\u0421\u0435\u043a\u0440\u0435\u0442/a.md": "strict",
    "HR/\u0386\u03b4\u03b5\u03b9\u03b5\u03c2/\u0395\u03b3\u03c7\u03b5\u03b9\u03c1\u03af\u03b4\u03b9\u03bf.md": "everyone",  # Greek
    "HR/\u039c\u03b9\u03c3\u03b8\u03bf\u03af/a.md": "strict",
    "HR/Pay1/a.md": "everyone",  # ordinary letters and digits are never look-alikes of each other
    "HR/Nan/a.md": "everyone",  # Greek nu looks like n and v, but n does not look like v
}

# The same name in the other Unicode form is the same name, so it gets the strict rule.
SAME_NAME = {
    f"{FRENCH_SPLIT}/{unicodedata.normalize('NFD', PRIVATE)}/a.md": "strict",
    f"{FRENCH_SPLIT}/{PRIVATE}/a.md": "strict",
    f"{FRENCH}/{unicodedata.normalize('NFD', PRIVATE)}/a.md": "strict",
    f"{FRENCH_SPLIT}/a.md": "everyone",
}

# Each of these would get "everyone" if the near miss were ignored.
WRONG_CASE = [
    "HR/pay policy/a.md",
    "HR/PAY POLICY/a.md",
    "HR/LIST.md",
    f"{FRENCH}/{PRIVATE.upper()}/a.md",
    f"{FRENCH}/{unicodedata.normalize('NFD', PRIVATE.upper())}/a.md",  # other case and other form
    "HR/STRASSE/a.md",
    "HR/\u0421\u0415\u041a\u0420\u0415\u0422/a.md",
    "HR/\u039c\u0399\u03a3\u0398\u039f\u038a/a.md",
]
LOOKS_ALIKE = [
    "HR/Pay  Policy/a.md",  # two spaces
    "HR/Ann\u2019s Pay/a.md",  # curly apostrophe
    "HR/Ann\u02bcs Pay/a.md",  # the apostrophe that Unicode counts as a letter
    "HR/\u0662\u0660\u0662\u0666/a.md",  # Arabic digits for Urdu digits
    f"{URDU}/{URDU_PAY[:2]}\u0640{URDU_PAY[2:]}/a.md",  # a stretched Arabic letter
    "HR/P\u0430y/a.md",  # Cyrillic a
    "HR/\u0420\u0430\u0443/a.md",  # all Cyrillic
    "HR/\u0420\u0410\u0423/a.md",  # all Cyrillic, in capitals
    "HR/P\u03b1y/a.md",  # Greek alpha
    "HR/\u03a1\u03b1\u03b3/a.md",  # all Greek
    "HR/\u03a1\u0391\u03a5/a.md",  # all Greek, in capitals
    "HR/P\u0251y/a.md",  # the Latin letter alpha
    "HR/\u03bdan/a.md",  # small Greek nu looks like v
    "HR/Va\u039d/a.md",  # capital Greek nu looks like N
    "HR/\u042bog/a.md",  # Cyrillic yeru looks like bl
    "HR/Stra\u03b2e/a.md",  # Greek beta looks like the German sharp s
    "HR/C\u0435\u043a\u0440\u0435\u0442/a.md",  # a Latin C in the Russian name
    "HR/M\u03b9\u03c3\u03b8o\u03af/a.md",  # a Latin M and o in the Greek name
    "HR/ik/a.md",  # Turkish small letters
    "HR/\u0131k/a.md",  # Turkish small i without a dot
    "HR/l\u0131st.md",  # the same letter where the rule has an ordinary i
    f"{URDU}/{URDU_PAY.replace(chr(0x06cc), chr(0x064a))}/a.md",  # Arabic yeh for Urdu yeh
    f"{URDU}/{URDU_PAY.replace(chr(0x06cc), chr(0x0649))}/a.md",  # Arabic alef maksura for Urdu yeh
    f"{URDU}/\u0643\u0627\u0645/a.md",  # Arabic kaf for Urdu kaf
    f"{URDU}/{URDU_PAY.replace(chr(0x06c1), chr(0x0647))}/a.md",  # Arabic heh for Urdu heh
]
EXCLUDED = ["HR/Caf\u00e9/a.md", "HR/Cafe\u0301/a.md", "HR/CAF\u00c9/a.md", "HR/CAFE\u0301/a.md"]
EXCLUDED += ["HR/Closed/a.md", "HR/Cl\u043esed/a.md", "HR/Cl\u03bfsed/a.md", "HR/\u0421L\u039fS\u0415D/a.md"]


@pytest.fixture(scope="module")
def customer(tmp_path_factory):
    """Ask a new process about every path at once, because the file is read on import."""
    access = tmp_path_factory.mktemp("access") / "access.toml"
    access.write_text(_access(RULES), encoding="utf-8")
    code = (
        "import json, sys\n"
        "from src.ingestion.departments import department_for\n"
        "found = {}\n"
        "for path in json.load(sys.stdin):\n"
        "    try: found[path] = department_for(path)\n"
        "    except ValueError as error: found[path] = 'refused: ' + str(error)\n"
        "print(json.dumps(found))\n"
    )
    paths = [*ALLOWED, *SAME_NAME, *WRONG_CASE, *LOOKS_ALIKE, *EXCLUDED]
    result = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps(paths),
        cwd=ROOT,
        env={**os.environ, "ACCESS_CONFIG_PATH": str(access)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    # Not an assertion here: each test then fails by itself and can be counted.
    return json.loads(result.stdout) if result.returncode == 0 else {"error": result.stderr[-300:]}


# --- Names that must work ---------------------------------------------------------


@pytest.mark.parametrize("path, department", (ALLOWED | SAME_NAME).items(), ids=ascii)
def test_a_real_file_name_gets_its_department(customer, path, department):
    assert customer.get(path, customer) == department


def test_the_demo_accepts_such_names_too():
    assert department_for("finance/HR Policy 2026.md") == "finance"
    assert department_for(f"finance/{FRENCH}.md") == "finance"


@pytest.mark.parametrize(
    "name",
    [
        "HR Policy 2026.md",
        f"{FRENCH}.md",
        f"{FRENCH_SPLIT}.md",
        f"{URDU}.md",
        "R&D (final), Ann's and Bo\u2019s.md",  # the manifest is a CSV file, so a comma matters
    ],
    ids=ascii,
)
def test_a_page_goes_from_disk_through_the_manifest_into_the_store(tmp_path, name):
    folder = tmp_path / "data" / "finance" / "finance"
    folder.mkdir(parents=True)
    (folder / name).write_text("# Title\nSome text", encoding="utf-8")
    # The disk kept the spelling, so opening any other one would fail on Linux and Windows.
    assert os.listdir(folder) == [name]

    manifest = tmp_path / "manifest.csv"
    quotas = {**dict.fromkeys(config.KNOWN_DEPARTMENTS, 0), "finance": 1}
    rows = build_manifest(tmp_path / "data" / "finance", manifest, targets=quotas, minimum_words=1)
    assert [row.source_path for row in rows] == [f"finance/{name}"]

    store = ChunkStore(tmp_path / "chunks.db")
    try:
        ingest(manifest, tmp_path / "data", store)
        assert [chunk.chunk_id for chunk in store.get_chunks({"finance"})] == [f"finance/{name}#000"]
    finally:
        store.close()


def test_a_split_name_on_disk_is_stored_under_its_strict_rule(tmp_path):
    split = f"{FRENCH_SPLIT}/{unicodedata.normalize('NFD', PRIVATE)}/a.md"
    page = tmp_path / "data" / "strict" / split
    page.parent.mkdir(parents=True)
    page.write_text("# Title\nSome text", encoding="utf-8")
    access = tmp_path / "access.toml"
    access.write_text(_access(RULES), encoding="utf-8")
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from src.core.chunk_store import ChunkStore\n"
        "from src.ingestion.ingest import ingest\n"
        "from src.ingestion.manifest import build_manifest\n"
        "root = Path(sys.argv[1])\n"
        "build_manifest(root / 'data' / 'strict', root / 'manifest.csv', minimum_words=1)\n"
        "store = ChunkStore(root / 'chunks.db')\n"
        "ingest(root / 'manifest.csv', root / 'data', store)\n"
        "print(json.dumps([[c.document_id, c.department] for c in store.get_chunks({'everyone', 'strict'})]))\n"
        "store.close()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=ROOT,
        env={**os.environ, "ACCESS_CONFIG_PATH": str(access)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-500:]
    assert json.loads(result.stdout) == [[split, "strict"]]


# --- A near miss on a strict rule never gets the wider one ------------------------


@pytest.mark.parametrize("path", WRONG_CASE, ids=ascii)
def test_a_strict_rule_in_another_case_refuses_the_page(customer, path):
    assert "upper or lower case" in str(customer.get(path, customer))


@pytest.mark.parametrize("path", LOOKS_ALIKE, ids=ascii)
def test_a_name_that_looks_like_a_strict_rule_refuses_the_page(customer, path):
    assert "looks like its mapping rule" in str(customer.get(path, customer))


@pytest.mark.parametrize("path", EXCLUDED, ids=ascii)
def test_an_excluded_folder_is_excluded_in_every_spelling(customer, path):
    assert "explicitly excluded" in str(customer.get(path, customer))


# --- Names that stay refused ------------------------------------------------------

REFUSED_PARTS = {
    "parent folder": "..",
    "this folder": ".",
    "empty": "",
    "backslash": "a\\b",
    "tab": "a\tb",
    "line break": "a\nb",
    "delete character": "a\x7fb",
    "second control range": "a\x85b",
    "line separator": "a\u2028b",
    "zero-width space": "a\u200bb",
    "zero-width non-joiner": "a\u200cb",
    "zero-width joiner": "a\u200db",
    "byte order mark": "a\ufeffb",
    "soft hyphen": "a\u00adb",
    "right-to-left override": "a\u202eb",
    "right-to-left mark": "a\u200fb",
    "isolate": "a\u2067b",
    "invisible Korean letter": "a\u3164b",
    "invisible Korean jamo": "a\u115fb",
    "variation selector": "a\ufe0fb",
    "rare variation selector": "a\U000e0100b",
    "invisible joiner": "a\u034fb",
    "invisible Mongolian mark": "a\u180bb",
    "invisible Khmer vowel": "a\u17b4b",
    "non-breaking space": "a\u00a0b",
    "wide space": "a\u3000b",
    "blank Braille": "a\u2800b",
    "accent with no letter": "\u0301a",
    "wide letter": "\uff21b",
    "mathematical letter": "\U0001d400b",
    "small raised letter": "a\u02b0b",
    "slash look-alike": "a\u2215b",
    "half a character": "a\ud800b",
    "private character": "a\ue000b",
    "unassigned character": "a\u0378b",
    "colon": "a:b",
    "hash": "a#b",  # it separates the chunk number
    "double quote": 'a"b',
    "opening curly quote": "a\u2018b",
    "short Windows name": "READM~1",
    "trailing dot": "a.",
    "trailing space": "a ",
    "leading space": " a",
    "reserved": "CON",
    "reserved, small letters": "nul",
    "reserved with an ending": "aux.md",
    "reserved with two endings": "Prn.tar.md",
    "reserved with a space": "con .md",
    "reserved port": "COM1.md",
    "reserved printer": "lpt9.md",
    "reserved port, raised digit": "COM\u00b9.md",
}


@pytest.mark.parametrize("part", REFUSED_PARTS.values(), ids=REFUSED_PARTS)
def test_an_unsafe_name_is_refused_in_documents_and_in_rules(tmp_path, part):
    # As a folder and as the page itself: Windows changes or reserves both.
    for path in (f"finance/{part}/page.md", f"finance/{part}"):
        with pytest.raises(ValueError):
            department_for(path)

    # A rule that no document could match would silently do nothing. Half a character cannot
    # be written in a TOML file at all, so there the file itself is refused.
    for access in (
        {"rules": [("HR", "everyone", None), (f"files/{part}", "strict", None)]},
        {"rules": [("HR", "everyone", None), ("Pay", "strict", None)], "excluded": [f"files/{part}"]},
    ):
        with pytest.raises(config.AccessConfigError) as caught:
            _load(tmp_path, access["rules"], excluded=access.get("excluded", ()))
        if part != REFUSED_PARTS["half a character"]:
            place = "excluded path 1" if "excluded" in access else "path rule 2"
            assert place in str(caught.value)


@pytest.mark.parametrize("name", ["CONTRACT.md", "Console.md", "COM10.md", "auxiliary.md", "my con.md"])
def test_a_name_that_only_contains_a_reserved_word_is_allowed(name):
    assert department_for(f"finance/{name}") == "finance"


# --- Rules that would disagree unnoticed ------------------------------------------


def test_a_rule_is_stored_in_one_form(tmp_path):
    loaded = _load(tmp_path, [(FRENCH_SPLIT, "everyone", None), ("Pay", "strict", None)])

    assert dict(loaded.path_rules) == {(FRENCH,): "everyone", ("Pay",): "strict"}


@pytest.mark.parametrize(
    "first, second",
    [
        (FRENCH, FRENCH_SPLIT),
        ("Pay Policy", "Pay  Policy"),
        ("Ann's Pay", "Ann\u2019s Pay"),
        ("Pay", "\u0420\u0430\u0443"),
        ("\u03a1\u03b1\u03b3", "Pay"),
        ("\u0420\u0410\u0425", "\u03a1\u0391\u03a7"),
        ("Fr'", "F\u0491"),
        ("Stra\u00dfe", "STRASSE"),
        ("Stra\u03b2e", "Stra\u00dfe"),
        ("\u0130K", "ik"),
        (URDU, URDU.replace("\u06cc", "\u064a")),
    ],
    ids=["unicode form", "two spaces", "apostrophe", "cyrillic", "greek", "cyrillic and greek", "letter like two", "sharp s", "greek beta", "turkish i", "arabic yeh"],
)
def test_two_spellings_of_one_rule_are_a_repeat(tmp_path, first, second):
    with pytest.raises(config.AccessConfigError, match="path rule 2 repeats path rule 1") as caught:
        _load(tmp_path, [(first, "everyone", None), (second, "strict", None)])

    # The names are the customer's and stay out of logs.
    assert first not in str(caught.value) and second not in str(caught.value)


# In each pair, the letters at the same place look alike.
@pytest.mark.parametrize(
    "others, latin",
    [
        ("\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425\u0406\u0408\u0405", "ABEKMHOPCTYXIJS"),
        ("\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u0501\u04bb\u051b\u051d", "aeopcyxijsdhqw"),
        ("\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7", "ABEZHIKMNOPTYX"),
        ("\u03b1\u03b3\u03b9\u03bd\u03bf\u03c1\u03c5", "ayivopu"),
    ],
    ids=["Cyrillic capitals", "Cyrillic small", "Greek capitals", "Greek small"],
)
def test_every_common_look_alike_letter_makes_a_repeat(tmp_path, others, latin):
    missed = []
    for other, letter in zip(others, latin, strict=True):
        # The customer may have written either of them in the rule that comes first.
        for first, second in ((other, letter), (letter, other)):
            try:
                _load(tmp_path, [(f"x{first}x", "everyone", None), (f"x{second}x", "strict", None)])
                missed.append(ascii(first + second))
            except config.AccessConfigError as error:
                assert "path rule 2 repeats path rule 1" in str(error)
    assert missed == []


def test_different_names_in_one_alphabet_are_different_rules(tmp_path):
    names = ["Van", "Nan", "Pay1", "Payl", "PayI", "Q0", "QO",
             "\u041e\u0442\u043f\u0443\u0441\u043a", "\u041e\u043f\u043b\u0430\u0442\u0430",
             "\u0386\u03b4\u03b5\u03b9\u03b5\u03c2", "\u039c\u03b9\u03c3\u03b8\u03bf\u03af"]
    loaded = _load(tmp_path, [("Pay", "strict", None), *((name, "everyone", None) for name in names)])

    assert len(loaded.path_rules) == len(names) + 1


def test_two_look_alike_exclusions_are_a_repeat(tmp_path):
    with pytest.raises(config.AccessConfigError, match="excluded path 2 is repeated"):
        _load(tmp_path, RULES, excluded=["Closed", "Cl\u043esed"])


@pytest.mark.parametrize("outer", [FRENCH_SPLIT, "R\u00e8gl\u0435ment"], ids=["other form", "cyrillic"])
def test_an_inner_rule_in_another_spelling_still_needs_overrides(tmp_path, outer):
    with pytest.raises(config.AccessConfigError, match="path rule 2 changes the department"):
        _load(tmp_path, [(FRENCH, "everyone", None), (f"{outer}/Pay", "strict", None)])


@pytest.mark.parametrize("outer", [FRENCH_SPLIT, "R\u00e8gl\u0435ment"], ids=["other form", "cyrillic"])
def test_a_rule_inside_an_excluded_folder_in_another_spelling_is_refused(tmp_path, outer):
    with pytest.raises(config.AccessConfigError, match="inside excluded path 1"):
        _load(tmp_path, [("HR", "everyone", None), (f"{outer}/Pay", "strict", None)], excluded=[FRENCH])


# --- The audit log ----------------------------------------------------------------


def _logged(tmp_path, removed):
    path = tmp_path / "queries.jsonl"
    log = QueryLogger(path)
    log.record(role="hr", retrieved=[], citations=[], latency_ms=1.0, status="not_found", removed=(removed,))
    log.close()
    return json.loads(path.read_text(encoding="ascii"))


@pytest.mark.parametrize(
    "chunk_id",
    ["finance/HR Policy 2026.md#001", f"finance/{FRENCH}.md#000", f"finance/{URDU}.md#012",
     "finance/R&D (final), Ann\u2019s.md#003"],
    ids=ascii,
)
def test_a_removed_citation_with_such_a_name_is_logged(tmp_path, chunk_id):
    event = _logged(tmp_path, chunk_id)

    assert event["removed_citations"] == [chunk_id]
    assert event["removed_other"] == 0


@pytest.mark.parametrize(
    "text",
    [
        "The CEO earns 5 million#000",
        "finance/The CEO earns 5 million#000",  # not a page
        "Salaries were cut. See finance/a.md#000",  # a sentence before a real ID
        "secret plans/a b.md#000",  # a folder that no rule covers
        "finance/a\u202eb c.md#000",
        "finance/a b.md\n#000",
        "finance/a b.md#000 and more",
        "finance/" + "a b" * 100 + ".md#000",
    ],
    ids=ascii,
)
def test_text_that_is_not_a_page_of_ours_is_counted_but_not_logged(tmp_path, text):
    # The model writes these. Now that a name may hold spaces, a sentence can look like one.
    event = _logged(tmp_path, text)

    assert event["removed_citations"] == []
    assert event["removed_other"] == 1
