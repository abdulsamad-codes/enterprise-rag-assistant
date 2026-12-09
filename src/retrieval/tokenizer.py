import re


def tokenize(text: str) -> list[str]:
    # Match consecutive ASCII letters and digits; punctuation and spaces separate tokens.
    return re.findall(r"[a-z0-9]+", text.lower())
