"""Live contract test for cdc_atlasplus_tb and cdc_atlasplus_hepatitis: one year of each, one declared POST."""

from __future__ import annotations

import json

import pytest

from health_data_registry.fetch import fetch
from tests.integration import _live

pytestmark = pytest.mark.network
HOSTS = frozenset({"gis.cdc.gov"})
SOURCES = ("cdc_atlasplus_tb", "cdc_atlasplus_hepatitis")


@pytest.mark.parametrize("ds", SOURCES)
def test_one_year_answers_in_the_declared_shape_with_known_labels(ds: str) -> None:
    cat, _con, _sem = _live.load(ds)
    atlas = cat["source"]["dashboard_export"]["atlasplus"]
    book = json.loads(fetch(atlas["codebook_url"], allowed_hosts=HOSTS, timeout=120).content)
    names = {v["id"]: v["name"] for v in book["varvals"]}
    codes, _years, places, races, sexes, ages, categories = atlas["request"]["bodies"][-1]["VariableIDs"][
        "id_text"
    ]
    ids = [*codes, 545, *range(places["first"], places["last"] + 1), *races, *sexes, *ages, *categories]
    answer = fetch(
        cat["source"]["api_url"], allowed_hosts=HOSTS, method="POST", max_redirects=0,
        content_type="application/json; charset=utf-8",
        body=json.dumps({"VariableIDs": ",".join(map(str, ids))}).encode(), timeout=170, read_timeout=130,
    )  # fmt: skip
    rows = json.loads(answer.content)["sourcedata"]
    assert rows and {len(r) for r in rows} == {atlas["row_width"]}
    assert {names[r[0]] for r in rows} <= set(cat["conditions"]["labels"])
    assert all(r[9] is None or r[9] >= 0 for r in rows)
