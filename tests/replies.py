"""Model replies for tests, in the format that the prompt asks for.

The format is written here once. A test spells out a reply itself only when the exact text
is what it tests.
"""

import json


def model_reply(*citations, **fields):
    """A reply that answers the question and cites these chunk IDs.

    Fields replace the normal ones or are added to them. A field set to ... is left out.
    """
    reply = {"answered": True, "answer": "Use the form.", "citations": list(citations), **fields}
    return json.dumps({name: value for name, value in reply.items() if value is not ...})


def model_refusal(*citations, **fields):
    """A reply that says the documents do not answer the question."""
    return model_reply(*citations, **{"answered": False, "answer": "", **fields})
