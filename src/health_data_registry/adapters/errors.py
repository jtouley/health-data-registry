"""The one layout refusal every adapter type, extension and reader subclasses (ADR 0016).

Its own module, with no imports, so pure code (the named extensions, held to an import allowlist) can raise it
too, and the server and the CLI give one plain-words refusal for all.
"""

from __future__ import annotations


class LayoutError(ValueError):
    """The publisher's answer is not laid out as the catalog entry describes; nothing is guessed.

    Every type's layout error subclasses this, so the server and the CLI give one plain-words refusal for all.
    """

    code = "layout_changed"
    next_step = (
        "The publisher changed how this source is laid out, so it was not read. Use the source's own page for now; "
        "a maintainer reviews the change before it is read again."
    )


class LiveReadTooLarge(ValueError):
    """A live read would need more of the publisher's pages than one answer has time for; no page was fetched
    (the publisher's robots.txt may have been).

    The publisher's pages are read one at a time at the host's pace (crawl.Robots: ten seconds or more), and one
    answer has a fixed time on the hosted server, so a question about many places is refused before the
    first request, never cut short.
    """

    code = "too_many_pages"
    next_step = "Ask about fewer places in one question, then ask again for the rest."

    def __init__(self, needed: int, allowed: int, seconds_per_page: float) -> None:
        self.needed, self.allowed, self.seconds_per_page = needed, allowed, seconds_per_page
        has_time = f"has time for {allowed}" if allowed > 0 else "has no time left for any"
        super().__init__(
            f"This question needs {needed} pages from the publisher, read one at a time about "
            f"{round(seconds_per_page)} seconds apart, and one answer {has_time}, so nothing was read."
        )  # what to do next is next_step's alone, so a refusal says it once


class PageScopeRefused(ValueError):
    """A read scoped to page parameters the catalog doesn't declare, or to values it doesn't list.

    Its message is in plain words for a clinician (hard rule 12): no source id and no parameter field names."""

    code = "page_not_declared"
    next_step = "Ask for a place, condition or year this source lists; describe_dataset shows what it covers."

    def __init__(self, message: str, next_step: str | None = None) -> None:
        super().__init__(message)
        if next_step is not None:
            self.next_step = next_step
