"""What a publisher advises about using its own figures, said beside an analysis answer and never in place of it.

A semantic model declares the advice once for its source (registry.PublisherAdvice): which uses it limits (comparing
places, comparing years, reading a trend), which series, conditions or years it covers, and the publisher's exact
words with where they are published. The analysis tools (analysis.py for counts, published.py for the publisher's own
figures) say what they read here, and get back one plain sentence per piece of advice that bears on the question.
Nothing here names a source, and the figure itself is never changed or withheld (hard rule 2).

The same call says the contract constraints a model declares to travel with its figures (registry.ConstraintNote),
in the contract's own words; get_series asks it for those alone, with no uses.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from health_data_registry.period_status import may_be_incomplete
from health_data_registry.registry import (
    AdviceUse,
    ConstraintNote,
    Dataset,
    PublisherAdvice,
    Series,
    spelling_key,
)

if TYPE_CHECKING:
    from health_data_registry.query import Engine

PLACES: AdviceUse = "places"
YEARS: AdviceUse = "years"
TREND: AdviceUse = "trend"
_MAX_NAMED = 3  # series named in one sentence


@dataclass(frozen=True)
class Read:
    """The figures of one series an answer uses together: the years of one row, one comparison or one fit."""

    ds: Dataset
    series: Series
    years: frozenset[int]


@dataclass
class _Said:
    """One piece of advice as an answer needs it: the series and the years it is about."""

    ds: Dataset
    advice: PublisherAdvice
    labels: dict[str, None] = field(default_factory=dict)
    years: set[int] = field(default_factory=set)


def _joined(words: Iterable[object], last: str = "and") -> str:
    items = [str(w) for w in words]
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} {last} {items[-1]}"


def _years_told(engine: Engine, ds: Dataset, a: PublisherAdvice, years: Collection[int]) -> list[int] | None:
    """The years the advice names, for the copy being read: those it names (when tied to a file, only in that file),
    and those its rule about recent years (incomplete_for_months) still covers. None: it names no years at all."""
    if a.raw_sha256 is None and a.incomplete_for_months is None:
        return a.years or None
    copy = engine.manifest(ds.id)
    named = a.years if a.raw_sha256 is None or a.raw_sha256 in copy.raw_sha256 else []
    months = a.incomplete_for_months
    recent = [y for y in years if months is not None and may_be_incomplete(y, months, copy.retrieved_at)]
    return sorted({*named, *recent})


def _bears_on(a: PublisherAdvice, told: list[int] | None, years: Collection[int], *, together: bool) -> bool:
    """Whether the advice is about figures of these years. `together`: the years are set against each other (a
    comparison, a fit), so advice about the years since one bears only on figures from both sides of it."""
    if told is not None:
        return bool(set(told) & set(years))
    if a.since is None:
        return True
    return any(y >= a.since for y in years) and (not together or any(y < a.since for y in years))


def beside_series(ds: Dataset, s: Series) -> Series | None:
    """The series the publisher points to instead of this one, to show beside it, or None."""
    named = {a.beside for a in ds.semantic.publisher_advice if a.beside is not None and a.covers(s)}
    return next((c for c in ds.semantic.series if c.label in named), None)


def years_out_of_trends(engine: Engine, ds: Dataset, s: Series, years: Collection[int]) -> list[int]:
    """The years of these the publisher says not to put in a trend, or leaves out of its own."""
    told = {
        y
        for a in ds.semantic.publisher_advice
        if TREND in a.limits and a.kind != "caution" and a.covers(s)
        for y in _years_told(engine, ds, a, years) or []
    }
    return sorted(told & set(years))


def without_years(years: Sequence[int]) -> str:
    """How a fit that leaves those years out is named, beside the fit that has them."""
    return f"the same trend without {_joined(years)}"


def _what_it_says(a: PublisherAdvice, figures: str) -> str:
    """What the publisher says of those figures, in plain words, without its name."""
    if a.kind == "leaves_out":
        return f"leaves {figures} out of its own trend calculations"
    against = a.kind == "against"
    if a.since is not None:
        does = "advises against" if against else "urges caution in"
        return f"{does} comparing {figures} from {a.since} on with earlier years"
    compared = [u for u in (PLACES, YEARS) if u in a.limits]
    uses = [f"comparing {_joined(compared, 'or')}"] if compared else []
    uses += ["reading a trend"] if TREND in a.limits else []
    does = "advises against" if against else "urges caution when"
    return f"{does} {(', or ' if len(compared) > 1 else ' or ').join(uses)} with {figures}"


def _pointed_to(a: PublisherAdvice, shown: Collection[str]) -> str:
    if not a.beside:
        return ""
    if a.beside in shown:
        return f" The figures for '{a.beside}' are beside them."
    return f" '{a.beside}' can be asked for instead."


def _sentence(said: _Said, everything: bool, shown: Collection[str]) -> str:
    a = said.advice
    years = f"{_joined(sorted(said.years))} " if said.years else ""
    names = [f"'{label}'" for label in said.labels]
    if len(names) > _MAX_NAMED:
        names = [*names[:_MAX_NAMED], f"{len(names) - _MAX_NAMED} more"]
    figures = f"these {years}figures" if everything else f"the {years}figures of {_joined(names)}"
    says = _what_it_says(a, figures)
    return f'{said.ds.entry.agency} {says}: "{a.quote.strip()}"{_pointed_to(a, shown)}'


@dataclass(frozen=True)
class _Answer:
    """What an answer says already, or shows, that decides which declared constraints it still needs."""

    read_from: Collection[str]  # the sources whose figures it shows
    caveats_told: bool  # it carries those sources' general caveats
    synonyms_told: Collection[tuple[str, str]]  # (source id, synonym's name_key) of each synonym note in it

    def needs(self, ds: Dataset, n: ConstraintNote, s: Series) -> bool:
        """Whether the declared constraint is said about series s of source ds."""
        if not n.covers(s) or (n.said_in_caveats and self.caveats_told):
            return False
        if any((ds.id, spelling_key(x)) in self.synonyms_told for x in n.said_with_synonyms):
            return False
        return n.beside_source is None or n.beside_source in self.read_from


def _constraint_notes(
    reads: Sequence[Read], *, caveats_told: bool, synonyms_told: Collection[tuple[str, str]]
) -> list[str]:
    """Each declared contract constraint about a series the answer read, once. `caveats_told`: the answer carries
    the sources' general caveats; `synonyms_told`: the synonym notes it carries. A constraint either already says
    is left out."""
    answer = _Answer({r.ds.id for r in reads}, caveats_told, synonyms_told)
    named = dict.fromkeys(
        (r.ds.id, n.constraint)
        for r in reads
        for n in r.ds.semantic.constraint_notes
        if answer.needs(r.ds, n, r.series)
    )
    texts = {
        (r.ds.id, c.id): c.text
        for r in reads
        if (context := r.ds.contract.context) is not None
        for c in context.constraints
    }
    return [f"{key[0]}: with these figures: {texts[key]} (from this source's contract)" for key in named]


def advice_notes(
    engine: Engine,
    reads: Sequence[Read],
    uses: Collection[AdviceUse],
    *,
    together: bool = False,
    beside: Collection[str] = (),
    caveats_told: bool = False,
    synonyms_told: Collection[tuple[str, str]] = (),
) -> list[str]:
    """One sentence for each piece of advice that limits one of these uses of the figures an answer read, however
    many rows, places or years it is about. Two sources that quote the same words get one sentence. `beside`: the
    labels of the series the answer shows besides those read. Then the declared contract constraints (_constraint_notes),
    whatever the uses."""
    said: dict[tuple[str, str], _Said] = {}
    for r in reads:
        for a in r.ds.semantic.publisher_advice:
            if not set(uses) & set(a.limits) or not a.covers(r.series):
                continue
            told = _years_told(engine, r.ds, a, r.years)
            if not _bears_on(a, told, r.years, together=together):
                continue
            one = said.setdefault(
                (r.ds.entry.agency, a.model_dump_json(exclude={"series", "source"})), _Said(r.ds, a)
            )
            one.labels[r.series.label] = None
            one.years |= set(told or []) & r.years
    labels = {r.series.label for r in reads}
    advice = [_sentence(x, len(x.labels) == len(labels), labels | set(beside)) for x in said.values()]
    return advice + _constraint_notes(reads, caveats_told=caveats_told, synonyms_told=synonyms_told)


def shown_uses(years: Collection[int]) -> list[AdviceUse]:
    """The uses a table of figures invites: comparing its places and years with others, and with several years, a
    trend read down them."""
    return [PLACES, YEARS, *([TREND] if len(set(years)) > 1 else [])]


def compared_uses(places: Collection[str], years: Collection[int]) -> list[AdviceUse]:
    """The uses a comparison of two figures is: between places, between years (a change over time), or neither
    (two groups of one place and year)."""
    return [*([PLACES] if len(set(places)) > 1 else []), *([YEARS, TREND] if len(set(years)) > 1 else [])]


def group_change_years(s: Series) -> list[tuple[int, str]]:
    """(first year, change) for each dated change in who the series' group counts (Series.group_changes)."""
    return [(c.year, c.change) for c in s.group_changes]


