"""The review worksheet (#909, first slice): an opt-in description of one condition's revision pattern between two
weekly printings (compare_publications' reconciled pairs, #903), for a reviewer.

It describes; it never decides. Nothing here scores a pattern, calls it an error, or concludes anything about
reporting quality, transmission, causation, novelty or publishability. Its numbers are only those the pairs already
hold: signed changes between two numbers, their median and total size ("a size of revision, not a count of
patients"), ranks among the areas with a number in both tables, and the same figures recomputed with areas left
out. Every area is left out once, one at a time; any other cutoff is the reader's own (drop_largest), never one
chosen here (hard rule 16). No percentage is ever worked out, so a figure that was a dash can never become an
increase "from zero". Plain sentences only; codes stay in fmt="json" (the user's standing rule for #932 and after).
Areas are told apart by the publisher's own row label (key), never by the name shown, which can repeat.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from typing import Any, NamedTuple


class Area(NamedTuple):
    """One reporting area's pair, as the worksheet reads it."""

    key: str  # the area as the publisher wrote it: unique within one table
    name: str  # the name shown (may repeat, e.g. two rows asked for as one place)
    first: Any  # the first printing's number, or None
    later: Any  # the later printing's number, or None
    first_state: str  # what the first printing holds, in words
    later_state: str  # what the later printing holds, in words
    change: float | None  # later minus first, for two numbers only
    paired: bool  # both tables have one row for it
    status: str  # the pairing status in words
    part_of: str | None  # the contract's note when the area covers only part of a place


