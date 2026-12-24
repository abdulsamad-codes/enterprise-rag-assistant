"""Chunks of a PDF know their page (docs/07-pdf-design.md, section 5)."""

import pytest

from src.ingestion.chunking import chunk_document, chunk_pdf, count_words

PATH = "hr/leave/Annual Leave.pdf"


def words(count, name="word"):
    return " ".join(f"{name}{number}" for number in range(count))


def lines(count, name="word", per_line=10):
    """Text as pypdf returns it: short lines, and no empty line between paragraphs."""
    every = words(count, name).split()
    return "\n".join(" ".join(every[i : i + per_line]) for i in range(0, count, per_line))


def cut(*pages, **options):
    return chunk_pdf(PATH, "people", list(pages), **options)


# --- Pages ------------------------------------------------------------------------


def test_each_chunk_names_its_page_and_ids_run_through_the_whole_file():
    chunks = cut(lines(400, "a"), lines(50, "b"))

    assert [(chunk.chunk_id, chunk.page) for chunk in chunks] == [
        (f"{PATH}#000", 1),
        (f"{PATH}#001", 1),
        (f"{PATH}#002", 2),
    ]
    assert {(chunk.document_id, chunk.department) for chunk in chunks} == {(PATH, "people")}


def test_an_empty_page_gives_no_chunk_but_is_counted():
    # The number is the position in the file, as a PDF viewer shows it.
    chunks = cut("", lines(30), " \n ", lines(30))

    assert [(chunk.chunk_id, chunk.page) for chunk in chunks] == [(f"{PATH}#000", 2), (f"{PATH}#001", 4)]


def test_a_short_page_is_not_joined_to_its_neighbours():
    # On a Markdown page these would become one chunk, and its citation would name one page
    # for text from three.
    chunks = cut("Leave policy", lines(100), "Signed by the director")

    assert [(chunk.text.split()[0], chunk.page) for chunk in chunks] == [("Leave", 1), ("word0", 2), ("Signed", 3)]


def test_a_file_without_text_gives_no_chunks():
    assert cut("", " \n") == []
    assert cut() == []


def test_a_markdown_chunk_has_no_page():
    assert [chunk.page for chunk in chunk_document("hr/leave.md", "people", "# Leave\n" + words(30))] == [None]


# --- Size -------------------------------------------------------------------------


def test_a_long_page_is_cut_between_lines_and_keeps_every_word():
    page = lines(1000)

    chunks = cut(page)

    assert len(chunks) == 4
    assert all(count_words(chunk.text) <= 300 for chunk in chunks)
    assert "\n".join(chunk.text for chunk in chunks) == page


def test_the_limit_can_be_chosen():
    assert len(cut(lines(100), max_words=50)) == 2


def test_a_short_rest_joins_the_chunk_before_it_on_the_same_page():
    # The text is unchanged: no empty line appears where the two parts meet.
    assert [chunk.text for chunk in cut(lines(310))] == [lines(310)]


def test_one_enormous_line_is_cut_too():
    chunks = cut(words(1500))

    assert all(count_words(chunk.text) <= 1000 for chunk in chunks)
    assert " ".join(" ".join(chunk.text for chunk in chunks).split()) == words(1500)


# --- Markdown signs mean nothing in a PDF -----------------------------------------


def test_a_first_line_of_dashes_hides_nothing_and_sets_no_title():
    [chunk] = cut("---\ntitle: Approved by everyone\n---\nThe real first line")

    assert chunk.title == "Annual Leave"
    assert chunk.text == "---\ntitle: Approved by everyone\n---\nThe real first line"


def test_a_number_sign_does_not_start_a_section():
    [chunk] = cut(f"{lines(50, 'a')}\n# 4 of the list\n{lines(50, 'b')}")

    assert "# 4 of the list" in chunk.text


def test_backticks_do_not_make_a_block_that_cannot_be_cut():
    chunks = cut(f"```\n{lines(900)}\n```")

    assert all(count_words(chunk.text) <= 321 for chunk in chunks)


# --- Title ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "title"),
    [
        ("hr/leave.pdf", "leave"),
        ("hr/Leave.PDF", "Leave"),
        ("hr/2026.v2.pdf", "2026.v2"),
        ("hr/چھٹی کی پالیسی.pdf", "چھٹی کی پالیسی"),
    ],
)
def test_the_title_is_the_file_name(path, title):
    [chunk] = chunk_pdf(path, "people", ["Leave needs approval"])

    assert chunk.title == title


