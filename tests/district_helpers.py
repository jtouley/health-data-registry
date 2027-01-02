"""The two MDHHS legislative district sources in a private store of made-up rows (hard rule 5)."""

from __future__ import annotations

from pathlib import Path

from health_data_registry import private
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of
from tests.mdhhs_pdf_helpers import ROOT, fixture_records

SENATE, HOUSE = "mdhhs_senate_district_immunization", "mdhhs_house_district_immunization"
MMR = "Measles, Mumps, and Rubella (MMR) Vaccination"


def district_engine(lake: Path) -> Engine:
    reg = load_registry(ROOT)
    for source in (SENATE, HOUSE):
        records = [
            {k: v for k, v in r.items() if not k.startswith("hdr_")} for r in fixture_records(source)
        ]  # the store adds the read dates itself
        private.write_history(
            lake, reg.get(source), records, [fetch_of("https://example.invalid/made-up", b"made up")]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)
