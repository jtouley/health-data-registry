"""Detect any table or map layer whose grain is one person (hard rule 4), whatever adapter reads it.

Dashboards and open-data portals sometimes publish a case list behind an aggregate chart: one row per case with
that person's age, sex, onset date, town or address (Macomb County's ArcGIS layer Recovered_Cases_0902 is one).
This registry serves population-level counts only, so such a table is never served, even when it is public.
``check_grain`` raises on one. What the raise means is its caller's: a live read is refused; a load being stored
keeps everything and carries the finding as a flag (adapters.guard_page, ADR 0029).
``adapters.pages`` runs this check on every page of every portal (Socrata, https_csv, WHO GHO); the Tableau
adapter runs it on each worksheet, by its captions, before anything is projected.

Field names are read as words: Tableau's wrappers (``ATTR(Sex)``, ``MDY(Onset Date)``, ``YEAR(...)``) are taken
off first, and a field matches on any of its words, so ``Patient Gender`` and ``Residence ZIP`` are person
fields as much as ``Sex`` and ``ZIP``. A table is refused when any of these holds:

- a field directly identifies or locates a person: a name, street address, date of birth, phone, e-mail, a
  case, patient, person or record identifier, or a medical record number;
- it has a per-person date (onset, diagnosis, report, specimen, recovery, death ...) next to an exact age or
  sex: with or without a count, that is close to one person per row;
- it has two or more person-level fields (an exact age, sex, race, ethnicity, ZIP code, city of residence, a
  per-person date) and no count or rate field, so each row can only be one case;
- it has two or more person-level fields and most of its counts (more than half of the values read) are 1: one
  row per case again. A count-like name ("Value", "Number", "Total") never silences this; only the values do.

A field is a count or rate by its name, and when rows are read, only if at least one of its values on those rows
stands where a figure belongs: a digit ("3", "<5", "12.3%", "5*"), a mark with no letters ("*", "-") or a word saying
the figure is suppressed, so a small place whose every count is suppressed is still a table of counts. A "Value" or
"Total" column of other words or blanks doesn't silence the "no count" rule. An aggregated caption ("SUM(...)",
"CNT(...)") is a count by construction, and with no rows the name alone decides. One known edge, on the safe side
(hard rule 4): a page whose only measures are blank is read as having no count, since a blank says nothing about
what the column holds.

A source whose contract declares published area figures (publishedAreaFigures) says which columns those are: on a
dashboard a field of one table beside an area, in a spreadsheet named columns of one worksheet of one linked file.
Nothing is inferred from a column's name, and the declaration holds only while the values read as it says
(``_declared_figures``, ``_sheet_figures``).

The PDF reader's own fields are matched by their whole names (source_config): the fields it writes on each line,
"page_number" and "row_number" among them, say where a value was printed and are never counts; "cell_text", the
value as printed, is one.

Aggregate tables pass: "Age Group, Sex, Cases" has grouped ages and real counts, and an age bound ("Age <5 years")
or "All ages" is a group of ages too; "Year, Rate" has no person-level field; and a population estimate ("Age,
Sex, Race, POPESTIMATE", Census's people per single year of age) is a count, whose values the last rule still
reads. A population counts only when the field's whole name is one ("Population", "POPESTIMATE", "POPESTIMATE2021")
and it holds numbers on the rows read (so does a field named exactly "estimate", whose values the last rule reads too): "Population
Type" or a text "Population" column (Staff, Resident) is a category of people, not a count, and a population field
with no rows to read never silences the "no count" rule.
The check reads field names (and, for the last two rules, the values), and a refusal names fields only, never a
value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from health_data_registry.registry import AreaFigure
from health_data_registry.source_config import LINE_FIELDS, LONG_FIELDS


class RowLevelRefused(ValueError):
    """The table's grain is one person (hard rule 4)."""


# Tableau's aggregation and date-part wrappers: "ATTR(Sex)", "MDY(Onset Date)", "AGG(Age)" describe the field
# inside them, so the guard reads that field. SUM/CNT/AVG stay: they make a count (see _AGGREGATED).
_WRAPPER: Final = re.compile(
    r"^\s*(attr|mdy|day|month|year|week|quarter|qtr|agg|min|max|my|tdy|usr|none)\s*\((.*)\)\s*$", re.I
)
# Tableau's own suffixes on a caption: its display text, and a repeated caption's number.
_SUFFIX: Final = re.compile(r"\s*(\(alias\)|#\d+)\s*$", re.I)


