"""A stored load checks its contract's primaryKey, as dbt and the live read do (issue #163): a repeated row
qualifies the answer and nothing is blocked or dropped."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pytest

from health_data_registry import crawl, tools
from health_data_registry.adapters import pdf_table
from health_data_registry.quality import (
    Rule,
    blocked_message,
    expected_ids,
    key_rules,
    rules_for,
    run_rules,
)
from health_data_registry.query import Engine
from health_data_registry.store import Manifest, RawFetch, judge_snapshot, latest_snapshot
from health_data_registry.transform_gen import primary_key
from tests.adapters.pdf_fixture import Ruled, render_ruled
from tests.fixture_lake_helpers import registry

ANNUAL = "cdc_nndss_annual_tables"
PAGES = ["https://stacks.cdc.gov/view/cdc/1", "https://stacks.cdc.gov/view/cdc/2"]
REPEATED = "More than one row has the same identifying details"


def report(table: str, michigan: str) -> bytes:
    title = (
        f"Table 2{table}. Annual reported cases* of notifiable diseases, by region and reporting area, United "
        "States, U.S. Territories and Non-U.S. Residents, 2023"
    )
    rows = (("Reporting Area", "Legionellosis"), ("Michigan", michigan), ("Ohio", "2"), ("Utah", "—"))
    return render_ruled(Ruled(tuple(((a,), (b,)) for a, b in rows), title=title))


def refreshed(lake: Path, monkeypatch: pytest.MonkeyPatch, *michigan: str) -> Manifest:
    """One stored load of the annual tables: a made-up report per value, each printing Michigan's row."""
    pages = PAGES[: len(michigan)]
    site: dict[str, bytes] = {}
    for n, (page, value) in enumerate(zip(pages, michigan, strict=True), 1):
        pdf = f"{page}/cdc_{n}_DS1.pdf"
        site[page] = f'<a href="{pdf}">Download</a>'.encode()
        site[pdf] = report("de"[n - 1], value)

    def get(url: str) -> RawFetch:
        return RawFetch(url, site[url], hashlib.sha256(site[url]).hexdigest(), datetime.now(UTC))

    ds = registry().get(ANNUAL)
    # Only the refresh needs fake page discovery. Later reads use the unpatched registry.
    with monkeypatch.context() as patch:
        patch.setattr(pdf_table, "item_pages", lambda _entry, _cfg: pages)
        return crawl.refresh_dataset(ds, lake, get)


def michigan_answer(lake: Path) -> tuple[list[object], list[str]]:
    reg = registry()
    engine = Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
    got = tools.get_series(
        reg, engine, condition="Legionellosis", locations=["Michigan"], source_id=ANNUAL, fmt="json"
    )
    assert isinstance(got, dict)
    value = got["columns"].index("value")
    return [row[value] for row in got["rows"]], got["notes"]


def test_two_reports_printing_one_row_qualify_the_summed_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = refreshed(tmp_path, monkeypatch, "100", "900")
    assert manifest.row_count == 6  # nothing is dropped
    values, notes = michigan_answer(tmp_path)
    assert values == [1000]
    (note,) = [n for n in notes if REPEATED in n]
    assert note.startswith(f"{ANNUAL}: More than one row has the same") and note.endswith(
        "Rows: 6."
    )  # all three places, twice
    assert "data check" not in note and "failed" not in note
    assert "_" not in note.removeprefix(f"{ANNUAL}: ")  # no column name or code


def test_a_kept_copy_judged_again_is_checked_for_repeats_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refreshed(tmp_path, monkeypatch, "100", "900")
    found = latest_snapshot(tmp_path, ANNUAL)
    assert found is not None
    judged = judge_snapshot(found[0], registry().get(ANNUAL))
    assert [r["status"] for r in judged["results"] if r["test"] == "one_row_per_key"] == ["fail"]


