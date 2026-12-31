"""release.yml's manual path: a maintainer starts "Release" from main with a version, and the run checks and tags it.

A tag pushed by hand still releases as before. The manual run ("cut") only checks and tags, then starts release.yml,
deploy-space.yml and npm-publish.yml on the new tag, because a tag created with the run's GITHUB_TOKEN starts no
workflow while a workflow_dispatch made with it does. So every release is built, signed and published from its tag's
ref, and the pypi, space and npm environments stay tags-only.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"

VERSION_RE = "^v[0-9]+\\.[0-9]+\\.[0-9]+$"
SHA_PIN = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
CUT = "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
TAG_REF = "github.ref_type == 'tag' && startsWith(github.ref, 'refs/tags/v')"
CUT_JOBS = {"verify-cut", "resolve", "create-tag", "dispatch"}
RELEASE_JOBS = {"verify", "build", "sbom", "slsa-pin", "provenance", "sign", "release", "pypi"}


def _load(name: str) -> dict[Any, Any]:
    data = yaml.safe_load((WF / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _runs(job: dict[str, Any]) -> list[str]:
    return [s["run"] for s in job.get("steps", []) if "run" in s]


def _ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    out: set[str] = set()
    todo = _needs(jobs[name])
    while todo:
        n = todo.pop()
        if n not in out:
            out.add(n)
            todo += _needs(jobs[n])
    return out


@pytest.fixture(scope="module")
def release() -> dict[Any, Any]:
    return _load("release.yml")


def test_release_starts_by_hand_with_a_version_or_on_a_pushed_tag(release: dict[Any, Any]) -> None:
    on = release[True]  # PyYAML reads `on:` as True
    assert on["push"] == {"tags": ["v*.*.*"]}
    version = on["workflow_dispatch"]["inputs"]["version"]
    assert version["required"] is True and version["type"] == "string"
    assert release["permissions"] == {"contents": "read"}
    assert set(release["jobs"]) == {"check-ref", "report-failure"} | CUT_JOBS | RELEASE_JOBS


def test_a_manual_run_on_the_wrong_ref_fails_loudly(release: dict[Any, Any]) -> None:
    check = release["jobs"]["check-ref"]
    # Every run starts here, unconditionally, with no token: a skipped run would look like a release that worked.
    assert "if" not in check and "needs" not in check and check["permissions"] == {}
    run = "\n".join(_runs(check))
    assert '"$GITHUB_REF" = "refs/heads/main"' in run
    # A run on a tag (the one a cut starts) must name that tag as its version.
    assert '"$GITHUB_REF_TYPE" = "tag" ] && [ "$VERSION" = "$GITHUB_REF_NAME"' in run
    assert "::error::Run Release from main" in run and "exit 1" in run
    for name in ("verify-cut", "verify"):
        assert _needs(release["jobs"][name]) == ["check-ref"], name


def test_the_release_chain_is_the_pushed_tag_chain_and_never_follows_a_skipped_job(
    release: dict[Any, Any],
) -> None:
    jobs = release["jobs"]
    verify = jobs["verify"]
    assert verify["uses"] == "./.github/workflows/verify-main-ci.yml"
    assert verify["if"] == TAG_REF and verify["with"]["tag"] is True
    # GitHub skips a job whose ancestor was skipped, even past an `if:` on a job between (actions/runner#491), so
    # nothing a release needs may sit below a job that the other way in skips.
    for name in RELEASE_JOBS - {"verify"}:
        assert _ancestors(jobs, name) & CUT_JOBS == set(), name
        assert "if" not in jobs[name], name
        for step in jobs[name].get("steps", []):
            assert step.get("env", {}).get("TAG", "${{ github.ref_name }}") == "${{ github.ref_name }}", name
    assert _needs(jobs["build"]) == ["verify"]


def test_a_cut_checks_everything_before_it_tags(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    cut = jobs["verify-cut"]
    assert cut["if"] == CUT
    assert cut["uses"] == "./.github/workflows/verify-main-ci.yml" and cut["with"]["tag"] is False
    assert cut["permissions"] == {"actions": "read", "contents": "read"}
    resolve = jobs["resolve"]
    assert _needs(resolve) == ["verify-cut"] and resolve["permissions"] == {"contents": "read"}
    steps = resolve["steps"]
    run = "\n".join(_runs(resolve))
    # The input reaches the shell only through env and is checked against vX.Y.Z before any other use.
    [version] = [s for s in steps if s.get("id") == "version"]
    assert version["env"] == {"VERSION": "${{ inputs.version }}"}
    assert VERSION_RE in version["run"]
    # pyproject.toml read in isolated mode, so nothing in the checkout is imported.
    assert "python3 -I -c 'import tomllib" in version["run"] and '"v$version" != "$VERSION"' in version["run"]
    # The CHANGELOG section the release run's build will need, with no token in that step.
    [notes] = [s for s in steps if "changelog.py notes" in s.get("run", "")]
    assert "GH_TOKEN" not in notes.get("env", {})
    # The tag must not exist yet; the token is in that step alone.
    assert [s for s in steps if "GH_TOKEN" in s.get("env", {})] == [
        s for s in steps if 'git/ref/tags/$TAG"' in s.get("run", "")
    ]
    assert "already exists" in run


def test_the_tag_is_made_by_the_one_job_that_can_write(release: dict[Any, Any]) -> None:
    jobs = release["jobs"]
    tag = jobs["create-tag"]
    assert _needs(tag) == ["resolve"]
    assert tag["permissions"] == {"contents": "write"}
    assert not any("checkout" in s.get("uses", "") for s in tag["steps"])
    run = "\n".join(_runs(tag))
    assert "scripts/" not in run and "uv " not in run
    assert 'git/tags"' in run and "-f type=commit" in run and '-f object="$GITHUB_SHA"' in run
    assert 'git/refs"' in run and '-f ref="refs/tags/$TAG"' in run
    writers = {name for name, job in jobs.items() if job.get("permissions", {}).get("contents") == "write"}
    # The provenance generator's unused upload job and the GitHub release need it too; nothing else.
    assert writers == {"create-tag", "provenance", "release"}


def test_a_cut_starts_every_tag_triggered_workflow_on_the_new_tag(release: dict[Any, Any]) -> None:
    dispatch = release["jobs"]["dispatch"]
    assert set(_needs(dispatch)) == {"resolve", "create-tag"}
    assert dispatch["permissions"] == {"actions": "write"}
    run = "\n".join(_runs(dispatch))
    pushed = {p.name for p in WF.glob("*.yml") if "tags" in (_load(p.name)[True].get("push") or {})}
    assert pushed == {"release.yml", "deploy-space.yml", "npm-publish.yml"}
    for name in pushed:
        assert f'gh workflow run {name} --repo "$GITHUB_REPOSITORY" --ref "$TAG"' in run, name
        assert "workflow_dispatch" in _load(name)[True], name
    assert '-f version="$TAG"' in run
    assert "::notice::" in run  # where to follow the runs it started


def test_npm_publish_checks_main_and_ci_first_however_it_starts() -> None:
    npm = _load("npm-publish.yml")
    jobs = npm["jobs"]
    verify = jobs["verify"]
    assert verify["uses"] == "./.github/workflows/verify-main-ci.yml" and verify["with"]["tag"] is True
    assert verify["permissions"] == {"actions": "read", "contents": "read"}
    assert "if" not in verify  # a wrong ref fails inside verify, not by skipping
    for name in jobs.keys() - {"verify"}:
        assert "verify" in _ancestors(jobs, name), name
    run = "\n".join(_runs(jobs["test"]))
    assert VERSION_RE in run and '"$GITHUB_REF_TYPE" = "tag"' in run


@pytest.mark.parametrize("name", ["release.yml", "npm-publish.yml", "deploy-space.yml"])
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


def test_every_dispatched_workflow_refuses_a_ref_that_is_not_a_release_tag() -> None:
    # A cut dispatches these with GITHUB_TOKEN, which can start workflow_dispatch; each must turn down any other ref
    # with a visible failure, never a quiet skip.
    space = _load("deploy-space.yml")["jobs"]
    refuse = space["refuse"]
    assert refuse["if"] == "github.ref_type != 'tag' || !startsWith(github.ref, 'refs/tags/v')"
    assert refuse["permissions"] == {} and "exit 1" in "\n".join(_runs(refuse))
    assert space["verify"]["if"] == TAG_REF and space["verify"]["with"]["tag"] is True
    npm = _load("npm-publish.yml")["jobs"]
    assert (
        "if" not in npm["verify"] and npm["verify"]["with"]["tag"] is True
    )  # verify-main-ci fails a non-tag ref
    release = _load("release.yml")["jobs"]
    assert "if" not in release["check-ref"] and release["verify"]["with"]["tag"] is True


@pytest.mark.parametrize(
    ("name", "title", "watched", "ref"),
    [
        (
            "release.yml",
            "Release failed",
            {"check-ref"} | CUT_JOBS | RELEASE_JOBS,
            "(github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/v'))",
        ),
        ("deploy-space.yml", "Space deploy failed", {"verify", "deploy", "keep-live"}, TAG_REF),
    ],
)
def test_a_failed_release_or_deploy_opens_or_updates_one_issue(
    name: str, title: str, watched: set[str], ref: str
) -> None:
    """#530: a refused tag or a failed build, upload or deploy opens one issue, or comments on the open one. Only the
    report job may write issues, and it waits for every job but deploy-space's refuse (a wrong ref, already loud)."""
    data = _load(name)
    assert data["permissions"] == {"contents": "read"}
    jobs = data["jobs"]
    report = jobs["report-failure"]
    assert set(_needs(report)) == watched
    assert report["if"] == "${{ failure() && " + ref + " }}"
    assert report["permissions"] == {"contents": "read", "issues": "write"}
    writers = {j for j, job in jobs.items() if "issues" in job.get("permissions", {})}
    assert writers == {"report-failure"}
    checkout, step = report["steps"]
    assert checkout["with"]["sparse-checkout"] == "scripts/alert_issue.sh"
    assert step["env"]["TITLE"] == title and "github.token" in step["env"]["GH_TOKEN"]
    run = step["run"]
    assert "${{" not in run
    assert "scripts/alert_issue.sh " in run  # tests/test_alert_issue.py: what it opens or comments on