def unwrap(field: str) -> str:
    """The field a Tableau caption describes: "ATTR(MDY(Onset Date)) (alias)" -> "Onset Date"."""
    text = str(field).strip()
    while True:
        bare = _SUFFIX.sub("", text).strip()
        m = _WRAPPER.match(bare)
        if m is None:
            return bare
        text = m.group(2)


def _norm(field: str) -> str:
    """snake_case words of a field name: "Onset_Date", "onsetDate" and "Onset Date" all become "onset_date"."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", unwrap(field))
    return "_".join(w for w in re.split(r"[^a-z0-9]+", s.lower()) if w)


_IDENTIFIERS: Final = re.compile(
    r"(^|_)(first_name|last_name|full_name|patient_name|name_of_patient|surname|street|street_address|"
    r"address|addr|home_address|residence_address|dob|date_of_birth|birth_date|birthdate|phone|telephone|"
    r"email|e_mail|ssn|mrn|medical_record(_number)?|case_id|caseid|case_number|case_no|patient_id|person_id|"
    r"record_id|individual_id|client_id)($|_)"
)
_AGGREGATE_WORDS: Final = re.compile(r"(^|_)(group|groups|range|band|bands|bracket|category|cat|grp)($|_)")
# An age bound ("Age <5 years", "age >= 65") or every age ("All ages"): a group of ages, as a group word makes
# one, never one person's age. Read on the field as written, before _norm drops the comparison sign.
_AGE_BOUND: Final = re.compile(r"\bages?\s*(?:<|>|<=|>=|\u2264|\u2265)\s*\d|\ball\s+ages\b", re.I)
# Each kind of person-level field, matched on whole words anywhere in the name. Age is checked before the date
# words, so "Age at Onset" is an age.
_AGE: Final = re.compile(r"(^|_)(age|ages)($|_)")
_SEX: Final = re.compile(r"(^|_)(sex|gender)($|_)")
_PERSON_KINDS: Final = (
    ("age", _AGE),
    ("sex", _SEX),
    ("race", re.compile(r"(^|_)race($|_)")),
    ("ethnicity", re.compile(r"(^|_)(ethnicity|hispanic|latino|latinx)($|_)")),
    ("zip", re.compile(r"(^|_)(zip|zipcode|zip5|res_zip|postal|postcode)($|_)")),
    ("city", re.compile(r"(^|_)(city|town|township|municipality)($|_)")),
    (
        "date",
        re.compile(
            r"(^|_)(onset|symptom|symptoms|birth|recovered|recovery|specimen|dod|dx_date|deceased)($|_)|"
            r"(^|_)(diagnosis|report|reported|death|admit|admission|test|collection|hospitalized|"
            r"discharge|vaccination)_date($|_)|(^|_)date_of_(onset|diagnosis|death|report|admission|test)($|_)"
        ),
    ),
)
_MEASURE: Final = re.compile(
    r"(^|_)(count|counts|cases|case_count|deaths|number|num|n|total|totals|sum|cnt|freq|frequency|rate|rates|"
    r"percent|pct|proportion|incidence|prevalence|records|number_of_records|value|visits|admissions|"
    r"hospitalizations|share|ratio)($|_)"
)
# A population estimate, matched on the whole name only: "Population Type", "Special Population" and "Population
# Group" are categories of people in a line list, never counts.
_POPULATION: Final = re.compile(r"^(population|pop_?estimate)(_?\d{4})?$")
# The value column of the PDF reader's long records, as printed.
_PRINTED_VALUE: Final = LONG_FIELDS[1]
# A measure that is a rate or share, not a count of people: its values are never read for "mostly ones".
_NOT_A_COUNT: Final = re.compile(
    r"(^|_)(rate|rates|percent|pct|proportion|incidence|prevalence|share|ratio|per|avg|average|mean)($|_)"
)
# Tableau and SQL write an aggregated field as "SUM(Cases)", "CNT(Id)", "AGG(Rate)": a count by construction.
_AGGREGATED: Final = re.compile(r"^\s*(sum|cnt|cntd|agg|avg|count|countd|attr\s*\(\s*sum)\s*\(", re.I)


def is_identifier(field: str) -> bool:
    """A field that names, locates or uniquely numbers one person."""
    return bool(_IDENTIFIERS.search(_norm(field)))


def person_kind(field: str) -> str | None:
    """Which kind of person-level field this is (age, sex, race, ethnicity, zip, city, date), or None."""
    if re.match(r"^\s*(sum|cnt|cntd|avg|count|countd)\s*\(", str(field), re.I):
        return None  # an aggregate of people (SUM(Number of Records)), never one person's value
    n = _norm(field)
    if _AGGREGATE_WORDS.search(n):
        return None
    # An age bound makes the age a group, and only the age: "ZIP code, age >= 65" is still a ZIP code.
    bounded = _AGE_BOUND.search(unwrap(field)) is not None
    return next((kind for kind, p in _PERSON_KINDS if p.search(n) and not (bounded and kind == "age")), None)


def is_measure_field(field: str) -> bool:
    """A field that counts or rates a group (Cases, Rate per 100,000, SUM(Number of Records))."""
    return bool(_AGGREGATED.match(str(field))) or bool(_MEASURE.search(_norm(field)))


def is_population_field(field: str) -> bool:
    """A field whose whole name is a population estimate ("Population", "POPESTIMATE", "POPESTIMATE2021")."""
    return bool(_POPULATION.match(_norm(field)))


def _shows_a_figure(value: Any) -> bool:
    """Whether a value stands where a figure belongs: it holds a digit, is a mark with no letters ("*", "-"), or
    says the figure is suppressed. Other words, and blanks, don't."""
    text = "" if value is None else str(value).strip()
    marked = bool(text) and not any(ch.isalpha() for ch in text)
    return marked or any(ch.isdigit() for ch in text) or "suppress" in text.lower()


