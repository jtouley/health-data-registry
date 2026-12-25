"""The read check after a release, on a made-up hub and made-up sources."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from health_data_registry.hub import HubError

ROOT = Path(__file__).resolve().parent.parent


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("read_check", ROOT / "scripts" / "read_check.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


read_check = _script()


def source(id_: str, version: str = "2.0.0", *, hosting: str = "public", store: str | None = None) -> Any:
    entry = SimpleNamespace(hosting=hosting, private_store=store)
    return SimpleNamespace(id=id_, entry=entry, contract=SimpleNamespace(version=version, excerpt_only={}))


class FakeHub:
    def __init__(self, refusals: dict[str, str], held: dict[str, str]) -> None:
        self.refusals, self.held = refusals, held

    def revision(self) -> str:
        return "release-2031-01-01"

    def why_unreadable(self, ds: Any) -> HubError | None:
        code = self.refusals.get(ds.id)
        return HubError(code, "no") if code else None

    def release(self) -> dict[str, Any]:
        return {"sources": {i: {"contract": {"version": v}} for i, v in self.held.items()}}


def run(tmp_path: Path, hub: FakeHub, **kw: Any) -> dict[str, Any]:
    sources = [
        source("toy_a"),
        source("toy_b"),
        source("toy_c"),
        source("toy_d"),
        source("toy_e", hosting="private"),
    ]

    def read(registry: Any, _hub: Any, ds: Any, work: Path) -> None:
        if ds.id == "toy_d":
            raise ValueError("a file that doesn't open")

    got: dict[str, Any] = read_check.check(sources, hub, tmp_path, server="online", read=read, **kw)
    return got


def test_each_problem_names_the_fix_it_needs(tmp_path: Path) -> None:
    hub = FakeHub(
        {"toy_a": "contract_mismatch", "toy_b": "contract_mismatch", "toy_c": "not_on_hub"},
        {"toy_a": "1.0.0", "toy_b": "3.0.0"},
    )
    got = run(tmp_path, hub)
    assert got["problems"] == {"toy_a": "older", "toy_b": "newer", "toy_c": "not_on_hub", "toy_d": "read"}
    assert got["sources"] == 4


def test_the_report_says_who_is_affected_and_names_no_private_source(tmp_path: Path) -> None:
    stores = [source("toy_secret", hosting="private", store="rows")]
    online = run(tmp_path, FakeHub({"toy_c": "not_on_hub"}, {}))
    online["private"] = read_check.private_stores(stores, tmp_path, lambda lake, ds: None)
    text = read_check.report({"online": online, "main": None})
    assert "The online tool can't read 2 of 4 sources" in text
    assert "Private stores read: 0 of 1." in text and "toy_secret" not in text
    assert "The check of the next release of the server didn't run" in text


def test_a_release_every_source_can_be_read_from_says_so(tmp_path: Path) -> None:
    got = {"server": "main", "sources": 4, "release": "release-2031-01-01", "problems": {}}
    assert "can read all 4 public sources" in read_check.report({"main": got})
