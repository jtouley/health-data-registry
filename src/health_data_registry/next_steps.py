"""The ordered list of next calls an answer hands to the client (#1302, #1300).

One shape for every connector: which connector, the exact call, and why, numbered in the order to run them. An
answer puts `plan(steps)` in its `outside_registry` part. The other connectors' tool names and argument shapes are
written here and nowhere else, one builder per call. This server never makes any of these calls and never sends a
question to another service (hard rules 6 and 7).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal
from urllib.parse import urlencode

Connector = Literal["registry", "gbd", "pubmed", "openalex"]
CONNECTOR_NAMES: dict[Connector, str] = {
    "registry": "This registry",
    "gbd": "IHME GBD connector",
    "pubmed": "PubMed connector",
    "openalex": "OpenAlex connector",
}


@dataclass(frozen=True)
class Step:
    """One call. `args` are in call order; `needs` names what only an earlier step can give, when something is
    still to be filled in; `note` follows the call, e.g. that a year was cut to GBD's last."""

    connector: Connector
    tool: str
    args: tuple[tuple[str, Any], ...]
    why: str = ""
    needs: str = ""
    note: str = ""
    otherwise: str = ""  # what to do if the call finds nothing

    @property
    def call(self) -> str:
        said = ", ".join(f"{k}={v!r}" for k, v in self.args)
        return f"{self.tool}({said})" if said else self.tool

    @property
    def said(self) -> str:
        return self._line("Why: ")

    def _line(self, before_why: str) -> str:
        needs = f" (first fill in {self.needs})" if self.needs else ""
        why = f" {before_why}{self.why}" if self.why else ""
        otherwise = f" If nothing is found: {self.otherwise}" if self.otherwise else ""
        return f"{CONNECTOR_NAMES[self.connector]}: {self.call}{self.note}{needs}.{why}{otherwise}"

    def because(self, why: str) -> Step:
        return replace(self, why=why)


def _once(steps: Iterable[Step]) -> list[Step]:
    """Each call once, in the order first given, with every reason it was given for."""
    seen: dict[tuple[Connector, str], Step] = {}
    whys: dict[tuple[Connector, str], list[str]] = {}
    for s in steps:
        key = (s.connector, s.call)
        seen.setdefault(key, s)
        if s.why and s.why not in whys.setdefault(key, []):
            whys[key].append(s.why)
    return [s.because(" ".join(whys.get(k, []))) for k, s in seen.items()]


def plan(steps: Iterable[Step]) -> list[str]:
    """The steps as numbered lines, in the order to run them."""
    return [f"{n}. {s.said}" for n, s in enumerate(_once(steps), 1)]


def background(steps: Iterable[Step]) -> list[str]:
    """Calls whose figure is no counterpart of what was observed, as lines with no number: never a step of a plan."""
    return [s._line("") for s in _once(steps)]


def registry_call(tool: str, why: str = "", **args: Any) -> Step:
    """One of this server's own tools, in a plan beside the other connectors' calls."""
    return Step("registry", tool, tuple(args.items()), why=why)


# -------------------------------------------------------------------------------------------- PubMed, OpenAlex


def pubmed_search(query: str, date_from: str | None = None, date_to: str | None = None) -> Step:
    args: list[tuple[str, Any]] = [("query", query)]
    args += [("date_from", date_from)] if date_from else []
    args += [("date_to", date_to)] if date_to else []
    return Step("pubmed", "search_articles", tuple(args))


def openalex_search(query: str, from_year: int | None = None, to_year: int | None = None) -> Step:
    """With no query, the step says what to put in: nothing to search for was recognised."""
    args: list[tuple[str, Any]] = [("query", query)] if query else []
    args += [("from_year", from_year)] if from_year else []
    args += [("to_year", to_year)] if to_year else []
    needs = (
        "" if query else "query with the clinical terms the question needs: organism, condition, treatment"
    )
    return Step("openalex", "search_works", tuple(args), needs=needs)


def openalex_follow_on(title: str, surname: str | None, from_year: int, otherwise: str) -> Step:
    """The paper that followed a meeting abstract: its title's words, by an author of that name. The types leave the
    abstract itself out. OpenAlex takes a name filter only with a keyword search, never a semantic one."""
    args: list[tuple[str, Any]] = [("query", title)]
    args += [("raw_filter", f"raw_author_name.search:{surname}")] if surname else []
    args += [("from_year", from_year), ("types", ["article", "preprint", "review", "letter"])]
    return Step("openalex", "search_works", tuple(args), otherwise=otherwise)


def openalex_link(words: str) -> str:
    """The words as a search on openalex.org, for someone without the connector; the works page itself with none. A
    link to click: never fetched here."""
    return "https://openalex.org/works" + (f"?{urlencode({'search': words})}" if words else "")


# --------------------------------------------------------------------------------------------------- IHME GBD

_CSV_EN: tuple[tuple[str, str], ...] = (("fmt", "csv"), ("language", "en"))


def gbd_trend(cause: str, places: Sequence[str], start_year: int, end_year: int, measure: str) -> Step:
    args = (("cause_name", cause), ("locations", list(places)), ("start_year", start_year),
            ("end_year", end_year), ("measure", measure), *_CSV_EN)  # fmt: skip
    return Step("gbd", "get_multi_location_trend", args)


def gbd_etiology(pathogen: str, cause: str, places: Sequence[str], year: int, measure: str | None) -> Step:
    """GBD's pathogen lookup. No locations argument when no place was asked (it then reads Global), and no
    measure argument when None (the connector's own default)."""
    args: list[tuple[str, Any]] = [("pathogen_name", pathogen), ("cause_name", cause)]
    args += [("locations", list(places))] if places else []
    args += [("year", year)]
    args += [("measure", measure)] if measure else []
    return Step("gbd", "get_etiology", (*args, *_CSV_EN))


def gbd_burden(cause: str, places: Sequence[str], year: int, measure: str) -> Step:
    args: list[tuple[str, Any]] = [("cause_name", cause)]
    args += [("locations", list(places))] if places else []
    args += [("year", year), ("measure", measure)]
    return Step("gbd", "get_cause_burden", (*args, *_CSV_EN))


def gbd_top_causes(place: str | None, year: int, measure: str) -> Step:
    args: list[tuple[str, Any]] = [("location_name", place)] if place else []
    args += [("year", year), ("measure", measure)]
    return Step("gbd", "get_top_causes", (*args, *_CSV_EN))
