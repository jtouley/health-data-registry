"""eval/sealed_gate.py: whether the sealed TEST workflow runs after a refresh, on synthetic files only."""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from eval import sealed_gate
from eval.scorer import TEST_SHA256
from eval.sealed_gate import Decision, decide, fingerprint, published
from eval.sealed_run import Registration, SealedRunError
from health_data_registry.build_manifest import PINNED_KEYS, build_id_of, render

ROOT = Path(__file__).resolve().parents[1]
REPO = "o/r"
REGISTERED = Registration("test/t.age", "ab" * 32, TEST_SHA256)
MODEL = "claude-synthetic"

# One file in each place the fingerprint reads.
INPUTS = [
    "src/health_data_registry/tools.py",
    "src/health_data_registry/helpers.py",
    "src/health_data_registry/adapters/socrata.py",
    "src/health_data_registry/publication_base_rates.yaml",
    "uv.lock",
    "catalog/syn.yaml",
    "contracts/syn.odcs.yaml",
    "semantic/syn.yaml",
    "transform/models/syn.sql",
    "control_plane/golive.yaml",
    "control_plane/owner_decisions/events.ndjson",
    "control_plane/readiness_runs/events.ndjson",
    "control_plane/research_tags.yaml",
    "eval/drive.py",
    "eval/drive_prompt.md",
]
UNRELATED = [
    "README.md",
    "docs/x.md",
    "tests/test_x.py",
    "scripts/x.py",
    "control_plane/crawl_slo.yaml",
    "eval/README.md",
    "eval/report.py",
    ".github/workflows/ci.yml",
    "transform/target/run_results.json",
    "src/health_data_registry/__pycache__/tools.cpython-313.pyc",
]


def write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    for rel in INPUTS:
        write(tmp_path, rel, "one\n")
    return tmp_path


def build(raw: Sequence[str] = ("aa",), snapshot: str = "s1", partial: bool = False) -> dict[str, Any]:
    entry = {"snapshot_id": snapshot, "raw_sha256": list(raw), "partial": partial, "records": None}
    return {"pinned": {"inputs": {"syn_source": entry}}}


def fp(root: Path, **kw: Any) -> str:
    args: dict[str, Any] = {"build": build(), "model": MODEL, "registration": REGISTERED, **kw}
    return fingerprint(root, args["build"], args["model"], args["registration"])[0]


@pytest.mark.parametrize("rel", INPUTS)
def test_each_file_that_can_move_an_answer_changes_the_fingerprint(checkout: Path, rel: str) -> None:
    before = fp(checkout)
    write(checkout, rel, "two\n")
    assert fp(checkout) != before


def test_a_new_file_in_the_server_changes_it(checkout: Path) -> None:
    before = fp(checkout)
    write(checkout, "src/health_data_registry/new_tool.py", "one\n")
    assert fp(checkout) != before


@pytest.mark.parametrize("rel", UNRELATED)
def test_an_unrelated_file_does_not(checkout: Path, rel: str) -> None:
    before = fp(checkout)
    write(checkout, rel, "two\n")
    assert fp(checkout) == before


@pytest.mark.parametrize(
    "change",
    [
        {"model": "claude-other"},
        {"build": build(raw=["bb"])},
        {"build": build(partial=True)},
        {"registration": Registration("test/t.age", "cd" * 32, TEST_SHA256)},
        {"registration": Registration("test/t.age", "ab" * 32, "ef" * 32)},
    ],
)
def test_the_model_the_data_and_the_labels_change_it(checkout: Path, change: dict[str, Any]) -> None:
    assert fp(checkout, **change) != fp(checkout)


def test_the_same_bytes_pulled_again_are_the_same_data(checkout: Path) -> None:
    assert fp(checkout, build=build(snapshot="s2")) == fp(checkout)
    assert fp(checkout, build=build(raw=["bb", "aa"])) == fp(checkout, build=build(raw=["aa", "bb"]))


def test_the_parts_it_hashes_exist_in_this_repository() -> None:
    for names in sealed_gate.PARTS.values():
        for name in names:
            assert (ROOT / name).exists(), name


# ------------------------------------------------------------------------------------- did the refresh publish?


def refresh_run(**kw: Any) -> dict[str, Any]:
    return {
        "id": 77,
        "path": ".github/workflows/refresh.yml",
        "head_branch": "main",
        "event": "schedule",
        "head_repository": {"full_name": REPO},
        **kw,
    }


def jobs(conclusion: str = "success") -> list[dict[str, Any]]:
    step = {"name": sealed_gate.PUBLISH_STEP, "conclusion": conclusion}
    return [{"name": "Fetch x", "steps": []}, {"name": sealed_gate.PUBLISH_JOB, "steps": [step]}]


