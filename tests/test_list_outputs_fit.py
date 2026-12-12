"""Every unfiltered list-style answer fits in one hosted reply, with the real catalog and at three times its size.

The hosted server refuses any answer over its reply cap (HDR_MAX_RESULT_CHARS, hosted.CallGuard), so a tool a
clinician calls with no arguments must fit whatever the catalog grows to (#780). Each source here is as if fetched
with three raw files, the longest a list row gets.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.hosted import HostedConfig
from health_data_registry.paging import wire_size
from health_data_registry.registry import Dataset, Registry, load_registry

REPO = Path(__file__).resolve().parents[1]
HEX = "0123456789abcdef" * 4  # a sha256's length


@dataclass
class _Manifest:
    retrieved_at: str = "2026-12-01T12:00:00+00:00"
    raw_sha256: list[str] = field(default_factory=lambda: [HEX, HEX, HEX])
    snapshot_id: str = "20261201T120000Z-000000000001"
    contract_version: str = "0.1.0"
    release_ref: str | None = None


class _FetchedEngine:
    """An engine that has fetched every source: only what the list tools read of one (manifests)."""

    def __init__(self, registry: Any) -> None:
        self.manifests = {ds.id: _Manifest() for ds in registry}

    def connect(self) -> None:
        return None


class _Copy:
    """A source under another id, so a catalog can be grown without two rows of one source."""

    def __init__(self, ds: Dataset, n: int) -> None:
        self._ds, self.id = ds, f"{ds.id}_copy{n}"
        self.entry = _Renamed(ds.entry, self.id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ds, name)


class _Renamed:
    def __init__(self, entry: Any, new_id: str) -> None:
        self._entry, self.id = entry, new_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._entry, name)


class _Grown:
    """The real catalog `times` over: each source, then copies of it under new ids."""

    def __init__(self, registry: Registry, times: int) -> None:
        self._registry = registry
        self._all = [ds if n == 0 else _Copy(ds, n) for ds in registry for n in range(times)]
        self._by_id = {ds.id: ds for ds in self._all}

    def __iter__(self) -> Iterator[Any]:
        return iter(self._all)

    def __len__(self) -> int:
        return len(self._all)

    def get(self, source_id: str) -> Any:
        return self._by_id[source_id]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._registry, name)


CALLS: dict[str, Callable[[Any, Any, str], Any]] = {
    "list_sources": lambda reg, eng, fmt: tools.list_sources(reg, eng, fmt=fmt),
    "list_caveats": lambda reg, eng, fmt: tools.list_caveats(reg, fmt=fmt),
    "search_datasets": lambda reg, eng, fmt: tools.search_datasets(reg, topic="", engine=eng, fmt=fmt),
}


@pytest.fixture(scope="module")
def registry() -> Registry:
    return load_registry(REPO)


def _cap(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.delenv("HDR_MAX_RESULT_CHARS", raising=False)
    return HostedConfig().max_result_chars


@pytest.mark.parametrize("tool", sorted(CALLS))
@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize("times", [1, 3])
def test_an_unfiltered_list_fits_one_hosted_reply(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, tool: str, fmt: str, times: int
) -> None:
    reg = registry if times == 1 else _Grown(registry, times)
    out = CALLS[tool](reg, _FetchedEngine(reg), fmt)
    assert not (isinstance(out, dict) and out.get("refused")), out
    rows = out["rows"] if isinstance(out, dict) else out.splitlines()
    assert rows, f"{tool} listed nothing"
    size, cap = wire_size(out), _cap(monkeypatch)
    assert size <= cap, (
        f"{tool} ({fmt}, {len(reg)} sources) is {size:,} characters on the wire; the cap is {cap:,}"
    )


def test_list_sources_lists_every_source_in_one_short_row(registry: Registry) -> None:
    out = tools.list_sources(registry, _FetchedEngine(registry), fmt="json")
    assert isinstance(out, dict)
    assert [r[0] for r in out["rows"]] == [ds.id for ds in registry]
    assert out["columns"] == tools.LIST_SOURCES_COLUMNS
    # Every licence is named once in the notes, and a source that may not be copied with its terms' address.
    notes = " ".join(out["notes"])
    for ds in registry:
        lic = ds.entry.licence
        if not lic.redistribution:
            assert ds.id in notes and lic.terms_url in notes, ds.id


def test_unfiltered_caveats_count_each_kind_and_point_to_the_full_text(registry: Registry) -> None:
    out = tools.list_caveats(registry, fmt="json")
    assert isinstance(out, dict) and out["columns"] == ["source_id", "kinds_of_caveat"]
    assert [r[0] for r in out["rows"]] == sorted(
        {r[0] for r in out["rows"]}, key=[ds.id for ds in registry].index
    )
    one = registry.get(out["rows"][0][0])
    full = tools.list_caveats(registry, source_id=one.id, fmt="json")
    assert isinstance(full, dict)
    counted = {}
    for _sid, kind, _text in full["rows"]:
        counted[kind] = counted.get(kind, 0) + 1
    assert out["rows"][0][1] == "; ".join(f"{k} ({n})" for k, n in counted.items())
    assert "Ask list_caveats with a source_id" in out["notes"][0]
