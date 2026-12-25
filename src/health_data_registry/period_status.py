"""How final the publisher says a row is, generated from what its contract declares (idDimensions), never per source.

One module that both the dbt generator (transform_gen: the intermediate model's period_status column) and the read
path (query.py) import, so the two cannot drift and the server never needs dbt installed to start: this module
imports nothing from dbt.
"""

from __future__ import annotations

from health_data_registry.registry import Contract

PERIOD_STATUS = "period_status"
MARKED_STATUS = "provisional: the publisher marks this row"
UNMARKED_STATUS = "not marked provisional: the publisher marks its provisional rows, and doesn't say an unmarked row is final"
NO_PERIOD_STATUS = "the publisher marks no provisional or final status for this row"
STALE_PERIOD_NOTES = (
    "the publisher's notes on which years are preliminary were read in an earlier version of this file, so they "
    "are not applied here"
)
# The status of a year whose figure stops before 31 December (a contract's periodThrough, or a publisher's note),
# whose last day is not stated, or that had not ended when it was fetched: every analysis treats each as a period
# still in progress, as it does a running total, and never fits it as a whole year.
PART_YEAR = "provisional: covers only through"
PERIOD_END_UNSTATED = (
    "provisional: the last day this figure covers is not stated, so it may not be the whole year"
)
YEAR_NOT_OVER = "provisional: the year had not ended when this figure was fetched"
PART_YEARS = (PART_YEAR, PERIOD_END_UNSTATED, YEAR_NOT_OVER)
HASH_COLUMN = "document_sha256"
FETCHED_COLUMN = "document_retrieved_at"


def row_status(period_mark: object, period_status: object) -> str:
    """One row's status for an answer: its period's own mark first (a part-year note, which the analysis tools read
    from the start of the text, or a footnote mark like '2024*'), then how final the publisher says it is. Neither
    hides the other."""
    return "; ".join(s for s in (str(period_mark or "").strip(), str(period_status or "").strip()) if s)


def year_not_over(status: str, year: int | None, retrieved_at: str) -> str:
    """The status, with a year that had not ended when the copy was fetched marked as a part year, whatever the
    publisher marks. One the status already marks as a part of its year keeps its own, more exact, words."""
    fetched = retrieved_at[:4]
    if year is None or not fetched.isdigit() or year < int(fetched) or status.lower().startswith(PART_YEARS):
        return status
    return row_status(YEAR_NOT_OVER, status)


def not_final(status: str, observation_type: str = "") -> bool:
    """Whether a row's status, one mark or several joined by "; ", says its figure is provisional or not the whole
    period (still running, or a total that stops part way). A later year's table restating a year's figure is a
    revised provisional one."""
    if observation_type == "subsequent_year_restatement":
        return True
    return any(said.startswith(("provisional", "incomplete")) for said in status.lower().split("; "))


def _complete_from(year: int, months: int) -> str:
    """The first day a year counts as complete, `months` after it ended (ISO date)."""
    return f"{year + 1 + months // 12:04d}-{months % 12 + 1:02d}-01"


def may_be_incomplete(year: int, months: int, retrieved_at: str) -> bool:
    """Whether a copy fetched then holds a year the publisher still calls incomplete: fewer than `months` have passed
    since the year ended. A copy with no fetch date may."""
    return retrieved_at[:10] < _complete_from(year, months)


def select_period_status(sel: list[str], columns: list[str], expr: str | None) -> None:
    """Add the status to a read's select list and its column names, where the contract declares one."""
    if expr:
        sel.append(f"{expr} AS {PERIOD_STATUS}")
        columns.append(PERIOD_STATUS)


def _quote(text: str, mark: str) -> str:
    """Text inside a SQL quote mark, the mark doubled within: '"' for an identifier, "'" for a literal."""
    return mark + text.replace(mark, mark * 2) + mark


def _q(ident: str) -> str:
    return _quote(ident, '"')


def _lit(value: str) -> str:
    return _quote(value, "'")


def _quoted(expr: str) -> str:
    """SQL text: a value in double quotes, so a mark or statement holding an apostrophe still reads as one."""
    return f"'\"' || {expr} || '\"'"


