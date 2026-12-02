"""The release pull request: next version, version files, CHANGELOG section and tag (scripts/release_pr.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rp() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_pr", ROOT / "scripts" / "release_pr.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["release_pr"] = mod
    spec.loader.exec_module(mod)
    return mod


CONFIG = {
    "branch": "release/next",
    "title": "Release v{version}",
    "commit_message": "release: v{version}",
    "version": {
        "source": "pyproject.toml",
        "files": [
            {"path": "pyproject.toml", "pattern": '(?m)^version = "(?P<version>[^"]+)"$', "count": 1},
            {"path": "pkg.json", "pattern": '"version": "(?P<version>[^"]+)"', "count": 2},
        ],
    },
    "types": {
        "feat": {"bump": "minor", "section": "Added"},
        "fix": {"bump": "patch", "section": "Fixed"},
        "ci": {"bump": "none", "section": None},
        "release": {"bump": "none", "section": None},
    },
    "default": {"bump": "patch", "section": "Changed"},
    "breaking": {"bump": "major", "before_1": "minor"},
    "sections": ["Added", "Changed", "Fixed"],
}


def _git(repo: Path, *args: str) -> str:
    """The script's own git runner (scripts/ may run git with fixed arguments)."""
    mod = sys.modules["release_pr"]
    return str(mod._git(repo, *args))


def _commit(repo: Path, message: str, files: dict[str, str] | None = None) -> None:
    for name, text in (files or {"log.txt": message + "\n"}).items():
        p = repo / name
        p.write_text((p.read_text() if p.exists() and name == "log.txt" else "") + text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)


def _files(version: str) -> dict[str, str]:
    return {
        "pyproject.toml": f'[project]\nname = "x"\nversion = "{version}"\n',
        "pkg.json": f'{{"version": "{version}", "dep": {{"version": "{version}"}}}}\n',
    }


@pytest.fixture
def repo(tmp_path: Path, rp: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Path:
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null",
                 "GIT_CONFIG_NOSYSTEM": "1"}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "release.yaml").write_text(yaml.safe_dump(CONFIG))
    _commit(r, "start", {"README": "x\n"})
    _commit(
        r, "chore: project files", {**_files("1.2.3"), "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n"}
    )
    return r


def _cfg(rp: ModuleType, repo: Path):  # type: ignore[no-untyped-def]
    return rp.load_config(repo / "release.yaml")


def test_the_largest_bump_since_the_last_tag_wins(rp: ModuleType, repo: Path) -> None:
    _git(repo, "tag", "v1.2.3")
    _commit(repo, "fix: a wrong rate (#3)")
    _commit(repo, "sources: a new dataset (#4)")  # an area type not listed: the default, patch
    _commit(repo, "ci: faster checks (#5)")
    p = rp.plan(_cfg(rp, repo), repo)
    assert (p.current, p.base, p.bump, p.next) == ("1.2.3", "v1.2.3", "patch", "1.2.4")
    _commit(repo, "feat(tools): a new tool (#6)")
    assert rp.plan(_cfg(rp, repo), repo).next == "1.3.0"
    _commit(repo, "fix!: drop a column (#7)")
    assert rp.plan(_cfg(rp, repo), repo).next == "2.0.0"


def test_a_breaking_change_before_1_moves_the_minor(rp: ModuleType, repo: Path) -> None:
    _commit(repo, "release: v0.4.1", _files("0.4.1"))
    # The version the project started with was 1.2.3; set to 0.4.1 by a commit that is a release: tag it.
    _git(repo, "tag", "v0.4.1")
    _commit(repo, "fix: x", {"a.txt": "a"})
    _commit(repo, "refactor: y\n\nBREAKING CHANGE: the tool's name changed", {"b.txt": "b"})
    p = rp.plan(_cfg(rp, repo), repo)
    assert (p.bump, p.next) == ("minor", "0.5.0")


def test_nothing_to_release_proposes_nothing(rp: ModuleType, repo: Path) -> None:
    _git(repo, "tag", "v1.2.3")
    _commit(repo, "ci: only CI (#9)")
    p = rp.plan(_cfg(rp, repo), repo)
    assert p.next is None
    assert "Nothing merged" in rp.body(_cfg(rp, repo), p)


def test_apply_sets_every_file_and_moves_the_unreleased_notes(rp: ModuleType, repo: Path) -> None:
    _git(repo, "tag", "v1.2.3")
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Security\n\n- hand-written note\n\n## [1.2.3] - 2026-01-01\n\nold\n"
    )
    _commit(repo, "feat: new tool (#10)", {"x.txt": "x"})
    _commit(repo, "fix: a bug (#11)", {"y.txt": "y"})
    p = rp.apply(_cfg(rp, repo), repo, "2026-12-02")
    assert p.next == "1.3.0"
    assert 'version = "1.3.0"' in (repo / "pyproject.toml").read_text()
    assert (repo / "pkg.json").read_text().count('"version": "1.3.0"') == 2
    log = (repo / "CHANGELOG.md").read_text()
    new = log.index("## [1.3.0] - 2026-12-02")
    assert log.index("## [Unreleased]") < new < log.index("- hand-written note") < log.index("## [1.2.3]")
    assert "#### Added\n\n- feat: new tool (#10)" in log and "#### Fixed\n\n- fix: a bug (#11)" in log
    assert log.count("## [Unreleased]") == 1


