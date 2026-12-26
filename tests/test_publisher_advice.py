"""What a publisher advises about comparing its figures is declared once per source and said once per answer.

The sentences are generic: every case here is a declaration put on a real source's model, never a rule about one
source (hard rules 2 and 16).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from health_data_registry.publisher_advice import (
    PLACES,
    TREND,
    YEARS,
    Read,
    advice_notes,
    beside_series,
    compared_uses,
    shown_uses,
    years_out_of_trends,
)
from health_data_registry.query import Engine
from health_data_registry.registry import (
    AdviceUse,
    Dataset,
    PublisherAdvice,
    Registry,
    RegistryError,
    _check_publisher_advice,
    load_registry,
)

ROOT = Path(__file__).resolve().parents[1]
DS = "cdc_arbonet_wnv"
SAID = "Use these figures with care."
FILE, LATER_FILE = "a" * 64, "b" * 64


def _engine(fetched: str = "2026-12-11T12:00:00+00:00", sha: str = FILE) -> Engine:
    """An engine that knows one copy: when it was fetched and from which file."""
    copy = SimpleNamespace(retrieved_at=fetched, raw_sha256=[sha])
    return cast(Engine, SimpleNamespace(manifest=lambda _id: copy))


@cache
def _registry() -> Registry:
    return load_registry(ROOT)


def _with(*advice: dict[str, Any]) -> Dataset:
    ds = _registry().get(DS)
    made = [PublisherAdvice(**{"quote": SAID, "source": "https://example.gov/a", **a}) for a in advice]
    return replace(ds, semantic=ds.semantic.model_copy(update={"publisher_advice": made}))


def _notes(
    ds: Dataset, years: Sequence[int], uses: Sequence[AdviceUse], *, together: bool = False, series: int = 1
) -> list[str]:
    reads = [Read(ds, s, frozenset(years)) for s in ds.semantic.series[:series]]
    return advice_notes(_engine(), reads, uses, together=together)


def test_the_uses_an_answer_makes_of_its_figures() -> None:
    assert compared_uses(["Michigan", "Ohio"], [2024, 2024]) == [PLACES]
    assert compared_uses(["Michigan", "Michigan"], [2024, 2023]) == [YEARS, TREND]
    assert compared_uses(["Michigan", "Michigan"], [2024, 2024]) == []  # two groups
    assert shown_uses([2024]) == [PLACES, YEARS]
    assert shown_uses([2023, 2024]) == [PLACES, YEARS, TREND]


@pytest.mark.parametrize(
    ("advice", "said"),
    [
        ({"limits": ["places"]}, "CDC advises against comparing places with these figures"),
        ({"limits": ["places", "years"]}, "CDC advises against comparing places or years with these figures"),
        (
            {"limits": ["places", "years", "trend"]},
            "CDC advises against comparing places or years, or reading a trend with these figures",
        ),
        (
            {"limits": ["trend"], "kind": "caution"},
            "CDC urges caution when reading a trend with these figures",
        ),
        (
            {"limits": ["trend"], "years": [2020, 2021]},
            "CDC advises against reading a trend with these 2020 and 2021 figures",
        ),
        (
            {"limits": ["years", "trend"], "since": 2021},
            "CDC advises against comparing these figures from 2021 on with earlier years",
        ),
        (
            {"limits": ["trend"], "kind": "leaves_out", "years": [2020]},
            "CDC leaves these 2020 figures out of its own trend calculations",
        ),
    ],
)
def test_each_piece_of_advice_is_one_plain_sentence_with_the_publishers_words(
    advice: dict[str, Any], said: str
) -> None:
    got = _notes(_with(advice), range(2018, 2024), [PLACES, YEARS, TREND])
    assert got == [f'{said}: "{SAID}"']


def test_advice_is_said_only_where_it_bears_on_the_question() -> None:
    places = _with({"limits": ["places"]})
    assert _notes(places, [2023], [PLACES]) and not _notes(places, [2022, 2023], [YEARS, TREND])
    one_year = _with({"limits": ["trend"], "years": [2020]})
    assert _notes(one_year, [2019, 2020], [TREND]) and not _notes(one_year, [2021, 2022], [TREND])
    since = _with({"limits": ["years"], "since": 2022})
    assert _notes(since, [2021, 2023], [YEARS], together=True)
    assert not _notes(since, [2022, 2023], [YEARS], together=True)  # both from after the change
    assert not _notes(since, [2020, 2021], [YEARS], together=True)
    assert _notes(since, [2023], [YEARS])  # one figure, which a reader may set beside an earlier one


def test_advice_about_one_series_names_it_beside_the_others() -> None:
    first, second = (s.label for s in _registry().get(DS).semantic.series[:2])
    ds = _with({"limits": ["places"], "series": [first], "beside": second})
    (alone,) = _notes(ds, [2023], [PLACES])
    assert "these figures" in alone and alone.endswith(f"'{second}' can be asked for instead.")
    (both,) = _notes(ds, [2023], [PLACES], series=2)
    assert f"the figures of '{first}'" in both and both.endswith(f"'{second}' are beside them.")


def test_only_advice_against_a_trend_takes_years_out_of_the_second_fit() -> None:
    s = _registry().get(DS).semantic.series[0]
    years = range(2018, 2024)
    assert years_out_of_trends(_engine(), _with({"limits": ["trend"], "years": [2020]}), s, years) == [2020]
    assert (
        years_out_of_trends(
            _engine(), _with({"limits": ["trend"], "years": [2020], "kind": "caution"}), s, years
        )
        == []
    )
    assert years_out_of_trends(_engine(), _with({"limits": ["years"], "years": [2020]}), s, years) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"quote": " "},
        {"source": "http://example.gov/a"},
        {"limits": []},
        {"limits": ["years", "years"]},
        {"years": [2020], "since": 2021},
        {"limits": ["places"], "since": 2021},
        {"kind": "leaves_out"},
        {"raw_sha256": FILE},
        {"years": [2020], "raw_sha256": "abc"},
        {"since": 2021, "incomplete_for_months": 12},
    ],
)
def test_a_declaration_that_cannot_be_said_is_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _with({"limits": ["years"], **bad})


@pytest.mark.parametrize(
    "bad", [{"series": ["Nothing"]}, {"conditions": ["Nothing"]}, {"beside": "Nothing"}, {"years": [1900]}]
)
def test_a_declaration_about_nothing_in_the_source_is_refused(bad: dict[str, Any]) -> None:
    ds = _with({"limits": ["trend"], **bad})
    with pytest.raises(RegistryError, match="publisher_advice names"):
        _check_publisher_advice(DS, ds.entry, ds.semantic)


@pytest.mark.parametrize(
    ("fetched", "sha", "expected"),
    [
        ("2026-12-11", FILE, [2025, 2026]),
        (
            "2027-02-01",
            FILE,
            [2025, 2026, 2027],
        ),  # the same file read later still holds the same incomplete 2025
        ("2026-12-11", LATER_FILE, [2025, 2026]),  # 12 months after 2025 ended is the end of 2026
        ("2027-02-01", LATER_FILE, [2026, 2027]),
        ("2028-01-01", LATER_FILE, [2027, 2028]),
    ],
)
def test_years_named_from_one_file_never_outlive_it_and_a_rule_follows_the_fetch_date(
    fetched: str, sha: str, expected: list[int]
) -> None:
    rule = {"limits": ["trend"], "years": [2025, 2026], "raw_sha256": FILE, "incomplete_for_months": 12}
    ds, s = _with(rule), _registry().get(DS).semantic.series[0]
    eng = _engine(fetched, sha)
    assert years_out_of_trends(eng, ds, s, range(2020, int(fetched[:4]) + 1)) == expected
    # A later file whose years are all complete gets no sentence, rather than one about every year.
    assert not advice_notes(eng, [Read(ds, s, frozenset({2020, 2021}))], [TREND])


def test_aheads_advice_about_recent_years_is_tied_to_the_workbook_its_notes_were_read_from() -> None:
    for ds in (_registry().get("ahead_ehe_indicators"), _registry().get("ahead_ehe_jurisdictions")):
        notes = ds.contract.period_statuses
        recent = next(a for a in ds.semantic.publisher_advice if a.incomplete_for_months is not None)
        assert notes is not None and recent.raw_sha256 == notes.raw_sha256
        assert recent.incomplete_for_months == notes.complete_after


def test_every_declared_sentence_is_free_of_internal_names() -> None:
    declared = [ds for ds in _registry() if ds.semantic.publisher_advice]
    assert declared
    for ds in declared:
        years = {y for a in ds.semantic.publisher_advice for y in a.years} | {2000, 2023, 2024}
        got = advice_notes(
            _engine(),
            [Read(ds, s, frozenset(years)) for s in ds.semantic.series] or [],
            [PLACES, YEARS, TREND],
        )
        # A declared contract constraint opens with its source's id on purpose; only that opening is set aside.
        said = [n.removeprefix(f"{ds.id}: with these figures: ") for n in got]
        assert all(ds.id not in n and "https://" not in n and "semantic" not in n for n in said), ds.id


@pytest.mark.parametrize("virus", ["eee", "jcv", "lac", "pow", "sle", "wnv"])
def test_every_arbonet_source_points_from_all_cases_to_the_neuroinvasive_ones(virus: str) -> None:
    ds = _registry().get(f"cdc_arbonet_{virus}")
    every, neuro = (
        next(s for s in ds.semantic.series if s.filters["type_of_case"] == kind)
        for kind in ("All disease cases", "Neuroinvasive disease cases")
    )
    (advice,) = ds.semantic.publisher_advice
    assert advice.covers(every) and not advice.covers(neuro)
    assert set(advice.limits) == {PLACES, YEARS, TREND}
    assert beside_series(ds, every) == neuro and beside_series(ds, neuro) is None