def _dataset_wide(contract: Contract) -> str | None:
    status = contract.dataset_status
    if status is None:
        return None
    # The source stays in the contract and in provenance: a reply gives a URL only when asked (hard rule 17).
    return _lit(f'{status.status}: the publisher says of the whole dataset "{status.statement}"')


def _notes_period_status(contract: Contract) -> str | None:
    """Per row: the status the publisher's notes give this period, only when the file's hash still matches."""
    notes = contract.period_statuses
    if notes is None:
        return None
    year = f"CAST({_q(notes.period_column)} AS VARCHAR)"
    hash_ok = f"lower(CAST({_q(HASH_COLUMN)} AS VARCHAR)) = {_lit(notes.raw_sha256)}"
    fetched = f"coalesce(left(CAST({_q(FETCHED_COLUMN)} AS VARCHAR), 10), '')"
    given = [
        (
            f"CAST({_q(v.column)} AS VARCHAR) = {_lit(v.value)} AND {year} = {_lit(period)}",
            period,
            status,
            v.complete_after,
        )
        for v in notes.by_value
        for period, status in v.by_period
    ] + [
        (f"{year} = {_lit(period)}", period, status, notes.complete_after)
        for period, status in notes.by_period
    ]

    def later(when: str, period: str, months: int | None) -> str:
        # In a later file a year these notes call a part year may still be one, until the publisher's own time to
        # complete a year has passed; with none stated, until someone reads that file's notes. A year past it says
        # so here, so it never falls to a later entry for the same year.
        if months is None:
            return f"WHEN {when} THEN {_lit(PERIOD_END_UNSTATED)}"
        whole = f"{fetched} >= {_lit(_complete_from(int(period), months))}"
        return (
            f"WHEN {when} THEN CASE WHEN {whole} THEN {_lit(STALE_PERIOD_NOTES)} "
            f"ELSE {_lit(PERIOD_END_UNSTATED)} END"
        )

    stale = " ".join(
        later(when, period, months) for when, period, said, months in given if said.startswith(PART_YEAR)
    )
    if stale:
        stale = f"CASE {stale} ELSE {_lit(STALE_PERIOD_NOTES)} END"
    named = " ".join(f"WHEN {when} THEN {_lit(status)}" for when, _, status, _ in given)
    return (
        f"CASE WHEN NOT ({hash_ok}) THEN {stale or _lit(STALE_PERIOD_NOTES)} {named} "
        f"ELSE {_lit(NO_PERIOD_STATUS)} END"
    )


def period_status_sql(contract: Contract) -> str | None:
    """Per row: its own mark where the publisher has a column for it (provisionalFlag), else its statement for
    the whole dataset (datasetStatus), else the status its notes give named periods (periodStatuses), else None
    (it marks no status)."""
    if contract.provisional_column:
        mark = f"nullif(trim({_q(contract.provisional_column)}), '')"
        return (
            f"CASE WHEN {mark} IS NOT NULL THEN {_lit(MARKED_STATUS + ' ')} || {_quoted(mark)} "
            f"ELSE {_lit(UNMARKED_STATUS)} END"
        )
    if (wide := _dataset_wide(contract)) is not None:
        return wide
    return _notes_period_status(contract)


def summed_period_status_sql(contract: Contract) -> str | None:
    """The same status for a total over several rows (a sum metric's group): how many of its rows the publisher
    marks provisional, with their marks, else the unmarked status; or the dataset-wide statement; or the
    notes-based status of the periods in the total."""
    if contract.provisional_column:
        mark = f"nullif(trim({_q(contract.provisional_column)}), '')"
        marks = f"string_agg(DISTINCT {_quoted(mark)}, ', ' ORDER BY {_quoted(mark)})"
        return (
            f"CASE WHEN count({mark}) > 0 THEN 'provisional: the publisher marks ' || count({mark}) || ' of the ' "
            f"|| count(*) || ' rows in this total provisional: ' || {marks} ELSE {_lit(UNMARKED_STATUS)} END"
        )
    wide = _dataset_wide(contract)
    if wide is not None:
        return f"any_value({wide})"
    notes = _notes_period_status(contract)
    return None if notes is None else f"any_value({notes})"