def test_a_published_refresh_is_read_from_its_jobs() -> None:
    assert published(refresh_run(conclusion="failure"), jobs(), repository=REPO)
    assert published(refresh_run(event="workflow_dispatch"), jobs(), repository=REPO)


@pytest.mark.parametrize(
    ("run", "found"),
    [
        (refresh_run(), jobs("skipped")),
        (refresh_run(), jobs("failure")),
        (refresh_run(), [{"name": sealed_gate.PUBLISH_JOB, "steps": []}]),
        (refresh_run(), []),
        (refresh_run(head_branch="other"), jobs()),
        (refresh_run(event="pull_request"), jobs()),
        (refresh_run(path=".github/workflows/other.yml"), jobs()),
        (refresh_run(head_repository={"full_name": "fork/r"}), jobs()),
        (refresh_run(head_repository=None), jobs()),
    ],
)
def test_anything_else_published_nothing(run: dict[str, Any], found: list[dict[str, Any]]) -> None:
    assert not published(run, found, repository=REPO)


def test_the_job_and_step_it_looks_for_are_the_refreshs_own() -> None:
    doc = yaml.safe_load((ROOT / sealed_gate.REFRESH_WORKFLOW).read_text(encoding="utf-8"))
    job = next(j for j in doc["jobs"].values() if j["name"] == sealed_gate.PUBLISH_JOB)
    step = next(s for s in job["steps"] if s.get("name") == sealed_gate.PUBLISH_STEP)
    assert "export-public" in step["run"]


# ------------------------------------------------------------------------------------------------ the decision


def register(root: Path) -> None:
    write(
        root,
        "eval/sealed_test.toml",
        f'ciphertext = "test/t.age"\nciphertext_sha256 = "{"ab" * 32}"\nlabels_sha256 = "{TEST_SHA256}"\n',
    )


def never() -> Any:
    raise AssertionError("must not be read")


def ask(root: Path, comments: Sequence[str] = (), **kw: Any) -> Decision:
    args: dict[str, Any] = {
        "run": refresh_run(),
        "jobs": jobs(),
        "comments": list(comments),
        "repository": REPO,
        "attempt": "1",
        "release": build,
        "model": lambda: MODEL,
        "out": lambda _: None,
        **kw,
    }
    return decide(root, **args)


def url(n: int) -> str:
    return f"https://example.invalid/runs/{n}/attempts/1"


def intent(n: int, refresh: int = 1) -> str:
    return f"sealed-test-intent kind=evaluate set=v1 fingerprint=x refresh={refresh} run={url(n)}"


def use(n: int, fingerprint: str, outcome: str = "scored") -> str:
    return f"sealed-test-use kind=evaluate outcome={outcome} fingerprint={fingerprint} run={url(n)}"


@pytest.fixture
def ready(checkout: Path) -> Path:
    register(checkout)
    return checkout


def test_the_first_run_runs(ready: Path) -> None:
    got = ask(ready)
    assert got.run and got.fingerprint == fp(ready)
    assert (got.label_set, got.ciphertext, got.refresh_run) == ("v1", "test/t.age", 77)


def test_equal_to_the_last_scored_run_skips_and_different_runs(ready: Path) -> None:
    same, other = fp(ready), "0" * 64
    assert not ask(ready, [use(1, same)]).run
    assert not ask(ready, [use(1, other), use(2, same)]).run
    assert ask(ready, [use(1, same), use(2, other)]).run  # only the last scored one counts


def test_only_a_scored_run_sets_the_baseline(ready: Path) -> None:
    same = fp(ready)
    assert ask(ready, [use(1, same, outcome="none")]).run
    assert not ask(ready, [use(1, same), use(2, "0" * 64, outcome="none")]).run


def test_an_invalid_run_is_not_retried_until_something_changes(ready: Path) -> None:
    same = fp(ready)
    log = [use(1, same, outcome="invalid"), use(2, "0" * 64)]
    assert not ask(ready, log).run
    write(ready, "catalog/syn.yaml", "two\n")
    assert ask(ready, log).run


def test_one_run_at_most_for_a_refresh(ready: Path) -> None:
    assert not ask(ready, [intent(1, refresh=77)]).run  # its runner was lost, so it may have decrypted
    assert ask(ready, [intent(1, refresh=76)]).run


def test_a_run_that_stopped_before_decrypting_is_not_a_use(ready: Path) -> None:
    assert ask(ready, [intent(1, refresh=77), f"sealed-test-unused kind=evaluate run={url(1)}", ""]).run


def test_a_rerun_by_hand_starts_nothing(ready: Path) -> None:
    assert not ask(ready, attempt="2", release=never, model=never).run