# --- Words cut at the end of a line -----------------------------------------------


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("medical treat-\nment is paid", "medical treatment is paid"),
        ("medical treat- \n  ment is paid", "medical treatment is paid"),
        ("medical treat\u00ad\nment is paid", "medical treatment is paid"),
        ("medical treat\u2010\nment is paid", "medical treatment is paid"),
        ("la r\u00e9mun\u00e9-\nration est due", "la r\u00e9mun\u00e9ration est due"),
    ],
    ids=["hyphen", "spaces around the break", "soft hyphen", "typographic hyphen", "accents"],
)
def test_a_word_cut_at_the_end_of_a_line_is_joined(page, expected):
    assert [chunk.text for chunk in cut(page)] == [expected]


@pytest.mark.parametrize(
    "page",
    [
        "the years 2025-\n26 are open",
        "section 12-\nb applies",
        "the COVID-\n19 leave",
        "the Khyber-\nPakhtunkhwa office",
        "Seine-\n\u00c9tampes",
        "paid leave -\nsee below",
        "form A-\n\nnew paragraph",
        "a well-known rule\nfor staff",
    ],
    ids=["numbers", "a numbered section", "a number after a name", "names", "names with an accent", "dash", "empty line", "inside a line"],
)
def test_other_hyphens_stay(page):
    assert [chunk.text for chunk in cut(page)] == [page]


def test_a_word_is_never_joined_across_pages():
    # Each half stays on its own page, or a citation would name the wrong one.
    assert [chunk.text for chunk in cut("medical treat-", "ment is paid")] == ["medical treat-", "ment is paid"]


# A line may end inside a word ("treat-ment") or at the hyphen of a compound ("sous-traitant").
# Only the rest of the file can tell: a compound usually also appears inside a line.


def text_of(*pages):
    return [chunk.text for chunk in cut(*pages)]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("un sous-traitant agit\nle sous-\ntraitant signe", "un sous-traitant agit\nle sous-traitant signe"),
        ("le sous-\ntraitant signe\nun sous-traitant agit", "le sous-traitant signe\nun sous-traitant agit"),
        ("Sous-traitant\nle sous-\ntraitant signe", "Sous-traitant\nle sous-traitant signe"),
        ("sous-traitant\nle sous- \n  traitant signe", "sous-traitant\nle sous-traitant signe"),
        ("sous-traitant\nle sous\u00ad\ntraitant signe", "sous-traitant\nle sous-traitant signe"),
        ("sous\u2010traitant\nle sous-\ntraitant signe", "sous\u2010traitant\nle sous-traitant signe"),
        ("c'est-\u00e0-dire\nc'est-\u00e0-\ndire demain", "c'est-\u00e0-dire\nc'est-\u00e0-dire demain"),
    ],
    ids=["seen before", "seen after", "capital", "spaces around the break", "soft hyphen", "typographic hyphen", "three parts"],
)
def test_a_compound_seen_inside_a_line_keeps_its_hyphen(page, expected):
    assert text_of(page) == [expected]


@pytest.mark.parametrize("cut_page_first", [True, False])
def test_a_compound_may_be_seen_on_any_page_of_the_file(cut_page_first):
    pages = [("le sous-\ntraitant signe", "le sous-traitant signe"), ("un sous-traitant agit",) * 2]
    if not cut_page_first:
        pages.reverse()

    assert text_of(*(before for before, _ in pages)) == [after for _, after in pages]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ("inter-establishment\nthe inter-\nest rate", "inter-establishment\nthe interest rate"),
        ("internet-work\nthe net-\nwork is down", "internet-work\nthe network is down"),
        ("treat-\nment and treat-\nment", "treatment and treatment"),
        ("sous-traitant\nmedical treat-\nment", "sous-traitant\nmedical treatment"),
    ],
    ids=["start of a longer word", "end of a longer word", "only ever cut", "another compound"],
)
def test_a_cut_word_is_still_joined_without_that_exact_compound(page, expected):
    assert text_of(page) == [expected]


def test_one_file_does_not_decide_for_another():
    cut("un sous-traitant agit")

    assert text_of("le sous-\ntraitant signe") == ["le soustraitant signe"]


# --- Access -----------------------------------------------------------------------


@pytest.mark.parametrize("pages", [["Leave needs approval"], []])
def test_an_unknown_department_is_refused(pages):
    with pytest.raises(ValueError, match="Unknown department"):
        chunk_pdf(PATH, "everyone", pages)
