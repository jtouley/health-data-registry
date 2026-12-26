"""After a Space deploy, fill-private.yml fills the private stores the new release no longer reads (#1273), judged by
the rule the server reads a copy by (ADR 0026)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from health_data_registry import ingest
from health_data_registry.registry import Registry
from tests.workflows_helpers import workflow_jobs

ROOT = Path(__file__).resolve().parents[1]
DS = "mdhhs_hiv_trends"


def _changed(reg: Registry, change: Callable[[dict[str, Any]], None]) -> Registry:
    """The registry as it would be had DS's contract changed by `change` since HEAD."""
    ds = reg.get(DS)
    raw = copy.deepcopy(dict(ds.contract.raw))
    change(raw)
    now = replace(ds, contract=replace(ds.contract, raw=raw))
    return replace(reg, datasets={**reg.datasets, DS: now})


def test_only_a_source_whose_copy_is_no_longer_read_is_filled(catalogue: Registry) -> None:
    names = ingest.jobs(catalogue, "fill", scheduled=True)
    assert DS in names
    assert ingest.unread_since(catalogue, names, "HEAD") == []
    words = _changed(catalogue, lambda raw: raw["description"].update(purpose="Other words."))
    assert ingest.unread_since(words, names, "HEAD") == []
    fields = _changed(catalogue, lambda raw: raw["schema"][0].update(physicalName="another_table"))
    assert ingest.unread_since(fields, names, "HEAD") == [DS]


def test_a_source_with_no_contract_at_the_earlier_release_is_filled(catalogue: Registry) -> None:
    ds = catalogue.get(DS)
    entry = ds.entry.model_copy(update={"contract": "contracts/not_there_then.odcs.yaml"})
    new = replace(catalogue, datasets={**catalogue.datasets, DS: replace(ds, entry=entry)})
    assert ingest.unread_since(new, [DS], "HEAD") == [DS]


def _step(name: str, job: str, step_id: str) -> dict[str, Any]:
    (step,) = [s for s in workflow_jobs(name)[job]["steps"] if s.get("id") == step_id]
    return dict(step)


def test_the_fill_takes_the_served_release_as_keep_live_does() -> None:
    """Word for word keep-live.yml's step, whose behaviour tests/test_kept_live.py runs."""
    fill, keep = (
        _step("fill-private.yml", "plan", "release"),
        _step("keep-live.yml", "plan", "release"),
    )
    assert fill["run"] == keep["run"] and fill["env"] == keep["env"] and fill["if"] == "inputs.release"
    jobs = workflow_jobs("fill-private.yml")
    assert jobs["plan"]["outputs"]["commit"] == "${{ steps.release.outputs.commit }}"
    (checkout,) = [s for s in jobs["fill"]["steps"] if "actions/checkout" in s.get("uses", "")]
    assert checkout["with"]["ref"] == "${{ needs.plan.outputs.commit }}"
    assert '--since "$since"' in _step("fill-private.yml", "plan", "list")["run"]


def test_each_space_deploy_starts_the_fill() -> None:
    (step,) = [
        s
        for s in workflow_jobs("deploy-space.yml")["keep-live"]["steps"]
        if "fill-private.yml" in s.get("run", "")
    ]
    assert '--ref main -f release="$TAG"' in step["run"] and step["if"] == "${{ !cancelled() }}"
