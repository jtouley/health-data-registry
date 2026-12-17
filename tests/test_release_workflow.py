"""release.yml's manual path: a maintainer starts "Release" with a version, and the run tags main and releases it.

A tag pushed by hand still releases as before (the push path). The manual path exists because only a person with git
credentials can push a tag, and a tag created with the run's GITHUB_TOKEN starts no other workflow, so the run
dispatches the tag-triggered deploys itself.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"
reads_workflows = pytest.mark.skipif("MUTANT_UNDER_TEST" in os.environ, reason=".github/ is not in mutants/")
pytestmark = reads_workflows

VERSION_RE = "^v[0-9]+\\.[0-9]+\\.[0-9]+$"
SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")


def _load(name: str) -> dict[Any, Any]:
    data = yaml.safe_load((WF / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _runs(job: dict[str, Any]) -> list[str]:
    return [s["run"] for s in job.get("steps", []) if "run" in s]


@pytest.fixture(scope="module")
def release() -> dict[Any, Any]:
    return _load("release.yml")


def test_release_starts_by_hand_with_a_version_or_on_a_pushed_tag(release: dict[Any, Any]) -> None:
    on = release[True]  # PyYAML reads `on:` as True
    assert on["push"] == {"tags": ["v*.*.*"]}
    version = on["workflow_dispatch"]["inputs"]["version"]
    assert version["required"] is True and version["type"] == "string"
    assert release["permissions"] == {"contents": "read"}


def test_both_paths_check_main_and_ci_with_the_shared_workflow(release: dict[Any, Any]) -> None:
    verify = release["jobs"]["verify"]
    assert verify["uses"] == "./.github/workflows/verify-main-ci.yml"
    assert verify["permissions"] == {"actions": "read", "contents": "read"}
    # A pushed tag must be a vX.Y.Z tag; a manual run must start from main, whose head commit gets tagged.
    assert verify["with"]["tag"] == "${{ github.event_name == 'push' }}"
    cond = verify["if"]
    assert (
        "github.event_name == 'push' && github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v')"
        in cond
    )
    assert "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'" in cond


def test_the_version_is_checked_before_anything_is_tagged(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    resolve = jobs["resolve"]
    assert _needs(resolve) == ["verify"]
    assert resolve["permissions"] == {"contents": "read"}
    assert resolve["outputs"]["tag"]
    run = "\n".join(_runs(resolve))
    env = {k: v for s in resolve["steps"] for k, v in s.get("env", {}).items()}
    # The input reaches the shell only through env, and is checked against vX.Y.Z before any use.
    assert env["VERSION"] == "${{ inputs.version }}"
    assert VERSION_RE in run
    # pyproject.toml's version must be the input's, read without running repository code.
    assert "tomllib" in run and '"v$version" != "$TAG"' in run
    # An existing tag is refused: a release is never re-tagged or moved.
    assert 'git/ref/tags/$TAG"' in run and "already exists" in run


def test_the_tag_is_made_by_the_one_job_that_can_write(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    tag = jobs["create-tag"]
    assert tag["if"] == "github.event_name == 'workflow_dispatch'"
    assert _needs(tag) == ["resolve"]
    assert tag["permissions"] == {"contents": "write"}
    # No checkout and no repository code in the job that holds contents: write.
    assert not any("checkout" in s.get("uses", "") for s in tag["steps"])
    run = "\n".join(_runs(tag))
    assert "scripts/" not in run and "uv " not in run
    # An annotated tag object on the verified commit, then its ref; the existence check runs again just before.
    assert 'git/tags"' in run and "-f type=commit" in run and '-f object="$GITHUB_SHA"' in run
    assert 'git/refs"' in run and '-f ref="refs/tags/$TAG"' in run
    assert "already exists" in run
    others = {name for name, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"}
    # The provenance generator's unused upload job and the GitHub release need it too; nothing else.
    assert others == {"create-tag", "provenance", "release"}


def test_the_build_waits_for_the_tag_and_uses_the_checked_version(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    build = jobs["build"]
    assert {"verify", "resolve", "create-tag"} <= set(_needs(build))
    assert "needs.resolve.result == 'success'" in build["if"]
    assert "needs.create-tag.result == 'success'" in build["if"]
    for name in ("build", "release"):
        tags = [s["env"]["TAG"] for s in jobs[name]["steps"] if "TAG" in s.get("env", {})]
        assert tags and set(tags) == {"${{ needs.resolve.outputs.tag }}"}, name
    assert "resolve" in _needs(jobs["release"])


def test_a_manual_release_dispatches_the_tag_triggered_deploys(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    dispatch = jobs["dispatch-deploys"]
    assert dispatch["if"] == "github.event_name == 'workflow_dispatch'"
    assert {"resolve", "release"} <= set(_needs(dispatch))
    assert dispatch["permissions"] == {"actions": "write"}
    run = "\n".join(_runs(dispatch))
    # Every other workflow a pushed tag starts, run on the new tag (their environments allow only v* tags).
    pushed = {
        p.name
        for p in WF.glob("*.yml")
        if p.name != "release.yml" and "tags" in (_load(p.name)[True].get("push") or {})
    }
    assert pushed == {"deploy-space.yml", "npm-publish.yml"}
    for name in pushed:
        assert f'gh workflow run {name} --repo "$GITHUB_REPOSITORY" --ref "$TAG"' in run
        assert "workflow_dispatch" in _load(name)[True], name


def test_npm_publish_by_hand_runs_on_a_release_tag_only() -> None:
    npm = _load("npm-publish.yml")
    test = npm["jobs"]["test"]
    run = "\n".join(_runs(test))
    assert VERSION_RE in run and '"$GITHUB_REF_TYPE" = "tag"' in run


@pytest.mark.parametrize("name", ["release.yml", "npm-publish.yml"])
def test_no_expression_reaches_a_shell_and_every_action_is_pinned(name: str) -> None:
    data = _load(name)
    for job_id, job in data["jobs"].items():
        for run in _runs(job):
            assert "${{" not in run, (name, job_id)
        for step in job.get("steps", []):
            if "uses" in step:
                assert SHA_PIN.match(step["uses"]), (name, job_id, step["uses"])
        uses = job.get("uses", "")
        assert not uses or uses.startswith("./") or uses.startswith("slsa-framework/"), (name, job_id)
