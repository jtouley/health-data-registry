"""Made-up words placed on a page, for the PDF readers' tests."""

from __future__ import annotations

from health_data_registry.adapters.pdf_tables import Word

LABEL_X = 50.0


def word(text: str, x0: float, bottom: float, height: float = 9.0) -> Word:
    return Word(text=text, x0=x0, x1=x0 + 6.0 * len(text), top=bottom - height, bottom=bottom)


def said(text: str, bottom: float, x0: float = LABEL_X) -> list[Word]:
    """The words of ``text`` on one line, from ``x0``."""
    out, x = [], x0
    for part in text.split():
        out.append(word(part, x, bottom))
        x += 6.0 * len(part) + 3.0
    return out
