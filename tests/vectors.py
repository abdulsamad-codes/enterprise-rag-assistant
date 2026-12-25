"""Small exact vectors and a stand-in for the embedding model, for the tests of hybrid search."""

from array import array

from src.core.chunk_store import VECTOR_LENGTH


def vector(*signs):
    """A vector of length 1: four numbers of 0.5 or -0.5, the rest zero.

    Comparing two of these is exact on every computer, so equal similarities are truly equal.
    `vector(1, 2, 3, 4)` sets the first four places, and `-1` makes the first one negative.
    """
    assert len({abs(sign) for sign in signs}) == 4
    numbers = [0.0] * VECTOR_LENGTH
    for sign in signs:
        numbers[abs(sign) - 1] = 0.5 if sign > 0 else -0.5
    return array("f", numbers)


class FakeModel:
    """Gives each question the vector the test chose for it, and notes what it was asked."""

    version = "fake:1"

    def __init__(self, vectors, default=vector(1, 2, 3, 4)):
        self.vectors = vectors
        self.default = default
        self.asked = []

    def embed(self, text):
        assert isinstance(text, str)
        self.asked.append(text)
        return self.vectors.get(text, self.default)