def test_npm_publishes_by_trusted_publishing_alone() -> None:
    """v0.1.2 published by OIDC (npm's trusted publisher), so no workflow reads a publish token any more (#1036)."""
    jobs = _load("npm-publish.yml")["jobs"]
    text = (WF / "npm-publish.yml").read_text(encoding="utf-8")
    assert "NPM_FIRST_PUBLISH_TOKEN" not in text and "NODE_AUTH_TOKEN" not in text
    npm = jobs["npm"]
    assert npm["environment"]["name"] == "npm"
    assert npm["permissions"]["id-token"] == "write"  # OIDC publishes, and provenance needs it
    [publish] = [s for s in npm["steps"] if s.get("name") == "Publish"]
    assert publish["run"].strip() == "npm publish --provenance --access public"
    assert "env" not in publish


def test_the_slsa_generator_tag_is_checked_against_the_reviewed_commit(release: dict[Any, Any]) -> None:
    """The generator is called by tag (it verifies its own ref), so provenance waits for a check that the tag still
    names the commit in the uses: line's comment (#1046)."""
    jobs = release["jobs"]
    pin = jobs["slsa-pin"]
    assert pin["permissions"] == {} and _needs(pin) == ["verify"] and "if" not in pin
    assert "slsa-pin" in _needs(jobs["provenance"])
    env = pin["steps"][0]["env"]
    uses = jobs["provenance"]["uses"]
    assert uses.endswith("@" + env["GENERATOR_TAG"]) and env["REPO"].endswith(
        "slsa-framework/slsa-github-generator"
    )
    text = (WF / "release.yml").read_text(encoding="utf-8")
    assert (
        f"tag {env['GENERATOR_TAG']} = {env['REVIEWED']}" in text
    )  # the comment beside uses: names the same commit
    assert 'if [ "$commit" != "$REVIEWED" ]; then' in pin["steps"][0]["run"]


