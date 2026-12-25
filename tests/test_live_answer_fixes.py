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
