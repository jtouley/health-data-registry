"""The review worksheet (#909, first slice): an opt-in description of one condition's revision pattern between two
weekly printings (compare_publications' reconciled pairs, #903), for a human reviewer.

It describes; it never decides. Nothing here scores a pattern, calls it an error or a finding, or concludes anything
about reporting quality, transmission, causation, novelty or publishability. Its numbers are only those the pairs
already hold: signed changes between two numbers, their median size and the total size of the changes ("a size of
revision, not a count of patients affected"), ranks among the areas with a number in both tables, and the same
figures recomputed with areas left out. The search space is stated: every area is left out once, and any cutoff is
the reader's own (drop_largest), never a threshold chosen here (hard rule 16). No percentage is ever worked out, so
a figure that was a dash can never become an increase "from zero". Plain sentences only; codes stay in fmt="json"
(the user's standing rule for #932 and after).
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from typing import Any, NamedTuple


class Area(NamedTuple):
    """One reporting area's pair, as the worksheet reads it."""

    name: str
    first: Any  # the first printing's number, or None
    later: Any  # the later printing's number, or None
    change: float | None  # later minus first, for two numbers only
    paired: bool  # both tables have one row for it
    holds: str  # what the two printings hold, in words ("a number, then a number")
    status: str  # the pairing status in words
    part_of: str | None  # the contract's note when the area covers only part of a place


def _n(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


def _signed(v: float) -> str:
    return f"+{_n(v)}" if v > 0 else _n(v)


def _describe(areas: Sequence[Area]) -> str:
    changes = [a.change for a in areas if a.change is not None]
    up, down = sum(c > 0 for c in changes), sum(c < 0 for c in changes)
    size = [abs(c) for c in changes]
    text = (
        f"{len(changes)} areas have a number in both tables: {up} up, {down} down, {len(changes) - up - down} "
        "unchanged"
    )
    if size:
        text += (
            f"; the typical change was {_n(statistics.median(size))} cases either way, and the changes come to "
            f"{_n(sum(size))} cases in size, ignoring direction"
        )
    return text


def ranks(areas: Sequence[Area], which: str) -> dict[str, int]:
    """Competition ranks, largest first: ties share the higher rank (two areas tied for first are both 1, the next
    is 3). Only areas with a number in both tables are ranked, so the set ranked is the same in both years."""
    numeric = [a for a in areas if a.change is not None]
    values = {a.name: float(getattr(a, which)) for a in numeric}
    return {name: 1 + sum(v > mine for v in values.values()) for name, mine in values.items()}


def worksheet(
    areas: Sequence[Area],
    *,
    condition: str,
    source: str,
    agency: str,
    year: int,
    week: int,
    covers: str,
    statuses: tuple[str, str],
    national: Area | None,
    national_scope: str | None,
    drop_largest: Sequence[int] = (),
) -> list[str]:
    """The worksheet's lines, each a plain sentence, in a fixed order: the same pairs always give the same lines."""
    later = year + 1
    lines = [
        f"Review worksheet, for a person to read: {condition} ({source}), {year} cases through week {week} ({covers}), "
        f"as {agency} printed them in its {year} weekly table and again in its {later} weekly table; both are "
        "provisional weekly figures. The pairs are one area at one week: nothing is added across weeks, and two "
        f"different weeks are never paired. What each printing counts: {statuses[0]} in the {year} table; "
        f"{statuses[1]} in the {later} table."
    ]
    if national is not None:
        first = _n(national.first) if national.first is not None else national.holds.split(", then ")[0]
        last = _n(national.later) if national.later is not None else national.holds.split(", then ")[-1]
        lines.append(
            f"{agency}'s national row: {first} in the {year} table, {last} in the {later} table"
            + (f", a change of {_signed(national.change)}" if national.change is not None else "")
            + (f" (it counts {national_scope})" if national_scope else "")
            + ". It is shown apart from the areas and is not their sum here."
        )
    ordered = sorted((a for a in areas if a.change is not None), key=lambda a: (-abs(a.change or 0), a.name))
    summary = _describe(areas)
    if ordered and all(a.change == 0 for a in ordered):
        summary += "; no area's figure changed"
    lines.append(summary + ". This is a size of revision, not a count of patients affected.")
    if ordered:
        lines.append(
            "largest changes: " + ", ".join(f"{a.name} {_signed(a.change or 0)}" for a in ordered) + "."
        )
    apart = [a for a in areas if a.paired and a.change is None]
    if apart:
        lines.append(
            "kept apart from the numeric pairs: "
            + "; ".join(f"{a.name} ({a.holds})" for a in apart)
            + ". No "
            "change is worked out for them: a figure with no number is never counted as zero."
        )
    unpaired = [a for a in areas if not a.paired]
    if unpaired:
        lines.append("not paired: " + "; ".join(f"{a.name} ({a.status})" for a in unpaired) + ".")
    for a in sorted((a for a in areas if a.part_of), key=lambda a: a.name):
        lines.append(f"{a.name} covers part of a place: {a.part_of}.")
    r0, r1 = ranks(areas, "first"), ranks(areas, "later")
    if r0:
        lines.append(
            f"ranks are among the {len(r0)} areas with a number in both tables, largest first; ties share the higher "
            "rank (two areas tied for first are both 1). An area with a number in only one table is not ranked, so "
            "a change in which areas report doesn't move the others' ranks."
        )
        lines += [f"{name} rank {r0[name]} in {year}, rank {r1[name]} in {later}." for name in sorted(r0)]
        lines += [f"{a.name} is not ranked." for a in sorted(areas, key=lambda a: a.name) if a.name not in r0]
    if len(ordered) > 1:
        for a in ordered:
            rest = [x for x in areas if x.name != a.name]
            lines.append(f"without {a.name}: {_describe(rest)}.")
        lines.append(
            f"every area was left out once ({len(ordered)} views, the whole search space; no threshold was chosen "
            "here). These are exploratory views of one pair of printings, not confirmatory evidence."
        )
    for k in drop_largest:
        gone = ordered[:k]
        rest = [x for x in areas if x.name not in {g.name for g in gone}]
        lines.append(
            f"without the {k} largest changes ({', '.join(g.name for g in gone)}): {_describe(rest)}."
        )
    if drop_largest:
        lines.append(f"cutoffs you asked for: {', '.join(str(k) for k in drop_largest)}.")
    lines += [
        "These are running totals: each week's figure includes every earlier week, so one area's figures over the "
        "weeks are not independent, and neither are the two printings of one year.",
        "This does not establish a reporting error, a change in transmission, a cause, whether a finding is novel, "
        "or whether it is publishable. Possible reasons a printing changes, none checked here: late reports, "
        "corrections, cases moved between areas, or a change in what is counted. The publisher's notes and the "
        "caveats are in the notes.",
        "Next step: check each area you care about against the publisher's own rows (the trace column of "
        'fmt="json" names them), keep this call\'s arguments so you can replay it on the same copy, and look for '
        "prior work with find_prior_work.",
    ]
    return lines