def test_sbom_runs_in_its_own_job_isolated_from_build(release: dict[Any, Any]) -> None:
    """Unpinned transitive dependencies of cyclonedx-bom must not run inside the build job before dist hashing."""
    jobs = release["jobs"]
    build_runs = "\n".join(_runs(jobs["build"]))
    assert "cyclonedx" not in build_runs and "uvx" not in build_runs
    sbom = jobs["sbom"]
    assert _needs(sbom) == ["verify"]
    assert "cyclonedx" in "\n".join(_runs(sbom))
    assert "sbom" in _needs(jobs["release"])
    assert "sbom" in _needs(jobs["report-failure"])


def test_no_third_party_package_runs_with_write_access_to_the_repository() -> None:
    """npx fetches and runs mcpb, so its job holds contents: read; the job that attaches the file runs none of it."""
    jobs = _load("npm-publish.yml")["jobs"]
    packers = {name for name, job in jobs.items() if any("npx " in run for run in _runs(job))}
    assert packers == {"pack"}
    assert jobs["pack"]["permissions"] == {"contents": "read"}
    assert _needs(jobs["mcpb"]) == ["pack"] and jobs["mcpb"]["permissions"] == {"contents": "write"}
    assert not any("uses" in s and "checkout" in s["uses"] for s in jobs["mcpb"]["steps"])


def test_the_tag_is_checked_against_every_version_that_is_published() -> None:
    run = "\n".join(_runs(_load("npm-publish.yml")["jobs"]["test"]))
    loop = re.search(r"^for v in (.*); do$", run, re.MULTILINE)
    assert loop, run
    for name in ("npm_v", "py_v", "srv_v", "mcpb_v", "pkg_v", "plugin_v"):
        assert f"${name}" in loop[1], name
    assert (
        '.packages.map((p) => p.version || "missing")' in run and "plugin/.claude-plugin/plugin.json" in run
    )


def test_npm_publish_grants_each_job_only_what_it_names() -> None:
    npm = _load("npm-publish.yml")
    assert npm["permissions"] == {}
    assert all("permissions" in job for job in npm["jobs"].values())
