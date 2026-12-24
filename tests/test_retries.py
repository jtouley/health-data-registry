# SPDX-License-Identifier: Apache-2.0
"""A refresh tries a passing failure again by itself, and never a refusal that would be the same next time."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import cli, handoff, retries
from health_data_registry.fetch import FetchRefused
from health_data_registry.naming import NotPrivate
from tests.conftest import RECORDS, raw_fetch, write_registry
from tests.handoff_helpers import FakeBuckets


def refusal(code: str, **kw: Any) -> FetchRefused:
    return FetchRefused(code, f"refused: {code}", **kw)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(retries.time, "sleep", waited.append)
    return waited


@pytest.mark.parametrize(
    "error",
    [
        refusal("timeout"),
        refusal("connect_failed"),
        refusal("http_error", status=502),
        refusal("rate_limited", status=503, retry_after=400.0),
    ],
)
def test_a_passing_fetch_failure(error: FetchRefused) -> None:
    assert retries.fetch_passing(error) == (error.retry_after or 0.0)


@pytest.mark.parametrize(
    "error",
    [
        refusal("blocked", status=403),
        refusal("blocked", status=429),
        refusal("robots_disallowed"),
        refusal("http_error", status=404),
        refusal("timeout", final=True),
        ValueError("the publisher changed its table"),
    ],
)
def test_a_permanent_refusal_is_not_tried_again(error: Exception, slept: list[float]) -> None:
    calls: list[int] = []

    def call() -> None:
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        retries.again(call, [1.0, 2.0], retries.fetch_passing, what="toy")
    assert len(calls) == 1 and slept == []


@pytest.mark.parametrize(
    ("asked", "tries", "waits"),
    [(0.0, 3, [1.0, 2.0]), (1.5, 3, [1.5, 2.0]), (60.0, 1, [])],
)
def test_the_tries_are_bounded_and_the_publishers_wait_is_kept(
    asked: float, tries: int, waits: list[float], slept: list[float]
) -> None:
    calls: list[int] = []

    def call() -> None:
        calls.append(1)
        raise refusal("rate_limited", retry_after=asked or None)

    with pytest.raises(FetchRefused):
        retries.again(call, [1.0, 2.0], retries.fetch_passing, what="toy")
    assert len(calls) == tries and slept == waits


@pytest.mark.parametrize(("status", "code", "tries"), [(None, 0, 2), (403, 1, 1)])
def test_fetch_and_the_contract_check_try_a_source_again(
    status: int | None,
    code: int,
    tries: int,
    slept: list[float],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = write_registry(tmp_path / "registry")
    monkeypatch.setenv("HDR_REGISTRY", str(root))
    monkeypatch.setenv("HDR_LAKE", str(tmp_path / "lake"))
    monkeypatch.setattr(cli, "_retry_waits", lambda _root, _source: [1.0])
    calls: list[str] = []

    def fetcher(_registry: Any, _log: Any = None) -> Any:
        def get(url: str) -> Any:
            calls.append(url)
            if status or len(calls) == 1:
                raise refusal("blocked" if status else "connect_failed", status=status)
            return raw_fetch(url, RECORDS)

        return get

    monkeypatch.setattr(cli, "_fetcher", fetcher)
    assert cli.main(["fetch", "toy_cases", "--max-rows", "5"]) == code
    assert len(calls) == tries and slept == [1.0] * (tries - 1)
    calls.clear()
    slept.clear()
    cli.main(["check-contracts", "--source", "toy_cases"])
    assert len(calls) == tries and slept == [1.0] * (tries - 1)


@pytest.mark.parametrize(
    ("error", "code", "waits"),
    [(ConnectionError("reset"), 0, [300.0]), (NotPrivate("the bucket is public"), 1, [])],
)
def test_a_hand_off_upload_is_tried_again_and_replaces_its_own_folder(
    error: Exception,
    code: int,
    waits: list[float],
    slept: list[float],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", "someone")
    lake = tmp_path / "lake"
    lake.mkdir()
    (lake / "a").write_text("a")
    (lake / "b").write_text("b")

    class Flaky(FakeBuckets):
        failed = False

        def batch_bucket_files(self, bucket_id: str, *, add: Any = None, delete: Any = None) -> None:
            if add and not self.failed:
                self.failed = True
                super().batch_bucket_files(bucket_id, add=add[:1])  # half done when it fails
                raise error
            super().batch_bucket_files(bucket_id, add=add, delete=delete)

    api = Flaky(tmp_path / "hub")
    argv = ["push", "--lake", str(lake), "--to", "runs/1/pull/toy"]
    assert handoff.main(argv, api=api) == code
    assert slept == waits
    if not code:
        assert api.paths() == ["runs/1/pull/toy/a", "runs/1/pull/toy/b"]


@pytest.mark.parametrize(("status", "passes"), [(500, True), (429, True), (401, False), (403, False)])
def test_hub_answers(status: int, passes: bool) -> None:
    error = OSError("hub")
    error.response = type("R", (), {"status_code": status})()  # type: ignore[attr-defined]
    wrapped = NotPrivate("couldn't be read")
    wrapped.__cause__ = error
    assert (retries.hub_passing(wrapped) is not None) is passes
