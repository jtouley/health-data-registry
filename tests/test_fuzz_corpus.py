"""scripts/fuzz_corpus.py: the inputs earlier fuzzing runs saved, fetched by name and added to the seeds."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = "o/r"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("fuzz_corpus", ROOT / "scripts/fuzz_corpus.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


script = _script()


def _packed(*inputs: bytes) -> bytes:
    """An artifact as ClusterFuzzLite saves one: a zip holding one tar."""
    tar_bytes, zip_bytes = io.BytesIO(), io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("../outside"))  # a name that would leave the folder is never used
        for n, data in enumerate(inputs):
            info = tarfile.TarInfo(f"./{n:016d}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with zipfile.ZipFile(zip_bytes, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("corpus.tar", tar_bytes.getvalue())
    return zip_bytes.getvalue()


def _artifact(number: int, name: str, **changes: Any) -> dict[str, Any]:
    run = {"head_branch": "main", "head_repository_id": 1, "repository_id": 1}
    made = {"id": number, "name": name, "created_at": f"2026-12-{number:02d}T00:00:00Z", "expired": False}
    return {**made, "size_in_bytes": 10, "workflow_run": run, **changes}


class Hub:
    """GitHub's artifact API: the listing asked for by name, and one download per id."""

    def __init__(self, *artifacts: dict[str, Any], zips: dict[int, bytes] | None = None) -> None:
        self.artifacts, self.zips, self.asked = artifacts, zips or {}, list[str]()

    def __call__(self, path: str) -> bytes:
        self.asked.append(path)
        if path.endswith("/zip"):
            return self.zips[int(path.split("/")[-2])]
        return json.dumps({"artifacts": [a for a in self.artifacts if f"name={a['name']}&" in path]}).encode()


@pytest.fixture
def build(tmp_path: Path) -> Path:
    folder = tmp_path / "build-out"
    folder.mkdir()
    for harness in ("fuzz_a", "fuzz_b"):
        with zipfile.ZipFile(folder / f"{harness}_seed_corpus.zip", "w") as z:
            z.writestr("seed", b"seed")
    return folder


def _run(build: Path, get: Any) -> tuple[int, dict[str, list[bytes]]]:
    out = build.parent / "seeds"
    code = script.main(["--repo", REPO, "--build", str(build), "--out", str(out)], get=get)
    found = {}
    for path in sorted(out.glob("*.zip")):
        with zipfile.ZipFile(path) as z:
            found[path.name] = sorted(z.read(n) for n in z.namelist())
    return code, found


def test_the_two_newest_sets_join_the_seeds_once_each_in_three_calls_a_harness(build: Path) -> None:
    """The newest set may come from a run that had only the seeds, so the one before it is used too."""
    hub = Hub(
        _artifact(1, "cifuzz-corpus-fuzz_a"),
        _artifact(3, "cifuzz-corpus-fuzz_a"),
        _artifact(2, "cifuzz-corpus-fuzz_a"),
        _artifact(4, "cifuzz-corpus-fuzz_b"),
        zips={
            1: _packed(b"old"),
            2: _packed(b"new", b"newer"),
            3: _packed(b"seed", b"new"),
            4: _packed(b"b"),
        },
    )
    code, seeds = _run(build, hub)
    assert code == 0 and len(hub.asked) == 5
    assert seeds == {
        "fuzz_a_seed_corpus.zip": sorted([b"seed", b"", b"new", b"newer"]),
        "fuzz_b_seed_corpus.zip": sorted([b"seed", b"", b"b"]),
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"expired": True},
        {"size_in_bytes": script.MAX_BYTES + 1},
        {"workflow_run": {"head_branch": "a-pull-request", "head_repository_id": 1, "repository_id": 1}},
        {"workflow_run": {"head_branch": "main", "head_repository_id": 2, "repository_id": 1}},
        {"workflow_run": None},
    ],
)
def test_inputs_that_are_not_mains_are_never_downloaded(build: Path, changes: dict[str, Any]) -> None:
    hub = Hub(_artifact(1, "cifuzz-corpus-fuzz_a", **changes), zips={1: _packed(b"x")})
    code, seeds = _run(build, hub)
    assert code == 0 and seeds == {} and not [p for p in hub.asked if p.endswith("/zip")]


def _damaged(at: int) -> bytes:
    good = bytearray(_packed(bytes(range(256)) * 40))
    good[at] ^= 0xFF
    return bytes(good)


# Every byte tried lies in the compressed data, where the zip's own checksum or the decompressor must notice it.
DAMAGED = {"not-a-zip": b"not a zip", "empty": b"", "cut-off": _packed(b"x")[:-30]} | {
    f"byte-{at}": _damaged(at) for at in range(41, 470, 13)
}


@pytest.mark.parametrize("bad", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_damaged_set_warns_and_costs_only_itself(
    build: Path, bad: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    hub = Hub(
        _artifact(1, "cifuzz-corpus-fuzz_a"),
        _artifact(2, "cifuzz-corpus-fuzz_b"),
        _artifact(3, "cifuzz-corpus-fuzz_b"),
        zips={1: bad, 2: _packed(b"b"), 3: bad},
    )
    code, seeds = _run(build, hub)
    assert code == 0 and seeds == {"fuzz_b_seed_corpus.zip": sorted([b"seed", b"", b"b"])}
    warned = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::warning::")]
    assert {w.split("::")[2].split(":")[0].split()[0] for w in warned} == {"fuzz_a", "fuzz_b"}


def test_a_refused_request_is_a_warning_for_every_harness(
    build: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(path: str) -> bytes:
        raise script.NoCorpus("API rate limit exceeded")

    assert _run(build, refused) == (0, {})
    assert capsys.readouterr().out.count("::warning::") == 2


def test_no_built_harness_fails(tmp_path: Path) -> None:
    assert script.main(["--repo", REPO, "--build", str(tmp_path), "--out", str(tmp_path / "s")]) == 1


@pytest.mark.parametrize("name", ["cflite_pr.yml", "cflite_batch.yml"])
def test_fuzzing_never_lists_every_artifact(name: str) -> None:
    """ClusterFuzzLite's own lookups are off: the fuzzing step holds no token, and a pull request's build looks for
    no coverage report. The saved inputs are added between the two steps."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
    job = workflow["jobs"]["fuzz"]
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    steps = job["steps"]
    (build_at,) = [n for n, s in enumerate(steps) if "/build_fuzzers@" in s.get("uses", "")]
    (seeds_at,) = [n for n, s in enumerate(steps) if "scripts/fuzz_corpus.py --repo" in s.get("run", "")]
    (fuzz_at,) = [n for n, s in enumerate(steps) if "/run_fuzzers@" in s.get("uses", "")]
    assert build_at < seeds_at < fuzz_at
    assert "${{" not in str(steps[fuzz_at]["with"]["github-token"])
    if steps[fuzz_at]["with"]["mode"] == "code-change":
        assert steps[build_at]["with"]["keep-unaffected-fuzz-targets"] is True