def _is_measure_on(field: str, rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether ``field`` counts or rates a group in this table: by its name, and on the rows read by its values."""
    if field in LINE_FIELDS:  # where the PDF reader found a value, never a count of people
        return False
    if _AGGREGATED.match(str(field)):
        return True
    if is_population_field(field) or _norm(field) == "estimate":
        return _ones_share(r.get(field) for r in rows)[1] > 0
    if field != _PRINTED_VALUE and not is_measure_field(field):
        return False
    return not rows or any(_shows_a_figure(r.get(field)) for r in rows)


def _ones_share(values: Iterable[Any]) -> tuple[int, int]:
    """(how many values read as exactly 1, how many numeric values were read); blanks and text are skipped."""
    ones = seen = 0
    for v in values:
        if v is None or isinstance(v, bool) or str(v).strip() == "":
            continue
        try:
            x = float(str(v).replace(",", ""))
        except ValueError:
            continue
        seen += 1
        ones += x == 1.0
    return ones, seen


# The person-level kinds that name a place: a declared area figure is taken as a figure only beside these.
_AREA_KINDS: Final = frozenset({"zip", "city"})
# A percent as a dashboard prints it, from 0 to 100 with its sign: the number alone, and the whole cell. A staging
# rule that reads a declared percent uses the same number pattern (tests/test_area_figures.py).
PERCENT_NUMBER: Final = r"(?:100(?:\.0+)?|[0-9]{1,2}(?:\.[0-9]+)?)"
PERCENT_VALUE: Final = re.compile(rf"^{PERCENT_NUMBER}\s*%$")
_COUNT_VALUE: Final = re.compile(r"^(\d{1,3}(,\d{3})+|\d+)$")


def _figure_values(field: str, rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Every non-blank value of ``field`` (or its display text), on rows with and without a place."""
    out = []
    for r in rows:
        for k, v in r.items():
            if unwrap(k) == field and str(v if v is not None else "").strip():
                out.append(str(v).strip())
    return out


def _area_tuple(row: Mapping[str, Any], areas: Sequence[str]) -> tuple[tuple[str, str], ...] | None:
    """The area values of a row that names a place, or None when every area field is blank."""
    area_set = set(areas)
    pairs = tuple(
        sorted(
            (unwrap(k), str(v if v is not None else "").strip())
            for k, v in row.items()
            if unwrap(k) in area_set
        )
    )
    return pairs if any(val for _, val in pairs) else None


def _repeats_an_area(areas: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether two rows that name a place share the same area values: not one row per area."""
    seen: set[tuple[tuple[str, str], ...]] = set()
    for row in rows:
        key = _area_tuple(row, areas)
        if key is None:
            continue
        if key in seen:
            return True
        seen.add(key)
    return False


def record_table(record: Mapping[str, Any]) -> str | None:
    """The "<view>/<worksheet>" a dashboard record came from, or None when either is missing."""
    view, worksheet = (str(record.get(k) or "").strip() for k in ("view", "worksheet"))
    return f"{view}/{worksheet}" if view and worksheet else None


def _table_holds(figure: AreaFigure, areas: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the rows of the declared table read as the declaration says. Rows handed on together say which table
    each came from, and only the declared one's are read here; each other table is checked as it is."""
    mine = [r for r in rows if record_table(r) in (None, figure.table)]
    values = [v for v in _figure_values(figure.field, mine) if v not in figure.marks]
    form = PERCENT_VALUE if figure.kind == "percent" else _COUNT_VALUE
    return bool(values) and all(form.match(v) for v in values) and not _repeats_an_area(areas, mine)


def _declared_figures(
    figures: Sequence[AreaFigure],
    fields: Sequence[str],
    kinds: Mapping[str, str],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """The fields of this table a declaration makes figures (field -> percent or count). None unless every
    person-level field is an area; a field only where it is there and, when rows are read, each of its non-blank
    values is a mark the contract lists or reads as declared, at least one reads as declared, and no area repeats.
    With no rows (the staged-fields check) the name decides, the rows having been checked as the page was read."""
    if not kinds or not set(kinds.values()) <= _AREA_KINDS:
        return {}
    areas = [unwrap(f) for f in kinds]
    out: dict[str, str] = {}
    for figure in figures:
        named = [f for f in fields if f not in kinds and unwrap(f) == figure.field]
        if not named:
            continue
        if rows and not _table_holds(figure, areas, rows):
            continue
        out.update(dict.fromkeys(named, figure.kind))
    return out


# The missing and suppression marks every declaration accepts, beside a limit such as <5 or >95%: punctuation alone
# (*, -) and NA or N/A. Any other mark is one the contract lists (``marks``).
_MARK: Final = re.compile(r"[^0-9A-Za-z]+|[Nn]/?[Aa]")
_LIMIT: Final = re.compile(r"[<>≤≥]=?\s*")
_SHEET_PERCENT: Final = re.compile(r"\d+(\.\d+)?\s*%?")
_SHEET_RANK: Final = re.compile(r"\d+(\.0+)?")


def _reads_as(value: str, kind: str, areas: int) -> bool:
    """A percent from 0 to 100, or a rank from 1 to the number of areas."""
    if kind == "percent":
        return bool(_SHEET_PERCENT.fullmatch(value)) and float(value.rstrip("% ")) <= 100
    return bool(_SHEET_RANK.fullmatch(value)) and 1 <= float(value) <= areas


def _is_mark(value: str, figure: AreaFigure, areas: int) -> bool:
    """A mark kept as sent: one every declaration accepts, one the contract lists, or a limit on the figure."""
    if _MARK.fullmatch(value) or value in figure.marks:
        return True
    limit = _LIMIT.match(value)
    return limit is not None and _reads_as(value[limit.end() :], figure.kind, areas)


def _column_holds(figure: AreaFigure, rows: Sequence[Mapping[str, Any]]) -> bool:
    """Every value of the declared column is a mark, a blank or what the column is declared as, and one is that."""
    texts = [str(v).strip() for r in rows if (v := r.get(figure.field)) is not None]
    values = [v for v in texts if v and not _is_mark(v, figure, len(rows))]
    return bool(values) and all(_reads_as(v, figure.kind, len(rows)) for v in values)


def _sheet_figures(
    figures: Sequence[AreaFigure],
    fields: Sequence[str],
    kinds: Mapping[str, str],
    rows: Sequence[Mapping[str, Any]],
    elsewhere: Sequence[tuple[str, str]],
) -> frozenset[str]:
    """The columns a spreadsheet's declaration makes figures here: all of them or none. None unless the area column
    and each declared column head the table once, each row is an area of the declared kind (or a row the contract
    names) and none repeats, each declared column reads as declared, and nothing else on the worksheet reads as a
    person-level field."""
    mine = [f for f in figures if f.file]
    if not mine or not rows:
        return frozenset()
    area = mine[0].area
    declared = frozenset(f.field for f in mine)
    names = [str(r.get(area) or "").strip().casefold() for r in rows]
    others = (text for header, text in elsewhere if header != area)
    holds = (
        area not in declared
        and area not in kinds
        and all(list(fields).count(f) == 1 for f in (area, *declared))
        and all(kinds.get(f, "date") == "date" for f in declared)
        and set(kinds) <= declared
        and all(n in mine[0].areas for n in names)
        and len(set(names)) == len(names)
        and all(_column_holds(f, rows) for f in mine)
        and not any(person_kind(t) or is_identifier(t) for t in others)
    )
    return declared if holds else frozenset()


def _refuse_mostly_ones(
    name: str, person: Sequence[str], counts: Sequence[str], rows: Sequence[Mapping[str, Any]]
) -> None:
    ones = seen = 0
    for m in counts:
        o, n = _ones_share(r.get(m) for r in rows)
        ones, seen = ones + o, seen + n
    if seen and ones * 2 > seen:
        raise RowLevelRefused(
            f"{name} counts 1 on most rows next to {', '.join(person)}, so each row is one case; its rows aren't "
            "served."
        )


def check_grain(
    name: str,
    fields: Sequence[str],
    rows: Sequence[Mapping[str, Any]] = (),
    *,
    figures: Sequence[AreaFigure] = (),
    elsewhere: Sequence[tuple[str, str]] = (),
) -> None:
    """Raise RowLevelRefused when the table ``name`` (with these fields, and optionally rows) is one row per person.

    ``figures`` are the area figures this table's source contract declares (none unless passed): each counts as a
    figure for the "no count" rule alone, and only as ``_declared_figures`` says. Every other rule stands. A
    spreadsheet's declared columns (``figures`` with a file) are taken as ``_sheet_figures`` says, with ``elsewhere``
    the worksheet's other text cells; the "mostly ones" rule still reads every other count.

    The message names the table and the fields that gave it away, never a value.
    """
    ids = [f for f in fields if is_identifier(f)]
    if ids:
        raise RowLevelRefused(
            f"{name} identifies individual people ({', '.join(ids)}), so its rows aren't served: this registry serves "
            "population counts only."
        )
    kinds = {f: k for f in fields if (k := person_kind(f)) is not None}
    person = list(kinds)
    dates = [f for f, k in kinds.items() if k == "date"]
    traits = [f for f, k in kinds.items() if k in ("age", "sex")]
    if held := _sheet_figures(figures, fields, kinds, rows, elsewhere):
        # The declared columns are figures, not birth dates; any other count is still read for "mostly ones".
        others = [f for f in fields if f not in held and _is_measure_on(f, rows)]
        _refuse_mostly_ones(
            name, sorted(held), [m for m in others if not _NOT_A_COUNT.search(_norm(m))], rows
        )
        return
    if len(person) < 2:
        return
    # A population or estimate field is a count only when it holds numbers on the rows read; with no rows (the
    # staged-fields check), or with text in it, it never silences the "no count" rule.
    declared = _declared_figures([f for f in figures if not f.file], fields, kinds, rows)
    measures = [f for f in fields if f not in kinds and (f in declared or _is_measure_on(f, rows))]
    if not measures:
        raise RowLevelRefused(
            f"{name} has one row per case ({', '.join(person)} for each row, and no count), so its rows aren't served: "
            "this registry serves population counts only."
        )
    if dates and traits:
        raise RowLevelRefused(
            f"{name} gives a person's date ({', '.join(dates)}) next to their {', '.join(traits)}, which is close "
            "to one row per person, so its rows aren't served: this registry serves population counts only."
        )
    counts = [m for m in measures if declared.get(m) != "percent" and not _NOT_A_COUNT.search(_norm(m))]
    _refuse_mostly_ones(name, person, counts, rows)