def test_a_file_that_drifted_stops_before_anything_is_written(rp: ModuleType, repo: Path) -> None:
    _git(repo, "tag", "v1.2.3")
    (repo / "pkg.json").write_text('{"version": "1.2.3", "dep": {"version": "9.9.9"}}\n')
    _commit(repo, "feat: x (#12)", {"x.txt": "x"})
    before = (repo / "pyproject.toml").read_text()
    with pytest.raises(rp.ReleaseConfigError, match="pkg.json"):
        rp.apply(_cfg(rp, repo), repo, "2026-12-02")
    assert (repo / "pyproject.toml").read_text() == before


def test_a_merged_release_waits_for_its_tag_and_then_is_the_base(rp: ModuleType, repo: Path) -> None:
    _git(repo, "tag", "v1.2.3")
    _commit(repo, "feat: x (#13)", {"x.txt": "x"})
    rp.apply(_cfg(rp, repo), repo, "2026-12-02")
    _commit(repo, "Release v1.3.0 (#14)", {})  # the release PR, squash-merged
    cfg = _cfg(rp, repo)
    assert rp.tag_needed(cfg, repo) == "1.3.0"
    p = rp.plan(cfg, repo)
    assert p.pending_tag and p.next is None  # never proposes 1.4.0 from the same commits
    _commit(repo, "fix: y (#15)", {"y.txt": "y"})
    assert rp.tag_needed(cfg, repo) is None  # only the merge that changed the version is tagged
    _git(repo, "tag", "v1.3.0", "HEAD~1")
    p = rp.plan(cfg, repo)
    assert (p.base, p.next, [e.subject for e in p.entries]) == ("v1.3.0", "1.3.1", ["fix: y (#15)"])


def test_the_version_the_project_started_with_is_not_a_pending_release(rp: ModuleType, repo: Path) -> None:
    _commit(repo, "feat: first (#1)", {"x.txt": "x"})
    p = rp.plan(_cfg(rp, repo), repo)
    assert not p.pending_tag and p.next == "1.3.0"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"branch": "main"}, "branch"),
        ({"title": "Release"}, "title must contain"),
        ({"default": {"bump": "huge", "section": "Changed"}}, "bump must be"),
        ({"types": {"feat": {"bump": "minor", "section": "Nowhere"}}}, "sections must list"),
        ({"version": {"source": "x.toml", "files": CONFIG["version"]["files"]}}, "version.source"),
        ({"extra": 1}, "needs exactly"),
    ],
)
def test_the_config_is_strict(rp: ModuleType, tmp_path: Path, change: dict[str, object], says: str) -> None:
    p = tmp_path / "release.yaml"
    p.write_text(yaml.safe_dump({**CONFIG, **change}))
    with pytest.raises(rp.ReleaseConfigError, match=says):
        rp.load_config(p)


def test_the_repo_config_names_every_file_that_carries_the_version(rp: ModuleType) -> None:
    cfg = rp.load_config()
    current = rp.read_version(cfg, ROOT)
    for vf in cfg.files:
        found = [m["version"] for m in vf.pattern.finditer((ROOT / vf.path).read_text(encoding="utf-8"))]
        assert found == [current] * vf.count, vf.path


def test_meta_and_body_warn_on_mutation_but_never_block(rp: ModuleType, repo: Path) -> None:
    cfg = _cfg(rp, repo)
    assert rp.meta(cfg, "1.3.0") == {
        "branch": "release/next", "title": "Release v1.3.0", "message": "release: v1.3.0",
    }  # fmt: skip
    _git(repo, "tag", "v1.2.3")
    _commit(repo, "feat: x (#16)", {"x.txt": "x"})
    text = rp.body(
        cfg, rp.plan(cfg, repo), "::warning::Open survivor issue #3: Mutation survivors from #12\n"
    )
    assert "> [!WARNING]\n> Open survivor issue #3" in text and "blocks nothing" in text


def test_the_workflow_keeps_its_token_scoped() -> None:
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "release-pr.yml").read_text(encoding="utf-8"))
    assert wf["permissions"] == {"contents": "read"}
    for name, job in wf["jobs"].items():
        assert job["environment"] == "release-pr", name
        assert "write" not in str(job.get("permissions", {})), name
        for step in job["steps"]:
            if "RELEASE_PR_TOKEN" in str(step.get("env", {})):
                assert "GH_TOKEN" in step["env"], name
        assert all(
            s.get("with", {}).get("persist-credentials") is False
            for s in job["steps"]
            if "checkout" in str(s.get("uses", ""))
        )
    tag_if = wf["jobs"]["tag"]["if"]
    assert "workflow_run.conclusion == 'success'" in tag_if and "head_branch == 'main'" in tag_if
