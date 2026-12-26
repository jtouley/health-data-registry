"""How one observed row relates to the GBD figure a suggested IHME GBD connector call would return (#902).

get_aligned_with_gbd keys observed rows to GBD cause and location names. Keying is not matching: a 2025 count has
no GBD 2023 estimate for its year, a species count is not GBD's genus-wide figure, and GBD's pathogen lookup has no
case-count measure. Each row therefore carries a structured relationship, the reason codes behind it and one plain
sentence, so a copied row or a joined table can't pass a background lookup off as the row's counterpart.

- comparable_candidate: every dimension checked here matches (cause scope, measure, year, place). It is still a
  candidate: case definition and ascertainment are never checked here, and the answer's notes say so.
- context_only: a dimension is known to differ. GBD's figure can be read as background beside the row, never as
  its counterpart, and no call is put on the row.
- unresolved: a dimension the comparison needs isn't declared. The row keeps its call where the cause, measure and
  place are known (an undeclared scope); the note says not to pair a GBD figure with the row, and why.

The policy is declarative: each reason code names the relationship it implies and the words that explain it.
Facts come from the contracts (gbdScope, partial places), the catalog (gbd.causes) and the semantic models
(series measures); no disease is named in this code. Whether a mapping has been reviewed (#441) is a separate question from
whether it applies to this row and is not decided here. The registry never calls GBD and never holds IHME
credentials (hard rule 7).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Relationship = Literal["comparable_candidate", "context_only", "unresolved"]

# How the GBD cause or pathogen a crosswalk names relates to the observed condition (a contract's gbdScope):
# same, broader (GBD's covers more, e.g. a genus for a species), narrower (GBD's covers less), or None when no one
# has declared it.
Scope = Literal["same", "broader", "narrower"]

# Reason code -> (the relationship it implies, the plain words that explain it). Placeholders are filled from the
# row's own facts in `relate`. The order here is the order reasons are listed in an answer.
REASONS: dict[str, tuple[Relationship, str]] = {
    "mapping_unknown": ("unresolved", "no GBD cause is listed for this condition"),
    "no_gbd_cause": ("context_only", "GBD has no cause for this condition ({no_cause})"),
    "year_outside_coverage": (
        "context_only",
        "GBD's estimates end in {gbd_last_year}, so GBD has no figure for {year}",
    ),
    "period_incomplete": (
        "context_only",
        "this figure covers only part of {year}, or may, and GBD's is for the whole year",
    ),
    "period_provisional": ("context_only", "this figure for {year} is provisional and may still change"),
    "broader_pathogen_scope": ("context_only", "GBD's {gbd_scope_name} covers more than {condition}"),
    "narrower_pathogen_scope": ("context_only", "GBD's {gbd_scope_name} covers less than {condition}"),
    "scope_undeclared": (
        "unresolved",
        "GBD's {gbd_scope_name} may cover more than {condition}: it isn't stated to count the same infections",
    ),
    "measure_no_gbd_counterpart": ("context_only", "no GBD measure counts what this {measure} figure counts"),
    "measure_unsupported": (
        "context_only",
        "GBD's pathogen lookup gives only {pathogen_measures}, not {gbd_measure}, so it has no counterpart for this "
        "row",
    ),
    "measure_undeclared": ("unresolved", "no GBD measure is listed as matching this {measure} figure"),
    "partial_geography": ("context_only", "this row covers {area}; GBD models the whole place"),
    "geography_basis_unresolved": (
        "unresolved",
        "places here may be by facility or by patient residence (GBD is by residence)",
    ),
    "area_not_keyed": (
        "unresolved",
        "this row is one figure for {area}, which has no matching GBD location",
    ),
    "location_unmatched": ("unresolved", "this place has no matching GBD location name"),
}

# How a GBD measure code reads in a sentence.
MEASURE_WORDS = {"dalys": "DALYs", "ylds": "YLDs", "ylls": "YLLs"}
# scope_undeclared's words when GBD's name and the condition's are the same, where "counts the same infections as
# itself" would read as a contradiction: what differs may be the case definition.
SAME_NAME_SCOPE = (
    "GBD's {gbd_scope_name} isn't stated to use the same case definition as these reported counts"
)

LEAD: dict[Relationship, str] = {
    "comparable_candidate": (
        "Possible GBD counterpart: the cause, measure, year and place match; check the case definition and "
        "ascertainment before comparing"
    ),
    "context_only": "Background only, not this row's GBD counterpart",
    "unresolved": ("No GBD figure is listed as this row's counterpart, so don't pair it with one"),
}


@dataclass(frozen=True)
class Relation:
    relationship: Relationship
    reasons: tuple[str, ...]
    note: str
    why: str = ""  # the reasons in plain words, without the lead
    parts: tuple[str, ...] = ()  # the same, one for each of `reasons`

    @property
    def codes(self) -> str:
        """The reason codes as one cell: separated by ';', in REASONS order, empty for a candidate."""
        return ";".join(self.reasons)


@dataclass(frozen=True)
class RowFacts:
    """What the policy needs to know about one observed row and the GBD crosswalk keyed to it."""

    condition: str  # the series label, as the clinician reads it
    measure: str  # the series measure (cases, deaths, rate, ...)
    year: int | None
    mapped: bool  # a catalog gbd.causes row names a GBD cause for this condition
    no_cause: str | None = None  # the catalog's reason GBD has no cause, when it records one
    cause: str | None = None
    pathogen: str | None = None
    scope: Scope | None = None
    gbd_measure: str | None = None  # the GBD measure declared for this series' measure; None: none declared
    no_gbd_measure: str | None = None  # the declared reason no GBD measure counts this figure
    pathogen_measures: tuple[str, ...] = ()  # the measures GBD's pathogen lookup documents
    partial_area: str | None = (
        None  # what a row covers that is part of a place (a catchment), never a whole one
    )
    unkeyed_area: str | None = None  # one figure for an area with no place breakdown (a nation, pooled sites)
    basis_unresolved: bool = False
    period_incomplete: bool = False  # the row's status says it covers only part of its period, or may
    period_provisional: bool = False  # the row's status says the figure is provisional
    located: bool = True  # the place has a GBD location name
    gbd_last_year: int = 0


def _time_reasons(f: RowFacts) -> list[str]:
    """Why the row's year or period isn't the one GBD's figure is for. A year past GBD's last says only that."""
    if f.year is not None and f.year > f.gbd_last_year:
        return ["year_outside_coverage"]
    if f.period_incomplete:
        return ["period_incomplete"]
    return ["period_provisional"] if f.period_provisional else []


def relate(f: RowFacts) -> Relation:
    """The relationship of one observed row to GBD, with its reasons and one plain sentence."""
    found: list[str] = []
    if not f.mapped:
        found.append("no_gbd_cause" if f.no_cause else "mapping_unknown")
    else:
        found += _time_reasons(f)
        found.append(
            {"broader": "broader_pathogen_scope", "narrower": "narrower_pathogen_scope", "same": ""}.get(
                f.scope or "", "scope_undeclared"
            )
        )
        if f.gbd_measure is None:
            found.append("measure_no_gbd_counterpart" if f.no_gbd_measure else "measure_undeclared")
        elif f.pathogen and f.gbd_measure not in f.pathogen_measures:
            found.append("measure_unsupported")
        if f.partial_area:
            found.append("partial_geography")
        elif f.unkeyed_area:
            found.append("area_not_keyed")
        elif f.basis_unresolved:
            found.append("geography_basis_unresolved")
        elif not f.located:
            found.append("location_unmatched")
    reasons = tuple(r for r in REASONS if r in found)
    kinds = {REASONS[r][0] for r in reasons}
    rel: Relationship = (
        "context_only" if "context_only" in kinds else "unresolved" if kinds else "comparable_candidate"
    )
    words = {
        "condition": f.condition,
        "measure": f.measure,
        "year": f.year,
        "gbd_last_year": f.gbd_last_year,
        "gbd_scope_name": f.pathogen or f.cause or "",
        "gbd_measure": f.gbd_measure or "",
        "no_cause": (f.no_cause or "").rstrip("."),
        "area": f.partial_area or f.unkeyed_area or "",
        "pathogen_measures": ", ".join(MEASURE_WORDS.get(m, m) for m in f.pathogen_measures),
    }
    same_name = bool(words["gbd_scope_name"]) and str(words["gbd_scope_name"]).lower() in f.condition.lower()
    parts = tuple(
        (SAME_NAME_SCOPE if r == "scope_undeclared" and same_name else REASONS[r][1]).format(**words)
        for r in reasons
    )
    why = "; ".join(parts)
    return Relation(rel, reasons, f"{LEAD[rel]}: {why}." if why else f"{LEAD[rel]}.", why, parts)
