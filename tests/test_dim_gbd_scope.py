"""dim_gbd_scope (#983): each contract's gbdScope as a dbt mart, and the one place get_aligned_with_gbd reads a
crosswalk's scope from.

Red first: these tests describe the design in #983's pull request and fail until it is built. The server never
reads the mart from a hub release or lake build: it runs the same generated SQL over the installed contracts, as
conditions.ConditionDim does for dim_condition, so stdio and hosted read the same rows and a release built with an
earlier contract text (ADR 0026) is read with the installed text's scope.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from health_data_registry.registry import GBD_SCOPES, Registry, load_registry

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def registry() -> Registry:
    return load_registry(ROOT)


def test_the_mart_has_an_odcs_contract_whose_scope_code_list_is_the_declared_scopes() -> None:
    from health_data_registry.conditions import model_contract

    contract = model_contract(ROOT, "dim_gbd_scope")
    assert [c.name for c in contract.columns] == [
        "dataset",
        "condition",
        "gbd_cause",
        "gbd_pathogen",
        "scope",
    ]
    assert sorted(dict(contract.column("scope").code_list)) == sorted(GBD_SCOPES)


def test_make_contracts_writes_the_mart_and_its_committed_sql_is_the_generated_text(
    registry: Registry,
) -> None:
    from health_data_registry import transform_gen as tg

    assert tg.DIM_GBD_SCOPE.read_text(encoding="utf-8") == tg.dim_gbd_scope_sql(registry)


def test_one_row_per_declared_scope_and_nothing_else(registry: Registry) -> None:
    # Expected rows straight from each contract's raw gbdScope items, not from the generator's own logic.
    from health_data_registry.gbd_scope import ScopeDim

    dim = ScopeDim(registry)
    declared = {
        (ds.id, i["condition"], i["gbdCause"], i.get("gbdPathogen"), i["scope"])
        for ds in registry
        for p in ds.contract.raw.get("customProperties") or []
        if p.get("property") == "gbdScope"
        for i in p["value"]
    }
    assert declared
    assert set(dim.rows) == declared
    assert len(dim.rows) == len(declared)


def test_a_condition_the_catalog_lists_twice_adds_no_row(registry: Registry) -> None:
    import dataclasses

    from health_data_registry import transform_gen as tg

    ds = registry.get("cdc_arln_cauris")
    x = next(x for x in ds.entry.gbd.causes if x.condition in ds.contract.gbd_scope)
    twice = ds.entry.model_copy(deep=True)
    twice.gbd.causes.append(x.model_copy(update={"cause": "Some other cause", "pathogen": None}))
    reg = dataclasses.replace(
        registry, datasets={**registry.datasets, ds.id: dataclasses.replace(ds, entry=twice)}
    )
    assert tg.dim_gbd_scope_sql(reg) == tg.dim_gbd_scope_sql(registry)


def test_a_repeated_key_is_refused(registry: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry import gbd_scope
    from health_data_registry import transform_gen as tg

    once = tg.dim_gbd_scope_sql(registry)
    monkeypatch.setattr(
        tg,
        "dim_gbd_scope_sql",
        lambda *_a: once.replace("from declared", "from declared union all select * from declared"),
    )
    with pytest.raises(ValueError, match="twice"):
        gbd_scope.ScopeDim(registry)


def test_a_missing_model_contract_refuses_rather_than_falling_back(
    registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import gbd_scope

    def missing(*_a: object) -> None:
        raise FileNotFoundError("contracts/models/dim_gbd_scope.odcs.yaml")

    monkeypatch.setattr(gbd_scope, "model_contract", missing)
    with pytest.raises(FileNotFoundError):
        gbd_scope.ScopeDim(registry)


def test_tools_read_scope_only_from_the_mart() -> None:
    src = (ROOT / "src" / "health_data_registry" / "tools.py").read_text(encoding="utf-8")
    assert not re.search(r"contract\.gbd_scope", src), (
        "tools.py reads gbdScope directly; read ScopeDim instead"
    )


def test_the_mart_gives_every_crosswalk_the_scope_the_two_direct_reads_gave(registry: Registry) -> None:
    # Before #983, tools.py read `ds.contract.gbd_scope.get(condition)` for each crosswalk, at the row facts and at
    # the no-call crosswalks. The mart must give the same answer for every crosswalk, declared or not, so answers
    # stay byte-identical.
    pairs = [(ds, x.condition) for ds in registry for x in ds.entry.gbd.causes]
    assert pairs
    for ds, condition in pairs:
        assert registry.gbd_scopes.scope(ds.id, condition) == ds.contract.gbd_scope.get(condition), (
            ds.id,
            condition,
        )


def test_a_missing_model_contract_stops_the_server_at_start_and_fails_validate(
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from health_data_registry import cli, gbd_scope
    from health_data_registry.server import build_server

    def missing(*_a: object) -> None:
        raise FileNotFoundError("contracts/models/dim_gbd_scope.odcs.yaml")

    monkeypatch.setattr(gbd_scope, "model_contract", missing)
    with pytest.raises(FileNotFoundError):
        build_server(load_registry(ROOT))
    assert cli.validate(load_registry(ROOT), tmp_path) == 1
    assert "FAIL dim_gbd_scope" in capsys.readouterr().err