def group_change_notes(ds: Dataset, s: Series, years: Iterable[int], *, split: bool) -> list[str]:
    """What a trend or a comparison across years says of a change in who the series' group counts, dated by the
    publisher's footnote (#824): split there (a trend), or read across it."""
    ys = sorted(set(years))
    if not ys:
        return []
    then = (
        "The trend is split there and the parts are never joined."
        if split
        else "The years used fall on both sides of that change, so part of any difference may be who the group "
        "counts, not the disease."
    )
    return [
        f"'{s.label}' ({ds.id}): from {c.year}, {c.change.rstrip('.')} ({ds.entry.agency}'s footnote, {c.source}). "
        f"{then}"
        for c in s.group_changes
        if ys[0] < c.year <= ys[-1]
    ]


def same_figure(a: tuple[Dataset, Series], b: tuple[str, str]) -> bool:
    """Whether series `a` declares that it prints the same figure as series b (dataset id, label)."""
    return any((x.dataset, x.series) == b for x in a[1].same_figure_as)


# One series' loaded figures, by what places them: (place, year, kind of figure) to the value.
Figures = Mapping[tuple[object, ...], float | None]


def same_figure_notes(
    matches: Sequence[tuple[Dataset, Series]], figures: Mapping[tuple[str, str], Figures]
) -> list[str]:
    """For the series that gave an answer (`figures`: source id and label, to what was read), which of them print
    one figure (#882). Said once for a pair, and only as far as the loaded copies bear it out: where they differ on
    a place and year both hold, the note says so instead; where they hold none in common, nothing is said."""
    out: dict[frozenset[tuple[str, str]], str] = {}
    for ds, s in matches:
        mine = (ds.id, s.label)
        for same in s.same_figure_as:
            other = (same.dataset, same.series)
            pair = frozenset((mine, other))
            if pair in out or mine not in figures or other not in figures:
                continue
            a, b = figures[mine], figures[other]
            if not (shared := a.keys() & b.keys()):
                continue
            names = f"'{s.label}' ({ds.id}) and '{same.series}' ({same.dataset})"
            out[pair] = (
                f"{names} are one figure printed in two tables ({same.source}): they are shown each as published, "
                "never as two counts to add or compare."
                if all(a[k] == b[k] for k in shared)
                else f"{names} are declared to print one figure in two tables ({same.source}), but the copies read "
                "here differ, so one may have been revised or read at another time: never add them."
            )
    return list(out.values())
