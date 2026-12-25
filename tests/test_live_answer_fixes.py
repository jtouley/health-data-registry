"""Questions the live 0.1.6 server answered wrongly, each pinned on the registry's own declarations."""

from __future__ import annotations

from pathlib import Path

from health_data_registry import tools
from health_data_registry.registry import load_registry

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = load_registry(ROOT)


def _sources(condition: str) -> set[str]:
    return {ds.id for ds, _ in tools.series_for(REGISTRY, condition)}


def test_tb_reaches_the_detroit_figures_as_tuberculosis_does() -> None:
    assert "detroit_dhd_epi_annual" in _sources("tuberculosis") & _sources("TB")


def test_detroit_coverage_is_never_called_a_fraction() -> None:
    # Its values run past 1 (73.6 for MMR), and both contracts declare percent (0 to 100).
    for ds_id in ("detroit_dhd_resp_immunization", "detroit_dhd_measles_vaccination"):
        ds = REGISTRY.get(ds_id)
        said = [*ds.entry.caveats, *(c.meaning[0] for c in ds.contract.columns if c.meaning)]
        assert not [t for t in said if "fraction" in t], ds_id
