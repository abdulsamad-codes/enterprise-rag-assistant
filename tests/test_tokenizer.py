from src.retrieval.tokenizer import tokenize


def test_tokenize_empty_string_returns_no_tokens():
    assert tokenize("") == []


def test_tokenize_hello_world_lowercases_and_splits():
    assert tokenize("Hello, World!") == ["hello", "world"]


def test_tokenize_whitespace_returns_no_tokens():
    assert tokenize("   ") == []


def test_tokenize_hyphenated_text_and_year():
    assert tokenize("Expense-Policy 2026") == ["expense", "policy", "2026"]


def test_tokenize_repeated_spaces_and_mixed_case():
    assert tokenize("Leave   POLICY") == ["leave", "policy"]


def test_tokenize_comma_separated_number():
    assert tokenize("PKR 1,000") == ["pkr", "1", "000"]
