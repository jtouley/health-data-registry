"""What the checks of a copy found, said as facts about the publisher's data (the maintainer's decision of
25 Dec 2026, ADR 0018).

An answer never speaks of checks, failures or warnings. A semantic model declares, per contract rule, the plain
sentence its finding makes (registry.DataFinding) and the figures it is about; an answer says those that bear on what
was asked, and describe_dataset lists every finding. The facts are worked out from the results kept with the copy, so
they need no rebuilt copy or release. Nothing here names a source.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from health_data_registry.quality import (
    FILL_RATE_PREFIX,
    NOT_EVALUATED,
    SAME_KEY_TWICE,
    UNLISTED_LABELS,
    column_phrase,
    fill_rate_note,
    is_check_note,
    rules_for,
)
from health_data_registry.registry import DataFinding, Dataset, Series
from health_data_registry.store import UNCONFIRMED_NOTE

# Where hub.py keeps the results of the copy's own load, beside the release's dbt results.
LOAD_RESULTS = "load_results"


def other_notes(m: Any) -> list[str]:
    """The copy's stored notes an answer says: not those about its checks (what one found is said by said_of), nor
    the record of how a load was read (store.UNCONFIRMED_NOTE), which is get_provenance's alone."""
    kept = [str(n) for n in getattr(m, "notes", None) or () if str(n) != UNCONFIRMED_NOTE]
    return [n for n in kept if not is_check_note(n)]


def _found(m: Any) -> list[Mapping[str, Any]]:
    """The results of the copy's checks that found something, or had no value to look at."""
    kept = getattr(m, "quality", None) or {}
    results = kept.get(LOAD_RESULTS) or (
        kept.get("results") if kept.get("tool") == "contract-rules" else None
    )
    return [r for r in results or () if r.get("status") in ("fail", "warn", NOT_EVALUATED)]


def _count(r: Mapping[str, Any]) -> str:
    n = r.get("rows_affected")
    return f"{r['observed'] if n is None else n:,.10g}"


def _undeclared(ds: Dataset, r: Mapping[str, Any]) -> str:
    """A finding no model declares a sentence for, in words that hold for any rule. It says "the copy read here",
    since nobody has looked at whether the publisher's own file is what differs."""
    if ds.entry.models_in_memory and str(r["test"]) not in {rule.id for rule in rules_for(ds.contract)}:
        # A check of the table made here (a live read's mart), never a fact about the publisher's file.
        return f"{str(r['checks']).rstrip('.')}: {_count(r)}."
    copy = f"In the copy of {ds.entry.agency}'s file read here, "
    column = next((c for c in ds.contract.columns if c.name == r.get("column")), None)
    if r.get("rows_affected") is None:
        return (
            copy
            + "one feature differs from how the file is usually published; describe_dataset gives the detail."
        )
    what = f"the value for {column_phrase(column.description).partition(':')[0]}" if column else "a value"
    return (
        f"{copy}{what} differs from how it is usually published (count: {_count(r)}); describe_dataset gives the "
        "detail."
    )


def _sentence(ds: Dataset, r: Mapping[str, Any], declared: DataFinding | None) -> str:
    if declared is not None:
        return declared.says.replace("{n}", _count(r))
    if str(r["test"]).startswith(FILL_RATE_PREFIX):
        return fill_rate_note(str(r["checks"]))
    checks = str(r["checks"])
    if checks == SAME_KEY_TWICE or checks.startswith(
        UNLISTED_LABELS
    ):  # written for readers, about the rows held
        return f"{checks} Rows: {_count(r)}."
    return _undeclared(ds, r)


def _bears_on(
    ds: Dataset, f: DataFinding, conditions: Iterable[str] | None, series: Sequence[Series] | None
) -> bool:
    """Whether the finding is about the figures an answer read: these series, or, when the answer knows only its
    conditions, any series of them. Neither given: the answer may read the whole table, so every finding is."""
    if series is None and conditions is None:
        return True
    if not f.in_series:
        return False
    if series is None:
        asked = set(conditions or ())
        if asked & set(f.conditions):
            return True
        series = [s for s in ds.semantic.series if s.condition in asked]
        if not series:  # a label with no named series of its own, so its metric isn't known
            return not f.conditions
    return any(f.covers(s) for s in series)


def said_of(
    ds: Dataset, m: Any, *, conditions: Iterable[str] | None = None, series: Sequence[Series] | None = None
) -> list[str]:
    """The findings of this copy an answer says, each one sentence. One with no value to look at is left out: it is
    in describe_dataset (every_finding)."""
    declared = {f.rule: f for f in ds.semantic.data_findings}
    asked = None if conditions is None else list(conditions)
    out = []
    for r in _found(m):
        f = declared.get(str(r["test"]))
        if r["status"] == NOT_EVALUATED or (f is not None and not _bears_on(ds, f, asked, series)):
            continue
        out.append(_sentence(ds, r, f))
    return list(dict.fromkeys(out))  # two undeclared rules on one column read the same


def every_finding(ds: Dataset, m: Any) -> list[str]:
    """Every finding of this copy for describe_dataset, with what the contract expects of the file."""
    declared = {f.rule: f for f in ds.semantic.data_findings}
    out = []
    for r in _found(m):
        expects = str(r["checks"]).rstrip(".")
        if r["status"] == NOT_EVALUATED:
            out.append(
                f"No row has a value in {r.get('column') or 'the column'} to compare with this: {expects}."
            )
            continue
        f = declared.get(str(r["test"]))
        if f is None and str(r["test"]) in {rule.id for rule in ds.contract.quality}:
            out.append(f"Differs from this description of the file (count: {_count(r)}): {expects}.")
        else:
            out.append(_sentence(ds, r, f))
    return out
