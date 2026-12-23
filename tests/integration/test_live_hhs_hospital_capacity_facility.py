"""Live contract test for hhs_hospital_capacity_facility: Carnegie Mellon's copy still serves HHS's last release.

One hospital and three weeks are asked for. When this fails because the address is gone, the stored load is the only
copy left (see the contract's servers note).
"""

from __future__ import annotations

import re

import pytest

from tests.integration import _live

DS = "hhs_hospital_capacity_facility"
pytestmark = pytest.mark.network


def test_the_copy_still_serves_the_release_the_contract_reads() -> None:
    cat, con, _sem = _live.load(DS)
    url = re.sub(r"hospital_pks=[\d,]+", "hospital_pks=230024", cat["source"]["api_url"])
    url = re.sub(r"collection_weeks=[\d-]+", "collection_weeks=20210103-20210117", url)
    rows = _live.get_json(cat, url.replace("format=csv", "format=json"))
    assert len(rows) == 3
    assert {str(r["publication_date"]) for r in rows} == {"20240308"}
    assert {_live.custom(p)["sourceField"] for p in _live.properties(con)} <= set(rows[0])
    first = min(rows, key=lambda r: r["collection_week"])
    assert first["hospital_name"] == "SINAI-GRACE HOSPITAL"
    assert float(first["total_adult_patients_hospitalized_confirmed_covid_7_day_avg"]) == 19.4
