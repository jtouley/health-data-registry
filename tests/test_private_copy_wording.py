"""A private copy saved under an earlier contract text (#1273): read when every change since is metadata (ADR 0026,
as a hub release is), left out otherwise, with the reason in plain words.

Synthetic records and earlier texts only; every store and history folder here is temporary.
"""

from __future__ import annotations

import copy
import hashlib
import json
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import private, tools
from health_data_registry.contract_history import history_path, readable_without_decision
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.adapters.helpers import fetch_of
from tests.mdhhs_pdf_helpers import ROOT, fixture_records

PDF = "mdhhs_hiv_trends"  # one partition, the whole report
PLACED = "mdhhs_sti_county"  # one partition per place
EARLIER = "0.0.1"


def _words(doc: dict[str, Any]) -> None:
    doc["description"]["purpose"] = "Earlier words."


def _with_history(
    reg: Registry, tmp_path: Path, source: str, change: Callable[[dict[str, Any]], None]
) -> Any:
    """The registry as installed after `change`: an earlier text of the source's contract kept in history."""
    ds = reg.get(source)
    old = copy.deepcopy(dict(ds.contract.raw))
    old["version"] = EARLIER
    change(old)
    data = yaml.safe_dump(old, sort_keys=False, allow_unicode=True).encode()
    root = tmp_path / "root"
    kept = root / history_path(ds.contract.id, EARLIER, hashlib.sha256(data).hexdigest())
    kept.parent.mkdir(parents=True)
    kept.write_bytes(data)
    shutil.copy(ROOT / "contracts/_change_classes.yaml", root / "contracts/_change_classes.yaml")
    read = readable_without_decision(root, ds.contract.id, ds.contract.version, ds.contract.raw)
    now = replace(ds, root=root, metadata_from=read)
    return replace(reg, datasets={**reg.datasets, source: now}), hashlib.sha256(data).hexdigest()


def _partitions(source: str) -> dict[str, list[dict[str, Any]]]:
    records = fixture_records(source)
    if source == PDF:
        return {"all": records}
    out: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        out.setdefault(f"{r['area_type'].lower()}-{r['area_code']}", []).append(r)
    return out


def _store(
    reg: Registry, lake: Path, source: str, saved_as: dict[str, Any], only: set[str] | None = None
) -> None:
    """A private store as a fill leaves it, with `saved_as` over each manifest (None removes a field) of the
    partitions in `only` (all of them when None)."""
    for name, rows in _partitions(source).items():
        url = f"https://www.michigan.gov/{name}"
        private.write_records(lake, reg.get(source), name, rows, [fetch_of(url, name.encode())])
        if only is not None and name not in only:
            continue
        path = private.area(lake, source) / f"{name}.manifest.json"
        manifest = {**json.loads(path.read_text(encoding="utf-8")), **saved_as}
        path.write_text(json.dumps({k: v for k, v in manifest.items() if v is not None}), encoding="utf-8")


def _ask(reg: Registry, eng: Engine, source: str, **more: Any) -> dict[str, Any]:
    condition = "HIV" if source == PDF else "Chlamydia"
    out = tools.get_series(reg, eng, condition=condition, source_id=source, fmt="json", **more)
    assert isinstance(out, dict)
    return out


def _engine(reg: Registry, lake: Path, **more: Any) -> Engine:
    return Engine(registry=reg, lake=lake, hub=None, **{"fetch_at_run_time": False, **more})


@pytest.mark.parametrize("source", [PDF, PLACED])
@pytest.mark.parametrize("records_sha", [True, False], ids=["with its sha256", "version only"])
def test_a_copy_saved_before_a_wording_change_still_answers(
    catalogue: Registry, tmp_path: Path, source: str, records_sha: bool
) -> None:
    now, sha = _with_history(catalogue, tmp_path, source, _words)
    lake = tmp_path / "lake"
    _store(
        catalogue,
        lake,
        source,
        {"contract_version": EARLIER, "contract_sha256": sha if records_sha else None},
    )
    out = _ask(now, _engine(now, lake), source)
    assert out.get("rows"), out
    assert "was not used" not in json.dumps(out)


def test_a_fill_records_which_contract_text_it_saved_under(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(PDF)
    _store(catalogue, tmp_path, PDF, {})
    saved = private.read_manifest(private.area(tmp_path, PDF), "all")
    assert saved is not None and saved["contract_sha256"] == ds.contract_sha256
