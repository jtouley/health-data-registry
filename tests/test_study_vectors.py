"""The study manifest's test vectors, migration steps and worked example (#905, third slice).

The vectors are tiny hand-written synthetic manifests (hard rule 5) frozen in tests/fixtures/study_manifest/, each
with the digest its canonical bytes must give, so any reader, in any language, can check its own canonical form
against them. A change to the canonical form, or to a vector, fails here. The worked example in
docs/dev/study-manifest.md is run as written, so the page can't drift from the code.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import study_manifest as sm

ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "tests" / "fixtures" / "study_manifest"


def _vectors() -> dict[str, Any]:
    expected = json.loads((VECTORS / "expected.json").read_text())
    assert expected, "no vectors"
    return expected


@pytest.mark.parametrize("name", sorted(json.loads((VECTORS / "expected.json").read_text())))
def test_each_vector_gives_its_frozen_digest(name: str) -> None:
    want = _vectors()[name]
    doc = json.loads((VECTORS / name).read_text())
    migrated = sm.migrate(doc)
    assert sm.digest(migrated) == want["digest_after_migration"], name
    if want["schema_version"] == sm.SCHEMA_VERSION:
        assert sm.digest(doc) == want["digest_after_migration"]


def test_a_0_1_0_manifest_migrates_without_changing_the_study() -> None:
    old = json.loads((VECTORS / "v0_1_0_study.json").read_text())
    new = sm.migrate(old)
    assert new["schema_version"] == sm.SCHEMA_VERSION
    assert {k: v for k, v in new.items() if k != "schema_version"} == {
        k: v for k, v in old.items() if k != "schema_version"
    }
    assert sm.migrate(new) == new  # migrating twice changes nothing
    assert sm.verify(old, new)["verdict"] == "same"
    assert old["schema_version"] == "0.1.0"  # the file read is never changed


def test_a_revision_vector_points_to_its_original() -> None:
    original = json.loads((VECTORS / "v0_2_0_study.json").read_text())
    revision = json.loads((VECTORS / "v0_2_0_revision.json").read_text())
    assert revision["revision_of"] == sm.digest(original)
    report = sm.verify(original, revision, names={"toy_cases": "CDC NNDSS Weekly Data"})
    assert report["verdict"] == "different"
    assert "CDC NNDSS Weekly Data was read from a newer copy" in " ".join(report["said"])


def test_a_version_with_no_migration_step_is_refused() -> None:
    doc = json.loads((VECTORS / "v0_1_0_study.json").read_text())
    doc["schema_version"] = "0.0.9"
    with pytest.raises(sm.StudyManifestError, match="no migration"):
        sm.migrate(doc)
    doc["schema_version"] = "1.0.0"
    with pytest.raises(sm.StudyManifestError, match="newer"):
        sm.migrate(doc)


def test_the_worked_example_runs_and_the_docs_show_it_as_written() -> None:
    import runpy

    example = ROOT / "docs" / "dev" / "study_manifest_example.py"
    scope = runpy.run_path(str(example))
    assert scope["report"]["verdict"] == "different"
    assert any("newer copy" in s for s in scope["report"]["said"])
    page = (ROOT / "docs" / "dev" / "study-manifest.md").read_text()
    blocks = re.findall(r"```python\n(.*?)```", page, re.DOTALL)
    assert blocks == [example.read_text()], "docs/dev/study-manifest.md must show the example file as it is"
