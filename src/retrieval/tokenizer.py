import re


def tokenize(text: str) -> list[str]:
    # Match consecutive ASCII letters and digits; punctuation and spaces separate tokens.
    return re.findall(r"[a-z0-9]+", text.lower())


def word_form(word: str) -> str:
    """Return the form shared by a lowercase word's ordinary endings: plans, planned -> plan.

    The form is only compared with other forms and never shown, so it need not be a real
    word (approved -> approv). A few different words share one, such as "new" and "news".
    """
    # Codes, numbers and short words ("401k", "2022", "sox", "hr") must match exactly.
    if len(word) < 4 or not word.isalpha():
        return word
    # policies -> policy, applied -> apply. Cutting only "ed" would turn "dried" into DRI.
    if len(word) > 4 and word.endswith(("ies", "ied")):
        return word[:-3] + "y"

    if word.endswith("ing"):
        stem = word[:-3]
    elif word.endswith("ed") and not word.endswith("eed"):  # "need" has no ending.
        stem = word[:-2]
    else:
        stem = ""
    # Three letters and a vowel must remain, so "string" and "used" are left whole.
    if len(stem) > 2 and re.search("[aeiouy]", stem):
        if stem[-1] == stem[-2] and stem[-1] not in "lsfz" and len(stem) > 3:
            stem = stem[:-1]  # planning -> plan, but billing -> bill.
        elif re.fullmatch("[^aeiou][aeiouy][^aeiouwxy]", stem):
            # English doubles this last letter (setting), so a single one lost an "e":
            # timing -> time. It also keeps "posed" off the code POS.
            stem += "e"
        word = stem
    # Not "access", "status" or "analysis".
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]

    # approved leaves "approv", so "approve" must lose its "e" too. Short words keep it.
    return word[:-1] if len(word) > 4 and word.endswith("e") else word