def test_a_refresh_that_published_nothing_starts_nothing(ready: Path) -> None:
    assert not ask(ready, jobs=jobs("skipped"), release=never, model=never).run


def test_not_set_up_reads_nothing_more_and_runs_nothing(checkout: Path) -> None:
    write(checkout, "eval/sealed_test.toml", 'ciphertext = "test/t.age"\n')
    got = ask(checkout, release=never, model=never)
    assert not got.run and "not set up yet" in got.reason


# ------------------------------------------------------------------------------------- the release and the CLI


class Tag:
    def __init__(self, name: str) -> None:
        self.name, self.target_commit = name, f"commit-of-{name}"


class Hub:
    def __init__(self, tags: list[str], doc: bytes = b"") -> None:
        self.tags, self.doc, self.asked = [Tag(t) for t in tags], doc, ""

    def list_repo_refs(self, repo: str, **_: Any) -> Any:
        return self

    def hf_hub_download(self, repo: str, name: str, *, revision: str, local_dir: str, **_: Any) -> str:
        self.asked = f"{repo} {name} {revision}"
        path = Path(local_dir) / name
        path.write_bytes(self.doc)
        return str(path)


def build_json() -> bytes:
    pinned: dict[str, Any] = {k: {} for k in PINNED_KEYS}
    pinned["manifest_version"] = 1
    pinned["code"] = {"commit": "a" * 40, "uv_lock_sha256": "b" * 64, "uncommitted_sha256": None}
    pinned["engines"] = {k: None for k in ("python", "dbt-core", "dbt-duckdb", "duckdb")}
    return render({"build_id": build_id_of(pinned), "pinned": pinned, "verdict": {"status": "pass"}})


def test_the_newest_releases_build_is_read_at_its_commit() -> None:
    hub = Hub(["release-2026-01-01", "release-2026-02-01", "v1"], build_json())
    got = sealed_gate.published_build("own", api=hub)
    assert got["pinned"]["inputs"] == {}
    assert hub.asked == "own/health-data-registry build.json commit-of-release-2026-02-01"


def test_a_hub_with_no_release_is_refused() -> None:
    with pytest.raises(SealedRunError):
        sealed_gate.published_build(api=Hub(["v1"]))


def test_the_answering_model_is_the_configs(tmp_path: Path) -> None:
    config = yaml.safe_load((ROOT / "control_plane" / "golive.yaml").read_text(encoding="utf-8"))
    assert sealed_gate.answering_model(ROOT) == config["ci"]["answerer_model"]
    del config["ci"]
    write(tmp_path, "control_plane/golive.yaml", yaml.safe_dump(config))
    with pytest.raises(SealedRunError):
        sealed_gate.answering_model(tmp_path)


def run_main(
    root: Path, monkeypatch: pytest.MonkeyPatch, release: Any = build, comments: Sequence[str] = ()
) -> tuple[int, str, str]:
    shutil.copy(ROOT / "control_plane" / "golive.yaml", root / "control_plane" / "golive.yaml")
    write(root, "run.json", json.dumps(refresh_run()))
    write(root, "jobs.jsonl", "".join(json.dumps(j) + "\n" for j in jobs()))
    write(root, "comments.jsonl", "".join(json.dumps(c) + "\n" for c in comments))
    out, summary = root / "out", root / "summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("HDR_HF_OWNER", raising=False)
    argv = ["--run", str(root / "run.json"), "--jobs", str(root / "jobs.jsonl")]
    argv += ["--comments", str(root / "comments.jsonl"), "--repository", REPO, "--attempt", "1"]
    code = sealed_gate.main([*argv, "--root", str(root)], release=release)
    return code, out.read_text() if out.exists() else "", summary.read_text() if summary.exists() else ""


def test_main_writes_the_workflows_outputs(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, out, summary = run_main(ready, monkeypatch)
    values = dict(line.split("=", 1) for line in out.splitlines())
    assert code == 0 and values["run"] == "true" and summary
    assert values["refresh_run"] == "77" and values["label_set"] == "v1"
    assert len(values["fingerprint"]) == 64


def test_main_ends_green_when_not_set_up(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write(checkout, "eval/sealed_test.toml", "")
    code, out, _ = run_main(checkout, monkeypatch, release=never)
    assert code == 0 and "run=false\n" in out


@pytest.mark.parametrize("error", [SealedRunError("no release"), OSError("hub down")])
def test_main_fails_closed_when_the_release_cannot_be_read(
    ready: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    def broken() -> Any:
        raise error

    code, out, _ = run_main(ready, monkeypatch, release=broken)
    assert code == 1 and out == ""
    assert capsys.readouterr().out.startswith("::error::")
