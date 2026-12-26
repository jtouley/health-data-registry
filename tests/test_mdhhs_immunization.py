"""MDHHS's immunization report cards and school files, from made-up workbooks to the answers."""

from __future__ import annotations

import functools
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import ingest, private, private_fill, tools
from health_data_registry.history import unchanged
from health_data_registry.landing import ingestion
from health_data_registry.registry import load_registry
from tests.mdhhs_immunization_helpers import CARDS, ROOT, SCHOOLS, filled, getter, site


def _rows(engine: object, sql: str) -> list[list[object]]:
    out = tools.query_sql(engine, sql, fmt="json")  # type: ignore[arg-type]
    assert isinstance(out, dict), out
    return out["rows"]


def _series(engine: object, condition: str, place: str, source: str) -> str:
    return str(
        tools.get_series(
            engine.registry,  # type: ignore[attr-defined]
            engine,  # type: ignore[arg-type]
            condition=condition,
            locations=[place],
            source_id=source,
        )
    )


@pytest.fixture(autouse=True)
def _no_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_HUB", "off")


def test_each_cell_is_read_with_the_labels_around_it(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    got = _rows(
        engine,
        f"SELECT report, statistic, value, denominator, CAST(period_date AS VARCHAR) FROM {CARDS} "
        "WHERE place = 'Bay' AND measure = '1+ MMR' AND statistic IS NOT NULL ORDER BY report, statistic",
    )
    assert ["county report card", "percent", 80.0, "people in MCIR", "2026-03-05"] in got
    assert ["county report card", "US average as printed", 90.1, "people in MCIR", "2026-03-05"] in got
    assert ["all counties workbook", "percent", 80.0, "people in MCIR", None] in got


def test_a_question_about_a_county_or_the_state_is_answered_with_its_date(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    for place, figure in (("Bay County", "80.0"), ("Michigan", "70.0")):
        answer = _series(engine, "MMR vaccination", place, CARDS)
        assert f"2026-03-05,{figure}" in answer, answer
    assert "61.0" not in _series(engine, "4313314 vaccination series", "Michigan", CARDS)


def test_a_county_card_that_differs_from_the_workbook_is_said_and_still_answered(tmp_path: Path) -> None:
    answer = _series(filled(tmp_path, card_mmr=81.0), "MMR vaccination", "Bay", CARDS)
    assert "81.0" in answer
    assert "a value differs from how it is usually published" in answer
    assert "a value differs" not in _series(filled(tmp_path / "same"), "MMR vaccination", "Bay", CARDS)


def test_schools_are_listed_by_county_and_a_county_the_file_lacks_is_said(tmp_path: Path) -> None:
    engine = filled(tmp_path)
    assert _rows(engine, f"SELECT grade, school_year, county FROM {SCHOOLS} ORDER BY county") == [
        ["Kindergarten", 2025, "Bay"],
        ["Kindergarten", 2025, "Gd. Traverse"],  # as sent; answers name the county Grand Traverse
    ]
    assert "Grand Traverse,2025,5.0" in _series(engine, "School waivers", "Grand Traverse County", SCHOOLS)
    assert "no rows for Keweenaw County" in _series(engine, "School waivers", "Keweenaw County", SCHOOLS)


def test_a_county_whose_report_card_cannot_be_read_is_named(tmp_path: Path) -> None:
    engine = filled(tmp_path, unreadable="Keweenaw")
    assert "report files has no figures from these: Keweenaw." in _series(
        engine, "MMR vaccination", "Bay County", CARDS
    )
    refused = _series(engine, "MMR vaccination", "Keweenaw County", CARDS)
    assert "report file for Keweenaw was not read into this copy" in refused, refused


def test_the_report_cards_are_read_in_batches_over_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batched fill (ingest.py): files are asked for a few a day, held, and stored as one read once all are."""
    reg = load_registry(ROOT)
    ds = reg.get(CARDS)
    assert ingest.kind_of(ds) == "fill" and CARDS in ingest.jobs(reg, "fill", scheduled=True)
    assert ds.entry.source.fetching.version_params == ["rev"]
    object.__setattr__(ds.entry.source.fetching, "files_per_run", 2)  # this test's own registry
    pages = site()
    asked: list[str] = []
    fetch = getter(pages)

    def get(url: str, *args: Any, **kwargs: Any) -> Any:
        asked.append(url.rsplit("/", 1)[-1])
        return fetch(url)

    monkeypatch.setattr(private_fill, "fill", functools.partial(private_fill.fill, sleep=lambda _s: None))
    today = [datetime.now(UTC)]

    class Day:
        now = staticmethod(lambda tz=None: today[0])
        fromisoformat = staticmethod(datetime.fromisoformat)

    monkeypatch.setattr(ingest, "datetime", Day)
    found = ingestion(ROOT)
    assert found is not None
    stored = []
    for number in (1, 2):
        monkeypatch.setenv("GITHUB_RUN_ID", str(number))
        today[0] += timedelta(days=1)
        asked.clear()
        job = ingest.Job(reg, tmp_path, ds, found.crawl, scheduled=True, get=get)
        assert ingest.ingest(job, api=None) == 0
        stored.append((private.partitions(tmp_path, ds), [n.split("?")[0] for n in asked if ".xlsx" in n]))
    (first, one), (second, two) = stored
    assert not first and one == ["all.xlsx", "state.xlsx"]  # nothing half read is stored
    assert second and two == ["Bay.xlsx"]  # the held files are not asked for again


def test_a_reread_that_differs_only_in_when_it_was_fetched_is_the_same_read() -> None:
    before = [{"value": "1", "document_retrieved_at": "2026-01-01T00:00:00+00:00"}]
    after = [{"value": "1", "document_retrieved_at": "2026-02-01T00:00:00+00:00"}]
    assert unchanged(before, after)
    assert not unchanged(before, [{**after[0], "value": "2"}])
