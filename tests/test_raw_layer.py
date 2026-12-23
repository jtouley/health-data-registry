"""Hard rule 15 for every stored source: the raw records dbt reads hold each value exactly as the publisher sent it.

One test per stored source, from its synthetic transform fixture (tests/fixtures/transform/raw_records), so a new
source needs its fixture and its id in STORED, never a test file of its own (#1001); the guard below fails a stored
source that has neither. The per-source tests that only
repeated this check run here too, on their own hand-written records; per-source tests that also check a source's
own absent values or labels stay in their files.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch, without_whole_load

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "tests" / "fixtures" / "transform" / "raw_records"

# Every stored source with a transform fixture, listed so each one is a test case of its own. Left out:
# cdc_nhsn_hrd, whose fixture carries only the fields its dbt models read (fewer than its contract requires of a
# load); tests/test_source_cdc_nhsn_hrd.py checks its raw layer on a full layout. Live-only sources (read live,
# never stored) have no raw layer.
STORED = (
    "cdc_abcs_group_a_strep",
    "cdc_abcs_group_b_strep",
    "cdc_abcs_haemophilus_influenzae",
    "cdc_abcs_meningococcal",
    "cdc_abcs_pneumococcal",
    "cdc_adult_vax_coverage",
    "cdc_arbonet_eee",
    "cdc_arbonet_jcv",
    "cdc_arbonet_lac",
    "cdc_arbonet_pow",
    "cdc_arbonet_sle",
    "cdc_arbonet_wnv",
    "cdc_arln_cauris",
    "cdc_atlasplus_hiv_historic",
    "cdc_atlasplus_sti",
    "cdc_beam_report",
    "cdc_covid_adult_coverage",
    "cdc_covid_variants",
    "cdc_covidnet_clinical",
    "cdc_fluvaxview_coverage",
    "cdc_fluview_ilinet",
    "cdc_foodnet_annual",
    "cdc_haicviz_candidemia",
    "cdc_haicviz_cdi",
    "cdc_haicviz_isa",
    "cdc_haicviz_mugsi",
    "cdc_heptracker",
    "cdc_hiv_diagnoses_characteristics",
    "cdc_hiv_prevalence_characteristics",
    "cdc_hiv_surveillance_report",
    "cdc_lyme_county",
    "cdc_lyme_county_1992_2007",
    "cdc_lyme_county_2008_2021",
    "cdc_nhanes_id_prevalence",
    "cdc_nhsn_admission_levels",
    "cdc_nhsn_ar_hai",
    "cdc_nhsn_nursing_home_resp",
    "cdc_nis_child_coverage",
    "cdc_nis_teen_coverage",
    "cdc_nndss_annual_tables",
    "cdc_nndss_weekly",
    "cdc_nors_outbreaks",
    "cdc_nrevss_positivity",
    "cdc_nssp_ed_demographics",
    "cdc_nssp_ed_trajectories",
    "cdc_nssp_lab_positivity",
    "cdc_nvsn_positivity",
    "cdc_nwss_wval",
    "cdc_respnet",
    "cdc_rsv_adult_coverage",
    "cdc_rsvnet_clinical",
    "cdc_schoolvaxview_kindergarten",
    "cdc_sti_annual",
    "cdc_sti_state_rates",
    "cdc_svi_county",
    "cdc_tb_age_group",
    "cdc_tb_race_ethnicity",
    "cdc_tb_reporting_areas",
    "census_county_pop",
    "census_state_pop_age",
    "cms_hai_national",
    "cms_hai_state",
    "hhs_hospital_capacity_facility",
    "nchs_covid_deaths_age_state",
    "nchs_covid_deaths_week_state",
    "nchs_resp_deaths_pct",
)
NOT_LOADABLE_FROM_FIXTURE = ("cdc_nhsn_hrd",)

# The per-source test files whose raw-layer test was only this check, on their own records.
SOURCE_TESTS = (
    "cdc_abcs_meningococcal",
    "cdc_adult_vax_coverage",
    "cdc_beam_report",
    "cdc_covid_adult_coverage",
    "cdc_covid_variants",
    "cdc_fluvaxview_coverage",
    "cdc_fluview_ilinet",
    "cdc_haicviz_candidemia",
    "cdc_nors_outbreaks",
    "cdc_nrevss_positivity",
    "cdc_nssp_ed_trajectories",
    "cdc_nssp_lab_positivity",
    "cdc_nwss_wval",
    "cdc_rsv_adult_coverage",
    "nchs_resp_deaths_pct",
)


def _kept(
    tmp_path: Path, registry: Registry, dataset_id: str, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The raw records a snapshot of `records` writes for dbt, read back."""
    ds = without_whole_load(registry, dataset_id).get(dataset_id)
    lake = tmp_path / "lake"
    lake.mkdir()
    sent = tmp_path / "records.ndjson"
    write_ndjson(sent, records)
    host = sorted(ds.entry.source.hosts)[0]
    build_snapshot(lake, ds, [raw_fetch(f"https://{host}/{dataset_id}", records)], [sent])
    files = list((lake / "raw_records" / dataset_id).glob("*.ndjson"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


def _assert_kept_as_sent(sent: list[dict[str, Any]], kept: list[dict[str, Any]]) -> None:
    for record, row in zip(sent, kept, strict=True):
        assert {k: row[k] for k in record} == record


@pytest.mark.parametrize("dataset_id", STORED)
def test_a_stored_source_s_raw_layer_keeps_its_fixture_as_sent(tmp_path: Path, dataset_id: str) -> None:
    """A source's fixture files are loaded as one snapshot. A fixture with two files (cdc_nndss_weekly) models two
    loads for dbt, and the second is no complete publisher pull on its own: its quality checks can't be judged, so
    a refresh would refuse it alone. The raw layer keeps every row it is given, so the check holds either way."""
    records = [
        json.loads(line)
        for path in sorted((FIXTURES / dataset_id).glob("*.ndjson"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert records
    _assert_kept_as_sent(records, _kept(tmp_path, load_registry(REPO), dataset_id, records))


@pytest.mark.parametrize("name", SOURCE_TESTS)
def test_a_source_test_s_own_records_are_kept_as_sent(tmp_path: Path, name: str) -> None:
    module = importlib.import_module(f"tests.test_source_{name}")
    _assert_kept_as_sent(module.RECORDS, _kept(tmp_path, load_registry(REPO), module.DS, module.RECORDS))


def test_every_stored_source_has_a_fixture_and_is_listed() -> None:
    stored = {ds.id for ds in tg.stored(load_registry(REPO))}
    with_fixture = {p.name for p in FIXTURES.iterdir() if p.is_dir()}
    assert set(STORED) == (stored & with_fixture) - set(NOT_LOADABLE_FROM_FIXTURE)
    # A stored source without a fixture would otherwise get no raw-layer test at all.
    assert stored - with_fixture <= set(NOT_LOADABLE_FROM_FIXTURE), sorted(stored - with_fixture)
    assert len(STORED) == len(set(STORED)) and len(SOURCE_TESTS) == len(set(SOURCE_TESTS))
