"""One save makes one commit per private dataset (ingest.commit_folder): the Hub limits commits, and a job that
runs into the limit waits an hour."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import huggingface_hub
import pytest
from huggingface_hub import _commit_api, _upload_pipeline

from health_data_registry import ingest, private
from tests.ingest_helpers import FakeHub

OWNER = "someone"
SOURCE = "a_source"
STORE = f"{OWNER}/health-data-registry-private-a-source"
STATE = f"{OWNER}/health-data-registry-ops-ingest-a-source"
UNITS = "crawl_state/units/a_source/latest.json"


@pytest.fixture(autouse=True)
def _saves_as_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HDR_PRIVATE_HF_OWNER", OWNER)


def held_on_the_hub(count: int) -> dict[str, bytes]:
    answers = [f"held {i}".encode() for i in range(count)]
    return {f"private/{SOURCE}/raw/{hashlib.sha256(a).hexdigest()}": a for a in answers}


def answer(lake: Path, text: str) -> str:
    """A new saved response, and a checkpoint that names every saved one."""
    raw = private.area(lake, SOURCE) / private.RAW_DIR
    raw.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(text.encode()).hexdigest()
    (raw / sha).write_bytes(text.encode())
    (lake / UNITS).parent.mkdir(parents=True, exist_ok=True)
    (lake / UNITS).write_text(" ".join(sorted(p.name for p in raw.iterdir())), encoding="utf-8")
    return f"private/{SOURCE}/raw/{sha}"


def storage(api: Any, lake: Path) -> ingest.Storage:
    return ingest.Storage(api, lake, [SOURCE], STATE)


def test_a_save_is_one_commit_per_dataset_through_the_hubs_own_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real HfApi, with only its requests faked: its folder upload commits each batch of the files it walks,
    so a few new answers among thousands held made a commit per batch."""
    held = held_on_the_hub(3000)
    commits: list[tuple[str, list[str]]] = []

    def upload_modes(additions: Any, **_kw: Any) -> None:
        for op in additions:
            op._upload_mode, op._should_ignore = "regular", False
            op._remote_oid = op._local_oid if op.path_in_repo in held else None

    def send_commit(*, operations: Any, repo_id: str, **_kw: Any) -> Any:
        commits.append((repo_id, [op.path_in_repo for op in operations]))
        return SimpleNamespace(commit_url="url", commit_message="ingest", oid="0" * 40)

    for module in (_commit_api, _upload_pipeline):
        monkeypatch.setattr(module, "_fetch_upload_modes", upload_modes)
        monkeypatch.setattr(module, "_send_commit", send_commit)

    def download(_repo: str, *, local_dir: Path, **_kw: Any) -> None:
        for name, content in held.items() if _repo == STATE else ():
            (Path(local_dir) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(local_dir) / name).write_bytes(content)

    api: Any = huggingface_hub.HfApi(token=False)
    monkeypatch.setattr(api, "repo_info", lambda *_a, **_kw: SimpleNamespace(private=True))
    monkeypatch.setattr(api, "snapshot_download", download)
    saving = storage(api, tmp_path)
    saving.restore()
    new = [answer(tmp_path, f"new {i}") for i in range(100)]
    rows = private.area(tmp_path, SOURCE) / "year=2025.jsonl"
    rows.write_text("{}\n", encoding="utf-8")

    saving.save()

    assert [repo for repo, _ in commits] == [STORE, STATE]
    assert sorted(commits[1][1]) == sorted([*new, UNITS])  # the bytes and the checkpoint, at once


def test_what_the_dataset_holds_is_not_offered_again(tmp_path: Path) -> None:
    hub = FakeHub()
    hub.repos[STATE] = held_on_the_hub(3)
    saving = storage(hub, tmp_path)
    saving.restore()
    first = answer(tmp_path, "first")
    saving.save()
    assert hub.calls[-1][2] == (first, UNITS)
    second = answer(tmp_path, "second")
    saving.save()
    assert hub.calls[-1][2] == (second, UNITS)
    made = len(hub.commits)
    saving.save()
    assert hub.calls[-1][2] == (UNITS,) and len(hub.commits) == made  # nothing changed, so no commit


