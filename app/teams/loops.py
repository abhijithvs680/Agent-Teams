"""A reply that has started repeating itself.

Some models, given a long context and little to do, write their own plan as the reply and then repeat it
("Reply. 4-5 lines. Avoid repeating…" a hundred times) until they hit the token limit: minutes of streaming
and tens of thousands of wasted tokens. The run is stopped as soon as the end of its text is the same passage
three times in a row, or a long passage (several paragraphs of notes) twice, and only the text before the
repetition is kept.
"""
from __future__ import annotations

MIN_UNIT, MAX_UNIT, REPEATS = 24, 600, 3
LONG_UNIT, TAIL = 8000, 160  # longer passages: twice is enough; found from where the last TAIL characters recur


def _prose(unit: str) -> bool:
    return sum(c.isalpha() for c in unit) >= len(unit) // 3 and " " in unit.strip()  # not a rule or table border


def _start(text: str, p: int, copies: int) -> int:
    n = len(text)
    start = n - copies * p
    while start > 0 and text[start - 1] == text[start - 1 + p]:  # back to where the first copy begins
        start -= 1
    while start < n and text[start] in ".!?)":  # the walk back can take the last sentence's full stop
        start += 1
    return start


def _long(text: str) -> int | None:
    """A passage longer than MAX_UNIT that the text now ends with twice. Candidate lengths are the distances back
    to earlier copies of the text's last TAIL characters, so only a few are compared."""
    n = len(text)
    if n < 2 * MAX_UNIT:
        return None
    key, end = text[n - TAIL:], n - TAIL
    j = text.rfind(key, 0, end)
    while j != -1:
        p = end - j
        if p > LONG_UNIT or 2 * p > n:
            return None
        if p > MAX_UNIT and text[n - 2 * p:n - p] == text[n - p:] and _prose(text[n - p:]):
            return _start(text, p, 2)
        j = text.rfind(key, 0, j + TAIL - 1)
    return None


def repeating(text: str) -> int | None:
    """Where the repetition starts, if the text now ends with one passage written REPEATS times, or a long one
    twice; else None."""
    n = len(text)
    for p in range(MIN_UNIT, min(MAX_UNIT, n // REPEATS) + 1):
        unit = text[n - p:]
        if not all(text[n - (k + 1) * p:n - k * p] == unit for k in range(1, REPEATS)):
            continue
        if _prose(unit):
            return _start(text, p, REPEATS)
    return _long(text)


def trimmed(text: str) -> str:
    """The text before a repetition at its end (the repeated passage is the model's notes to itself)."""
    start = repeating(text)
    return text if start is None else text[:start].rstrip()
