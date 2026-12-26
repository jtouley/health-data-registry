"""A private copy saved under an earlier contract text (#1273): read when every change since is metadata (ADR 0026,
as a hub release is), left out otherwise, with the reason in plain words.

Synthetic records and earlier texts only; every store and history folder here is temporary.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import private, tools
from health_data_registry.contract_history import history_path, readable_without_decision
from health_data_registry.query import Engine, QueryRefused, _why_left_out
from health_data_registry.registry import Registry
from tests.adapters.helpers import Site, fetch_of
from tests.mdhhs_pdf_helpers import ROOT, fixture_records
from tests.mdhhs_sti_pages import site_pages

PDF = "mdhhs_hiv_trends"  # one partition, the whole report
PLACED = "mdhhs_sti_county"  # one partition per place
EARLIER = "0.0.1"


def _words(doc: dict[str, Any]) -> None:
    doc["description"]["purpose"] = "Earlier words."


def _first(node: Any, wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any] | None:
    if isinstance(node, dict) and wanted(node):
        return node
    for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else []:
        if (found := _first(child, wanted)) is not None:
            return found
    return None


def _rule(doc: dict[str, Any]) -> None:
    found = _first(doc, lambda n: "mustBe" in n)
    assert found is not None
    found["mustBe"] += 1


def _terms(doc: dict[str, Any]) -> None:
    found = _first(doc, lambda n: n.get("property") == "tier")
    assert found is not None
    found["value"] = "live"


def _schema(doc: dict[str, Any]) -> None:
    found = _first(doc, lambda n: n.get("property") == "sourceField")
    assert found is not None
    found["value"] = "An earlier column heading"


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


def _refusal(eng: Engine, source: str) -> QueryRefused:
    with pytest.raises(QueryRefused) as e:
        eng.manifest(source)
    return e.value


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


@pytest.mark.parametrize("change", [_rule, _terms, _schema], ids=["rules", "terms", "schema"])
@pytest.mark.parametrize("records_sha", [True, False], ids=["with its sha256", "version only"])
def test_a_copy_saved_before_any_other_change_is_left_out_and_says_why(
    catalogue: Registry, tmp_path: Path, change: Callable[[dict[str, Any]], None], records_sha: bool
) -> None:
    now, sha = _with_history(catalogue, tmp_path, PDF, change)
    lake = tmp_path / "lake"
    _store(
        catalogue, lake, PDF, {"contract_version": EARLIER, "contract_sha256": sha if records_sha else None}
    )
    site = Site({})
    eng = _engine(now, lake, fetch_at_run_time=True, getter=site)
    refused = _refusal(eng, PDF)
    assert refused.code == "private_store_left_out"
    assert "was saved before the registry changed how it reads these tables" in str(refused)
    assert (
        now.get(PDF).entry.source.landing_url in refused.next_step and "suggest_datasets" in refused.next_step
    )
    said = f"{refused} {refused.next_step}".lower()
    assert not re.search(r"version|sha256|hash|\bcheck|turned off", said), said
    answer = _ask(now, eng, PDF)
    assert not answer["rows"] and str(refused) in " ".join(answer["notes"]), answer
    assert site.calls == []  # one report, not asked for by place: no live read in its stead


def test_an_earlier_text_that_was_not_kept_leaves_the_copy_out(catalogue: Registry, tmp_path: Path) -> None:
    now, _ = _with_history(catalogue, tmp_path, PDF, _words)
    lake = tmp_path / "lake"
    _store(catalogue, lake, PDF, {"contract_version": "0.0.2", "contract_sha256": None})
    assert _refusal(_engine(now, lake), PDF).code == "private_store_left_out"


def test_a_copy_that_does_not_match_its_record_says_it_could_not_be_opened(
    catalogue: Registry, tmp_path: Path
) -> None:
    lake = tmp_path / "lake"
    _store(catalogue, lake, PDF, {"sha256": "0" * 64})
    refused = _refusal(_engine(catalogue, lake), PDF)
    assert refused.code == "private_store_left_out" and "couldn't be opened" in str(refused)


def _schema_behind(
    catalogue: Registry, tmp_path: Path, only: set[str] | None = None
) -> tuple[Any, Path, Engine]:
    """The county source's store, `only` those partitions (else all) saved before a schema change, and an engine
    that may read its pages live."""
    now, sha = _with_history(catalogue, tmp_path, PLACED, _schema)
    lake = tmp_path / "lake"
    _store(catalogue, lake, PLACED, {"contract_version": EARLIER, "contract_sha256": sha}, only=only)
    return now, lake, _engine(now, lake, fetch_at_run_time=True, getter=Site(site_pages()))


def _ask_wayne(now: Registry, eng: Engine) -> dict[str, Any]:
    return _ask(now, eng, PLACED, locations=["Wayne County, Michigan"], year_start=2024, year_end=2024)


def test_a_place_left_out_is_read_live_and_named_as_saved_earlier_not_as_missing(
    catalogue: Registry, tmp_path: Path
) -> None:
    now, lake, eng = _schema_behind(catalogue, tmp_path, only={"c-82"})
    out = _ask_wayne(now, eng)
    text = json.dumps(out)
    assert out.get("rows"), out
    assert "for Wayne County, Michigan was saved before the registry changed" in text
    assert "doesn't hold Wayne" not in text

    held = _ask(now, _engine(now, lake), PLACED, year_start=2024, year_end=2024)
    text = json.dumps(held)
    assert "Part of the private copy (Wayne County, Michigan) was not used" in text
    assert not re.search(r"Wayne County, Michigan[^.]*not yet read", text)


def test_a_fill_records_which_contract_text_it_saved_under(catalogue: Registry, tmp_path: Path) -> None:
    ds = catalogue.get(PDF)
    _store(catalogue, tmp_path, PDF, {})
    saved = private.read_manifest(private.area(tmp_path, PDF), "all")
    assert saved is not None and saved["contract_sha256"] == ds.contract_sha256


def test_a_question_naming_no_place_keeps_the_live_read_when_nothing_stored_is_readable(
    catalogue: Registry, tmp_path: Path
) -> None:
    now, _, eng = _schema_behind(catalogue, tmp_path)
    asked = _ask_wayne(now, eng)
    assert asked.get("rows"), asked
    assert eng.manifest(PLACED).source_urls  # the pages of the figures just shown, not a refusal


def test_the_reason_given_for_a_place_is_its_own_partitions(catalogue: Registry) -> None:
    left = {"c-82": private.SAVED_EARLIER, "old-part": "a partition the catalog no longer declares"}
    ds = catalogue.get(PLACED)
    assert "was saved before" in _why_left_out(ds, left, ["Wayne County, Michigan"])
    assert "was saved before" in _why_left_out(ds, left)