def test_a_load_with_no_repeat_passes_and_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = refreshed(tmp_path, monkeypatch, "100")
    assert manifest.quality is not None
    (result,) = [r for r in manifest.quality["results"] if r["test"] == "one_row_per_key"]
    assert result["status"] == "pass"
    values, notes = michigan_answer(tmp_path)
    assert values == [100] and not [n for n in notes if REPEATED in n]


def test_a_record_written_before_the_check_reads_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refreshed(tmp_path, monkeypatch, "100")
    found = latest_snapshot(tmp_path, ANNUAL)
    assert found is not None
    path, _ = found
    record = json.loads((path / "manifest.json").read_text())
    quality = record["quality"]
    quality["results"] = [r for r in quality["results"] if r["test"] != "one_row_per_key"]
    quality["expected_checks"].remove("one_row_per_key")
    (path / "manifest.json").write_text(json.dumps(record))
    ds = registry().get(ANNUAL)
    assert "one_row_per_key" not in expected_ids(ds.contract)
    assert blocked_message(ANNUAL, quality, expected=expected_ids(ds.contract)) is None
    assert blocked_message(ANNUAL, judge_snapshot(path, ds), expected=expected_ids(ds.contract)) is None
    values, notes = michigan_answer(tmp_path)
    assert values == [100] and not [n for n in notes if "data check" in n]


def test_rows_with_an_empty_key_value_are_grouped_as_dbt_groups_them() -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE t (a VARCHAR, b INTEGER)")
    con.execute("INSERT INTO t VALUES (NULL, 1), (NULL, 1), ('x', NULL), ('x', NULL), ('y', 1), (NULL, 2)")
    (result,) = run_rules(con, "t", key_rules(["a", "b"])).results
    assert (result["status"], result["observed"]) == ("fail", 4)


def test_a_contract_with_no_key_gets_no_check() -> None:
    assert key_rules([]) == ()
    assert run_rules(duckdb.connect(), "t", key_rules([])).as_dict()["expected_checks"] == []


def own_rule(query: str) -> Rule:
    return Rule(id="own", kind="sql", description="", dimension="uniqueness", severity="warn",
                comparator="mustBe", bound=0, query=query)  # fmt: skip


@pytest.mark.parametrize(
    ("query", "said_once"),
    [
        ("SELECT COUNT(*) FROM (SELECT a, b FROM {object} GROUP BY b, a HAVING COUNT(*) > 1)", True),
        ("SELECT COUNT(*) FROM (SELECT a, b\n FROM {object}\n GROUP BY ALL HAVING count(*) > 1) AS t", True),
        ("SELECT COUNT(*) FROM (SELECT a FROM {object} GROUP BY a HAVING COUNT(*) > 1)", False),
        ("SELECT COUNT(*) FROM (SELECT a, b FROM {object} WHERE c GROUP BY a, b HAVING COUNT(*) > 1)", False),
        ("SELECT COUNT(*) FROM (SELECT a, lower(b) FROM {object} GROUP BY a, lower(b) HAVING COUNT(*) > 1)", False),
        ("SELECT COUNT(*) FROM {object} WHERE a IS NULL", False),
    ],
)  # fmt: skip
def test_a_contract_that_checks_its_own_key_is_not_checked_twice(query: str, said_once: bool) -> None:
    assert (key_rules(["a", "b"], [own_rule(query)]) == ()) is said_once


def test_rules_are_matched_as_the_contracts_write_them() -> None:
    """The match reads rules as the contracts write them, so a new way of writing one shows here."""
    ds = registry().get("mdhhs_sti_county")  # GROUP BY ALL
    assert key_rules(primary_key(ds.contract), rules_for(ds.contract)) == ()
    ds = registry().get("cdc_fluview_ilinet")
    assert key_rules(primary_key(ds.contract), rules_for(ds.contract)) == ()
    ds = registry().get("croi_abstracts_index")  # its own rule is about another column
    assert len(key_rules(primary_key(ds.contract), rules_for(ds.contract))) == 1
