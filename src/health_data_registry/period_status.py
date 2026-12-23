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


def row_status(period_mark: object, period_status: object) -> str:
    """One row's status for an answer: its period's own mark first (a part-year note, which the analysis tools read
    from the start of the text, or a footnote mark like '2024*'), then how final the publisher says it is. Neither
    hides the other."""
    return "; ".join(s for s in (str(period_mark or "").strip(), str(period_status or "").strip()) if s)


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


def period_status_sql(contract: Contract) -> str | None:
    """Per row: its own mark where the publisher has a column for it (provisionalFlag), else its statement for
    the whole dataset (datasetStatus), else None (it marks no status)."""
    if contract.provisional_column:
        mark = f"nullif(trim({_q(contract.provisional_column)}), '')"
        return (
            f"CASE WHEN {mark} IS NOT NULL THEN {_lit(MARKED_STATUS + ' ')} || {_quoted(mark)} "
            f"ELSE {_lit(UNMARKED_STATUS)} END"
        )
    return _dataset_wide(contract)


def summed_period_status_sql(contract: Contract) -> str | None:
    """The same status for a total over several rows (a sum metric's group): how many of its rows the publisher
    marks provisional, with their marks, else the unmarked status; or the dataset-wide statement."""
    if contract.provisional_column:
        mark = f"nullif(trim({_q(contract.provisional_column)}), '')"
        marks = f"string_agg(DISTINCT {_quoted(mark)}, ', ' ORDER BY {_quoted(mark)})"
        return (
            f"CASE WHEN count({mark}) > 0 THEN 'provisional: the publisher marks ' || count({mark}) || ' of the ' "
            f"|| count(*) || ' rows in this total provisional: ' || {marks} ELSE {_lit(UNMARKED_STATUS)} END"
        )
    wide = _dataset_wide(contract)
    return None if wide is None else f"any_value({wide})"