def _n(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def _signed(v: float) -> str:
    return f"+{_n(v)}" if v > 0 else _n(v)


def _areas(n: int) -> str:
    return "1 area has" if n == 1 else f"{n} areas have"


def _describe(areas: Sequence[Area]) -> str:
    changes = [a.change for a in areas if a.change is not None]
    up, down = sum(c > 0 for c in changes), sum(c < 0 for c in changes)
    size = [abs(c) for c in changes]
    text = f"{_areas(len(changes))} a number in both tables: {up} up, {down} down, {len(changes) - up - down} unchanged"
    if size:
        text += (
            f"; the median change was {_n(statistics.median(size))} cases, up or down, and the changes add up to "
            f"{_n(sum(size))}, ignoring direction"
        )
    return text


def ranks(areas: Sequence[Area], which: str) -> dict[str, int]:
    """Competition ranks by the case count in one printing, largest first, keyed by the publisher's row label: ties
    share the higher rank (two areas tied for first are both 1, the next is 3). Only areas with a number in both
    tables are ranked, so the set ranked is the same in both printings."""
    values = {a.key: float(getattr(a, which)) for a in areas if a.change is not None}
    return {key: 1 + sum(v > mine for v in values.values()) for key, mine in values.items()}


def worksheet(
    areas: Sequence[Area],
    *,
    condition: str,
    source: str,
    agency: str,
    year: int,
    week: int,
    covers: str,
    statuses: tuple[Sequence[str], Sequence[str]],
    national: Area | None,
    national_scope: str | None,
    drop_largest: Sequence[int] = (),
) -> list[str]:
    """The worksheet's lines, each a plain sentence, in a fixed order: the same pairs always give the same lines."""
    later = year + 1
    lines = [
        f"Review worksheet: {condition} ({source}), {year} cases through week {week} ({covers}), as {agency} "
        f"printed them in its {year} weekly table and again in its {later} weekly table. Both are provisional "
        "weekly figures. Each pair is one area at one week: nothing is added across weeks, and two different weeks "
        "are never paired."
    ]
    if statuses[0] or statuses[1]:
        first, last = "; ".join(statuses[0]), "; ".join(statuses[1])
        lines.append(f"What each printing counts: {first} in the {year} table; {last} in the {later} table.")
    if national is not None:
        first_fig = _n(national.first) if national.first is not None else national.first_state
        last_fig = _n(national.later) if national.later is not None else national.later_state
        lines.append(
            f"{agency}'s national row: {first_fig} in the {year} table, {last_fig} in the {later} table"
            + (f", a change of {_signed(national.change)}" if national.change is not None else "")
            + ("" if national.paired else f" ({national.status})")
            + (f". It counts {national_scope}" if national_scope else "")
            + ". It is shown apart from the areas and is not added up from them here."
        )
    ordered = sorted((a for a in areas if a.change is not None), key=lambda a: (-abs(a.change or 0), a.key))
    summary = _describe(areas)
    if ordered and all(a.change == 0 for a in ordered):
        summary += "; no area's figure changed"
    lines.append(summary[0].upper() + summary[1:] + ": a size of revision, not a count of patients.")
    if ordered:
        lines.append(
            "Changes by size, largest first: "
            + ", ".join(f"{a.name} {_signed(a.change or 0)}" for a in ordered)
            + "."
        )
    apart = [a for a in areas if a.paired and a.change is None]
    if apart:
        lines.append(
            "Kept apart from the areas with a number in both tables: "
            + "; ".join(f"{a.name} ({a.first_state}, then {a.later_state})" for a in apart)
            + ". No change is worked out for "
            + ("it" if len(apart) == 1 else "them")
            + ": a figure with no number is never counted as zero."
        )
    unpaired = [a for a in areas if not a.paired]
    if unpaired:
        lines.append("Not paired: " + "; ".join(f"{a.name} ({a.status})" for a in unpaired) + ".")
    for a in sorted((a for a in areas if a.part_of), key=lambda a: a.key):
        lines.append(f"{a.name} covers part of a place: {a.part_of}.")
    r0, r1 = ranks(areas, "first"), ranks(areas, "later")
    if r0:
        lines.append(
            f"Areas are ranked by their case count in each table, largest first, among the {len(r0)} with a number "
            "in both tables. Ties share the higher rank: two areas tied for first are both 1. An area with a number "
            "in only one table is not ranked, so a change in which areas report doesn't move the others' ranks."
        )
        by_key = {a.key: a for a in areas}
        lines += [
            f"{by_key[k].name}: rank {r0[k]} in the {year} table, rank {r1[k]} in the {later} table."
            for k in sorted(r0)
        ]
        lines += [f"{a.name} is not ranked." for a in sorted(areas, key=lambda a: a.key) if a.key not in r0]
    if len(ordered) > 1:
        for a in ordered:
            rest = [x for x in areas if x.key != a.key]
            lines.append(f"Without {a.name}: {_describe(rest)}.")
        lines.append(
            f"Every area was left out once, one at a time ({len(ordered)} views); no cutoff was chosen here. These "
            "views explore one pair of printings; they are not confirmatory evidence."
        )
    for k in drop_largest:
        gone = ordered[:k]
        keys = {g.key for g in gone}
        rest = [x for x in areas if x.key not in keys]
        what = "the largest change" if k == 1 else f"the {k} largest changes"
        lines.append(f"Without {what} ({', '.join(g.name for g in gone)}): {_describe(rest)}.")
    if drop_largest:
        lines.append(f"Cutoffs you asked for (drop_largest): {', '.join(str(k) for k in drop_largest)}.")
    lines += [
        "These are running totals: each week's figure includes every earlier week, so one area's figures over the "
        "weeks are not independent, and neither are the two printings of one year.",
        "This does not establish a reporting error, a change in transmission, a cause, whether the pattern is "
        "novel, or whether it is publishable. A printing can change because of late reports, corrections, cases "
        "moved between areas, or a change in what is counted; none of these is checked here. The publisher's "
        "notes and caveats follow below.",
        'What to do next: check each area you care about against the publisher\'s own rows (fmt="json" lists them in '
        "the trace column), and look for prior work with find_prior_work. Asking the same question again of the "
        "registry's same copy gives the same worksheet.",
    ]
    return lines
