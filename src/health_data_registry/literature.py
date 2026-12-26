"""The calls an answer suggests on the doctor's own literature connectors (#1300). This server never makes them and
never sends a question anywhere: it only names the call, as get_aligned_with_gbd names the IHME GBD one.

Each connector's tool and argument names are here and nowhere else, so a rename is one edit."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

_PUBMED: Final = {
    "search": ("search_articles", "query"),
    "full_text": ("get_full_text_article", "pmc_ids"),  # PubMed Central ids only, never PMIDs
    "related": ("find_related_articles", "pmids"),
}
# The most papers a suggested call names: a next step, not the whole list.
NAMED: Final = 3


def _call(kind: str, value: str | Sequence[str]) -> str:
    tool, argument = _PUBMED[kind]
    return f"{tool}({argument}={value if isinstance(value, str) else list(value)!r})"


def pubmed_next(query: str, pmids: Sequence[str], pmcids: Sequence[str]) -> list[str]:
    """The PubMed connector's next steps after a search here: the whole text of a paper listed, papers like one
    listed, and a search wider than what is held here. Empty parts are left out."""
    out = []
    if pmcids:
        call = _call("full_text", pmcids[:NAMED])
        out.append(f"For the whole text of a paper listed with a PMCID, ask the PubMed connector: {call}")
    if pmids:
        out.append(
            f"For papers like the first one listed, ask the PubMed connector: {_call('related', pmids[:1])}"
        )
    if query:
        out.append(f"For papers beyond those held here, ask the PubMed connector: {_call('search', query)}")
    return out
