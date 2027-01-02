"""Synthetic NHSN antimicrobial resistance rows (hard rule 5: made-up values; CDC's column names and codes),
shared by the definition-change and group tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.published_measures_helpers import ROOT, _lake

DS = "cdc_nhsn_ar_hai"
URL = "https://data.cdc.gov/resource/7wz3-n6um.json"
REG = load_registry(ROOT)

CEFEPIME = "Cefepime-resistant Enterobacter"  # one change, 2020
KLEBSIELLA = "Carbapenem-resistant Klebsiella"  # changes in 2020, 2021 and 2025
MRSA = "Methicillin-resistant Staphylococcus aureus"  # none
YEARS = range(2011, 2026)

_ALL = {
    "event_type": "All Infectious Event Type Data", "age_category": "All Ages Data", "sex": "All Sexes (total)",
    "teaching_hospital": "All Teaching Hospitals Data", "hospital_size": "All Hospital Size Data",
    "facility": "All Facility Data", "procedure": "All Procedure Data",
    "location": "All Location within Hospital Data",
}  # fmt: skip


def row(year: int, phenotype: str, percent: float, **strata: str) -> dict[str, Any]:
    """One published cell: every stratifier at its All margin unless given."""
    return {
        "source": "national", "year": str(year), "geography": "United States", "phenotype": phenotype,
        **_ALL, **strata, "isolates_tested": "1000", "resistant_isolates": str(round(percent * 10)),
        "percent_resistant": str(percent), "lower_confidence_interval": str(round(percent - 1.5, 1)),
        "upper_confidence_interval": str(round(percent + 1.5, 1)), "suppressed": "N", "display_tested": "Y",
    }  # fmt: skip


def _percent(year: int) -> float:
    return round(8.0 + 0.2 * (year - 2011) + (4.0 if year >= 2020 else 0.0), 1)


def _splits(year: int, phenotype: str) -> list[dict[str, Any]]:
    """The splits CDC publishes, shaped as it publishes them: unit only within an infection type, procedure only
    within SSI, teaching status only for general acute care hospitals."""
    cell = lambda pct, **strata: row(year, phenotype, pct, **strata)  # noqa: E731
    return [
        cell(23.0, event_type="CAUTI"),
        cell(21.0, event_type="CLABSI"),
        cell(12.0, event_type="SSI"),
        cell(24.0, event_type="CAUTI", location="ICU"),
        cell(30.0, event_type="CAUTI", location="Onc"),
        cell(25.0, event_type="CLABSI", location="ICU"),
        cell(22.0, event_type="CLABSI", location="Onc"),
        cell(11.0, event_type="SSI", procedure="COLO"),
        cell(9.0, event_type="SSI", procedure="HPRO"),
        cell(15.0, facility="General"),
        cell(28.0, facility="LTAC"),
        cell(17.0, facility="General", teaching_hospital="Yes"),
        cell(13.0, facility="General", teaching_hospital="No"),
        cell(16.0, facility="General", hospital_size="High"),
        cell(14.0, facility="General", hospital_size="Low"),
        cell(18.0, sex="Male"),
        cell(14.5, sex="Female"),
        cell(20.0, age_category="Pediatric"),
        cell(15.8, age_category="Adults"),
    ]


ROWS = [
    *(row(y, p, _percent(y)) for p in (CEFEPIME, KLEBSIELLA, MRSA) for y in YEARS),
    # The splits, for one phenotype with a named series and one without.
    *(r for y in YEARS for p in (CEFEPIME, KLEBSIELLA) for r in _splits(y, p)),
]


def engine(tmp: Path) -> Engine:
    (tmp / "lake").mkdir(exist_ok=True)
    _lake(tmp, REG, DS, URL, ROWS)
    return Engine(registry=REG, lake=tmp / "lake", hub=None, fetch_at_run_time=False)


@pytest.fixture(scope="module")
def ar_eng(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """An engine over a lake holding the synthetic rows; each test module that imports it builds its own."""
    return engine(tmp_path_factory.mktemp("ar"))
