"""Which release an unpinned remote hub reads: the newest one this server's contracts can read (#1145).

The hub is stubbed: each release is only the manifest.json that why_unreadable reads.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import huggingface_hub
import pytest
from huggingface_hub.errors import HfHubHTTPError, RemoteEntryNotFoundError, RevisionNotFoundError

from health_data_registry.hub import Hub, HubError
from health_data_registry.registry import Dataset, Registry, load_registry

NEWER, OLDER = "999.0.0", "0.0.1"  # a contract version the server doesn't know, and one it has left behind
A, B = "cdc_sti_annual", "cdc_sti_state_rates"


@pytest.fixture(scope="module")
def shipped() -> Registry:
    return load_registry()


class Releases:
    """Tags, each a commit holding a manifest.json that says which contract version built each source."""

    def __init__(self, shipped: Registry, **releases: dict[str, str | None]) -> None:
        self.tags = {
            f"release-2026-12-{day.removeprefix('d')}": f"{n:x}" * 40 for n, day in enumerate(releases, 1)
        }
        self.manifests = {
            commit: {
                "sources": {
                    i: {
                        "hosted": True,
                        "snapshot": {"dataset": i},
                        "contract": {"version": v or shipped.get(i).contract.version},
                    }
                    for i, v in sources.items()
                },
                "files": {},
            }
            for commit, sources in zip(self.tags.values(), releases.values(), strict=True)
        }
        self.read: list[str] = []
        self.broken: set[str] = set()
        self.error: Exception = OSError("unreachable")
        self.offline = False

    def list_repo_refs(self, repo: str, **_: Any) -> Any:
        if self.offline:
            raise OSError("unreachable")
        return SimpleNamespace(tags=[SimpleNamespace(name=t, target_commit=c) for t, c in self.tags.items()])

    def download(self, repo: str, path: str, *, revision: str, local_dir: str, **_: Any) -> str:
        tag = next(t for t, c in self.tags.items() if c == revision)
        self.read.append(tag[-2:])
        if tag[-2:] in self.broken:
            raise self.error
        got = Path(local_dir) / path
        got.parent.mkdir(parents=True, exist_ok=True)
        got.write_text(json.dumps(self.manifests[revision]), encoding="utf-8")
        return str(got)


def hub(
    shipped: Registry,
    tmp_path: Path,
    rel: Releases,
    monkeypatch: pytest.MonkeyPatch,
    *ids: str,
    url: str = "",
) -> Hub:
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", rel.download)
    serves: tuple[Dataset, ...] = tuple(shipped.get(i) for i in ids or (A, B))
    return Hub(url=url or "hf://datasets/org/name", cache=tmp_path, api=rel, serves=serves)


def test_a_release_built_for_newer_contracts_gives_way_to_the_one_before(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rel = Releases(shipped, d01={A: None, B: None}, d08={A: None, B: None}, d15={A: NEWER, B: None})
    with caplog.at_level(logging.INFO, logger="health_data_registry.ops"):
        h = hub(shipped, tmp_path, rel, monkeypatch)
        assert h.revision() == "release-2026-12-08" and h.commit() == rel.tags[h.revision()]
    assert rel.read == ["15", "08"]  # nothing older is opened
    assert (
        f"release-2026-12-08 chosen over the newest, release-2026-12-15: this version can't read these sources in the newest: {A}"
        in caplog.text
    )


def test_the_newest_is_kept_when_it_reads_everything(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = Releases(shipped, d08={A: None}, d15={A: None})
    assert hub(shipped, tmp_path, rel, monkeypatch, A).revision() == "release-2026-12-15"
    assert rel.read == ["15"]


@pytest.mark.parametrize(
    ("releases", "read"),
    [
        # A server ahead of every release: older releases only hold older contracts, so none is opened.
        ({"d08": {A: OLDER, B: None}, "d15": {A: OLDER, B: None}}, ["15"]),
        # No release reads both.
        ({"d08": {A: OLDER, B: None}, "d15": {A: None, B: NEWER}}, ["15", "08"]),
        # No earlier release holds both sources: choosing one would drop a source.
        ({"d08": {A: None}, "d15": {A: NEWER, B: None}}, ["15", "08"]),
    ],
)
def test_with_no_release_that_fits_the_newest_is_read_and_refuses_per_source(
    shipped: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    releases: dict[str, dict[str, str | None]],
    read: list[str],
) -> None:
    rel = Releases(shipped, **releases)
    assert hub(shipped, tmp_path, rel, monkeypatch).revision() == "release-2026-12-15"
    assert rel.read == read


def behind(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str = ""
) -> tuple[Releases, Hub]:
    """A hub whose newest release is ahead of the server, and whose release before it is not."""
    rel = Releases(shipped, d08={A: None}, d15={A: NEWER})
    return rel, hub(shipped, tmp_path, rel, monkeypatch, A, url=url)


@pytest.mark.parametrize("day", ["15", "08"])
def test_an_unreachable_release_settles_nothing_and_the_next_question_chooses_again(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day: str
) -> None:
    rel, h = behind(shipped, tmp_path, monkeypatch)
    rel.broken = {day}
    with pytest.raises(HubError, match="could not be reached"):
        h.revision()
    rel.broken = set()
    assert h.revision() == "release-2026-12-08"


def newest_drops_b(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Releases, Hub]:
    """A hub whose newest release is ahead of the server for A and no longer holds B."""
    rel = Releases(shipped, d08={A: None, B: None}, d15={A: NEWER})
    return rel, hub(shipped, tmp_path, rel, monkeypatch)


def test_a_source_the_newest_release_dropped_is_not_read_from_an_earlier_one(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, h = newest_drops_b(shipped, tmp_path, monkeypatch)
    assert h.revision() == "release-2026-12-08" and h.why_unreadable(shipped.get(A)) is None
    why = h.why_unreadable(shipped.get(B))
    assert why is not None and why.code == "not_on_hub"


@pytest.mark.parametrize("damaged", [{"sources": []}, None, [1]])
def test_a_damaged_earlier_release_is_passed_over(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: Any
) -> None:
    rel = Releases(shipped, d01={A: None}, d08={A: None}, d15={A: NEWER})
    rel.manifests[rel.tags["release-2026-12-08"]] = damaged
    assert hub(shipped, tmp_path, rel, monkeypatch, A).revision() == "release-2026-12-01"


@pytest.mark.parametrize("gone", [RemoteEntryNotFoundError, RevisionNotFoundError])
def test_an_earlier_release_without_its_manifest_is_passed_over(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: type[HfHubHTTPError]
) -> None:
    rel = Releases(shipped, d01={A: None}, d08={A: None}, d15={A: NEWER})
    rel.broken, rel.error = (
        {"08"},
        gone("gone", response=httpx2.Response(404, request=httpx2.Request("GET", "https://example.org"))),
    )
    assert hub(shipped, tmp_path, rel, monkeypatch, A).revision() == "release-2026-12-01"


def test_a_source_a_middle_release_left_out_does_not_end_the_search(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = Releases(shipped, d01={A: None, B: None}, d08={A: None}, d15={A: NEWER, B: None})
    assert hub(shipped, tmp_path, rel, monkeypatch).revision() == "release-2026-12-01"


def test_an_offline_restart_still_refuses_a_dropped_source(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel, first = newest_drops_b(shipped, tmp_path, monkeypatch)
    assert first.why_unreadable(shipped.get(A)) is None
    rel.offline = True
    again = hub(shipped, tmp_path, rel, monkeypatch)
    why = again.why_unreadable(shipped.get(B))
    assert again.revision() == "release-2026-12-08" and why is not None and "no longer" in str(why)


def test_a_pinned_release_is_read_as_pinned(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel, h = behind(shipped, tmp_path, monkeypatch, url="hf://datasets/org/name@release-2026-12-15")
    assert h.revision() == "release-2026-12-15" and rel.read == []


def test_two_first_callers_settle_on_one_choice(
    shipped: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel, h = behind(shipped, tmp_path, monkeypatch)
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(lambda _: h.revision(), range(2)))
    assert got == ["release-2026-12-08"] * 2 and rel.read == ["15", "08"]