def test_an_answer_an_earlier_run_never_sent_is_sent(tmp_path: Path) -> None:
    hub = FakeHub()
    unsent = answer(tmp_path, "saved, then the run was killed")
    saving = storage(hub, tmp_path)
    saving.restore()
    saving.save()
    assert unsent in hub.repos[STATE]


@pytest.mark.parametrize(("bound", "value"), [("COMMIT_MAX_FILES", 2), ("COMMIT_MAX_BYTES", 12)])
def test_a_save_too_big_for_one_commit_sends_the_bytes_before_the_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: str, value: int
) -> None:
    monkeypatch.setattr(ingest, bound, value)
    hub = FakeHub()
    new = [answer(tmp_path, f"answer {i}") for i in range(5)]
    storage(hub, tmp_path).save()
    sent = [names for _, names in hub.commits]
    assert len(sent) > 1 and set().union(*sent) == {*new, UNITS}
    assert UNITS in sent[-1] and not any(UNITS in names for names in sent[:-1])  # the checkpoint goes last


def test_a_save_stopped_part_way_is_finished_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stops(FakeHub):
        left = 1

        def create_commit(self, **kw: Any) -> None:
            if not self.left:
                raise KeyboardInterrupt  # the job is cancelled
            self.left -= 1
            super().create_commit(**kw)

    monkeypatch.setattr(ingest, "COMMIT_MAX_FILES", 2)
    hub = Stops()
    new = [answer(tmp_path, f"answer {i}") for i in range(3)]
    saving = storage(hub, tmp_path)
    with pytest.raises(KeyboardInterrupt):
        saving.save()
    assert UNITS not in hub.repos[STATE]  # no checkpoint names a byte that isn't there
    hub.left = 10
    saving.save()
    assert set(hub.repos[STATE]) == {*new, UNITS}


class Refused(Exception):
    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"{status}")
        self.response = SimpleNamespace(status_code=status, headers=headers or {})


class TimeoutException(Exception):
    """As httpx's, which has no answer to read."""


@pytest.mark.parametrize(
    ("error", "waits"),
    [
        (Refused(429, {"ratelimit": '"api";r=0;t=3600'}), [3601.0]),
        (Refused(429, {"retry-after": "30"}), [31.0]),
        (Refused(503), [1.0]),
        (TimeoutException(), [1.0]),
        (Refused(403), None),
        (ValueError("not the Hub's"), None),
    ],
)
def test_a_commit_the_hub_did_not_take_is_sent_again_only_when_that_can_help(
    tmp_path: Path, error: Exception, waits: list[float] | None
) -> None:
    class Once(FakeHub):
        failed = False

        def create_commit(self, **kw: Any) -> None:
            if not self.failed:
                self.failed = True
                raise error
            super().create_commit(**kw)

    (tmp_path / "a").write_text("a", encoding="utf-8")
    hub, slept = Once(), []
    if waits is None:
        with pytest.raises(type(error)):
            ingest.commit_folder(hub, STATE, tmp_path, [["a"]], sleep=slept.append)
        assert hub.commits == [] and slept == []
    else:
        ingest.commit_folder(hub, STATE, tmp_path, [["a"]], sleep=slept.append)
        assert len(hub.commits) == 1 and slept == waits


def test_a_hub_that_stays_down_is_given_up_on(tmp_path: Path) -> None:
    class Down(FakeHub):
        def create_commit(self, **_kw: Any) -> None:
            raise Refused(503)

    (tmp_path / "a").write_text("a", encoding="utf-8")
    slept: list[float] = []
    with pytest.raises(Refused):
        ingest.commit_folder(Down(), STATE, tmp_path, [["a"]], sleep=slept.append)
    assert slept == list(ingest.COMMIT_RETRY_WAITS_S)
