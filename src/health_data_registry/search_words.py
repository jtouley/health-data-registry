"""What may be read out of a question, or a record's author list, into a search sent to another connector.

A search is never the question's own sentence. It holds only condition names the registry declares and the clinical
words semantic/_question_words.yaml lists (search_terms), each in the registry's own spelling, so a name, a town, a
record number or a date of birth has no way into it (hard rule 4).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_YEAR = r"(19[5-9]\d|20[0-4]\d)"
# Numbers that look like years and are not the years asked about: dates, a birth year, a record number.
_NOT_YEARS = re.compile(
    r"\b\d{1,4}[/.]\d{1,2}[/.]\d{1,4}\b|\b\d{4}-\d{1,2}-\d{1,2}\b|\b\d{1,2}-\d{1,2}-\d{2,4}\b"
    rf"|\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b|\b\d{{1,2}}\s+{_MONTH},?\s+\d{{4}}\b"
    r"|\b(?:born|birth|dob|d\.o\.b\.?)\D{0,20}\d{4}\b|\b(?:mrn|medical record|record number|patient id)\D{0,15}\d+",
    re.I,
)
_WHEN = rf"(?:(?:the\s+)?(?:start|end)\s+of\s+)?(?:{_MONTH}\s+)?{_YEAR}\b"
_RANGE = re.compile(rf"\bbetween\s+{_WHEN}\s+and\s+{_WHEN}|\b{_YEAR}\s*(?:-|–|to|through)\s*{_YEAR}\b", re.I)
# The words before a year that open or close a range, with what they add to the year.
_FROM = ((r"since|from|starting(?:\s+in)?", 0), (r"after", 1))
_TO = ((r"before|prior\s+to", -1), (r"until|through|up\s+to", 0))
_SUFFIXES = frozenset({"Jr", "Sr", "II", "III", "IV"})


def _bound(text: str, cues: tuple[tuple[str, int], ...]) -> int | None:
    for cue, add in cues:
        if hit := re.search(rf"\b(?:{cue})\s+{_WHEN}", text, re.I):
            return int(hit.group(1)) + add
    return None


def said_years(text: str) -> list[int]:
    """Every year the text asks about, never one out of a date, a birth year or a record number."""
    return [int(y) for y in re.findall(rf"\b{_YEAR}\b", _NOT_YEARS.sub(" ", text))]


def years(text: str) -> tuple[int | None, int | None]:
    """The first and last year a question asks about, None for an end it leaves open."""
    text = _NOT_YEARS.sub(" ", text)
    if hit := _RANGE.search(text):
        first, last = sorted(int(y) for y in hit.groups() if y)
        return first, last
    start, end = _bound(text, _FROM), _bound(text, _TO)
    if start or end:
        return start, end
    said = said_years(text)
    return (min(said), max(said)) if said else (None, None)


def recognised(text: str, known: Iterable[str]) -> list[str]:
    """The known names and words the text holds, in its order, each spelled as ``known`` spells it, the longest
    first where two overlap ("group A Streptococcus" is never also "Streptococcus")."""
    found: dict[int, str] = {}
    taken: list[tuple[int, int]] = []
    low = text.lower()
    # Only a name the text holds is worth a pattern, so a long question is still read quickly.
    for name in sorted((n for n in set(known) if n.lower() in low), key=lambda n: (-len(n), n)):
        for hit in re.finditer(rf"(?<![\w-]){re.escape(name)}(?:e?s)?(?![\w-])", text, re.I):
            if not any(hit.start() < end and start < hit.end() for start, end in taken):
                taken.append(hit.span())
                found[hit.start()] = name
    return list({n.lower(): n for _, n in sorted(found.items())}.values())


def surname(authors: str) -> str | None:
    """The first author's surname, only from a clear "Surname Initials" or "First Last"; else None."""
    words = [re.sub(r"[\d^*†‡§]+$", "", w) for w in re.split(r"[;,]", authors)[0].split()]
    words = [w for w in words if w]
    while words and words[-1].rstrip(".") in _SUFFIXES:
        words.pop()

    def named(word: str) -> bool:
        return (
            word[:1].isupper()
            and any(c.islower() for c in word)
            and all(c.isalpha() or c in "'’-" for c in word)
        )

    def initials(word: str) -> bool:
        return re.fullmatch(r"(?:[A-Z]\.?){1,3}", word) is not None

    if len(words) == 2 and named(words[0]) and initials(words[1]):
        return words[0]
    if len(words) >= 2 and named(words[0]) and named(words[-1]) and all(map(initials, words[1:-1])):
        return words[-1]
    return None
