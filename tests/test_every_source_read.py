"""Every stored source's fixture read through its own staging, intermediate and mart SQL, checked cell by cell.

For each stored source with a synthetic fixture (tests/every_source_helpers.py), so a new plain source needs no dbt
unit test of its own:

- types: each cell the publisher sent reads as the same number, date or text; a sent zero stays 0; an empty cell or a
  declared missing code is empty, never 0;
- rows: as many out as in, at staging (a staging extension's declared rows per record), intermediate and mart;
- status: a mart status declared "published where the column is filled" says so exactly there, seen both ways;
- totals: the mart's is_total_row is the contract's totalRows.

Not checked here:

- the cells of columns a staging extension makes (every column of cdc_atlasplus_sti; the pivoted columns of the two
  HIV characteristics sources and the three TB tables; the MMWR year, week and week end of cdc_fluview_ilinet): the
  oracle would have to redo the extension. Their rows, statuses and totals are checked;
- a status that isn't one of the two exact forms (cdc_covid_adult_coverage, cdc_covid_variants,
  cdc_rsv_adult_coverage and cdc_nhanes_id_prevalence word a published figure by its flags);
- marts other than the source's own fct_ or dim_ (the combined and period marts, such as fct_cdc_nndss_annual, which
  group or filter rows), and the dim_place and place-key joins, which run against empty stand-ins.

Synthetic fixtures only (hard rule 5).
"""

from __future__ import annotations

import functools
from collections import Counter, defaultdict
from typing import Any

import pytest

from health_data_registry import transform_gen as tg
from tests.every_source_helpers import WITH_FIXTURE, Run, read_cell, registry


@functools.cache
def _run(dataset_id: str) -> Run:
    return Run(registry().get(dataset_id))


def _tag(row: dict[str, Any]) -> str:
    """The raw record a row came from: the tag it carried in _raw_sha256, which some marts rename."""
    return str(row.get("_raw_sha256", row.get("raw_sha256")))


@pytest.mark.parametrize("dataset_id", WITH_FIXTURE)
def test_every_cell_reads_as_the_publisher_sent_it(dataset_id: str) -> None:
    run = _run(dataset_id)
    columns = [c for c in run.contract.columns if c.source_field not in run.made]
    layers = {f"stg_{dataset_id}": {c.name: c.name for c in columns}}
    layers[f"int_{dataset_id}"] = layers[f"stg_{dataset_id}"]
    if run.mart:
        read = {c.name: c for c in columns}
        layers["mart"] = {name: src for name, src in run.mart_columns().items() if src in read}
    by_name = {c.name: c for c in columns}
    for table, shown in layers.items():
        for row in run.rows(table):
            tag = _tag(row)
            for name, source in shown.items():
                c = by_name[source]
                want = read_cell(run.contract, c, run.sent[tag].get(c.source_field))
                assert row[name] == want, f"{table}.{name}, {tag}: {run.sent[tag].get(c.source_field)!r}"


@pytest.mark.parametrize("dataset_id", WITH_FIXTURE)
def test_as_many_rows_come_out_as_went_in(dataset_id: str) -> None:
    run = _run(dataset_id)
    want = Counter({tag: run.per_row for tag in run.sent})
    tables = [f"stg_{dataset_id}", f"int_{dataset_id}", *(["mart"] if run.mart else [])]
    for table in tables:
        got = Counter(_tag(r) for r in run.rows(table))
        assert got == want, table


@pytest.mark.parametrize("dataset_id", WITH_FIXTURE)
def test_a_status_says_published_exactly_where_the_figure_is(dataset_id: str) -> None:
    run = _run(dataset_id)
    for status, column in run.statuses().items():
        figures: dict[str, list[bool]] = defaultdict(list)
        for r in run.rows(f"int_{dataset_id}"):
            figures[r["_raw_sha256"]].append(r[column] is not None)
        said: dict[str, list[bool]] = {tag: [] for tag in figures}
        for r in run.rows("mart"):
            said[_tag(r)].append(r[status] == "published")
        seen = set()
        for tag, filled in figures.items():
            assert sorted(said[tag]) == sorted(filled), f"{status} from {column}, {tag}"
            seen.update(filled)
        assert seen == {True, False}, f"{status}: {column} was never seen both filled and empty"


TOTALS = tuple(ds for ds in WITH_FIXTURE if registry().get(ds).contract.total_rows)


@pytest.mark.parametrize("dataset_id", TOTALS)
def test_the_mart_marks_the_contracts_total_rows(dataset_id: str) -> None:
    run = _run(dataset_id)
    total = run.contract.total_rows
    want = run.con.execute(
        f'SELECT _raw_sha256, coalesce(({total}), false) FROM "stg_{dataset_id}"'
    ).fetchall()
    table = "mart" if run.mart else f"int_{dataset_id}"
    rows = run.rows(table)
    if tg.TOTAL_ROW not in rows[0]:  # the mart carries no flag of its own
        rows = run.rows(f"int_{dataset_id}")
    got = [(_tag(r), r[tg.TOTAL_ROW]) for r in rows]
    assert Counter(got) == Counter(want)
