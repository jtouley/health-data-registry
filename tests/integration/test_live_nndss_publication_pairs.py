"""Live check for compare_publications (#903): CDC's 2023 week-52 table and its 2024 week-52 prior-year column pair
one to one by reporting area. Optional (marker network); it fetches at test time and writes nothing. Figures are
read live, never committed (hard rule 5)."""

from __future__ import annotations

from collections import Counter

import pytest

from health_data_registry.registry import label_key
from tests.integration import _live

DS = "cdc_nndss_weekly"
LABEL = "Candida auris, clinical"
pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def tables() -> dict[str, list[dict[str, str]]]:
    cat, _con, _sem = _live.load(DS)
    out = {}
    for year in ("2023", "2024"):
        out[year] = _live.get_json(
            cat,
            _live.with_query(
                cat["source"]["api_url"],
                {"$query": f"SELECT * WHERE label = '{LABEL}' AND year = '{year}' AND week = 52 LIMIT 500"},
            ),
        )
    return out


def test_each_area_pairs_once_and_the_national_row_on_both_sides(
    tables: dict[str, list[dict[str, str]]],
) -> None:
    keys = {y: Counter(label_key(r["states"]) for r in rows) for y, rows in tables.items()}
    for y, counted in keys.items():
        assert counted and max(counted.values()) == 1, f"{y}: an area printed twice would be an ambiguous key"
    assert "US RESIDENTS" in keys["2023"] and "US RESIDENTS" in keys["2024"]
    jurisdictions = {label_key(r["states"]) for r in tables["2023"] if r.get("location1")}
    later = {label_key(r["states"]) for r in tables["2024"] if r.get("location1")}
    assert len(jurisdictions & later) >= 52  # 50 states, DC and New York City, at least
    assert {"NEW YORK", "NEW YORK CITY"} <= jurisdictions  # kept apart
