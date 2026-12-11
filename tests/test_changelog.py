"""scripts/changelog.py: changelog fragments in changelog.d/, assembled into CHANGELOG.md when a version is cut."""

from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def cl() -> ModuleType:
    spec = importlib.util.spec_from_file_location("changelog", ROOT / "scripts" / "changelog.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["changelog"] = mod
    spec.loader.exec_module(mod)
    return mod


HEAD = (
    "# Changelog\n\nIntro.\n\n## [Unreleased]\n\n"
    "Changes not yet in a release are in [changelog.d/](changelog.d/README.md), one file per change; "
    "`make changelog-preview` shows them together.\n"
)
FOOTER = "\n[Unreleased]: https://github.com/example/repo/commits/main\n"


def _link(version: str) -> str:
    return f"[{version}]: https://github.com/example/repo/releases/tag/v{version}\n"


def _repo(
    tmp_path: Path, fragments: dict[str, str], changelog: str = HEAD + FOOTER, *, git: bool = True
) -> Path:
    """A checkout with CHANGELOG.md and the fragments, each tracked by git (staged), as a release finds them."""
    (tmp_path / "changelog.d").mkdir()
    (tmp_path / "changelog.d" / "README.md").write_text("# not a fragment\n\nAny text.\n", encoding="utf-8")
    for name, text in fragments.items():
        (tmp_path / "changelog.d" / name).write_text(text, encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    if git:
        run_git = sys.modules["changelog"].git  # loaded by the cl fixture, which every caller takes
        run_git(tmp_path, "init", "-q")
        run_git(tmp_path, "add", "-A")
    return tmp_path


def _names(repo: Path) -> set[str]:
    return {p.name for p in (repo / "changelog.d").iterdir()}


def test_the_pointer_is_the_one_in_the_script(cl: ModuleType) -> None:
    assert cl.POINTER in HEAD


def test_the_repository_passes_its_own_check(cl: ModuleType) -> None:
    assert cl.check(ROOT) == []


def test_a_fragment_with_sections_and_continued_entries_parses(cl: ModuleType) -> None:
    notes = cl.parse("### Fixed\n\n- One fix,\n  continued.\n\n- Two.\n\n### Security\n\n- Three.\n", "f.md")
    assert notes.sections == {"Fixed": ["- One fix,\n  continued.", "- Two."], "Security": ["- Three."]}


def test_an_entry_continues_after_a_blank_line_and_keeps_it(cl: ModuleType) -> None:
    text = "### Fixed\n\n- One.\n\n  Second paragraph.\n\n\n- Two.\n\n### Added\n\n- Three.\n\n"
    notes = cl.parse(text, "f.md")
    assert notes.sections == {"Fixed": ["- One.\n\n  Second paragraph.", "- Two."], "Added": ["- Three."]}


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ("", "no entry"),
        ("- An entry with no section.\n", "before any"),
        ("### Improved\n\n- Not a Keep a Changelog section.\n", "not a section heading"),
        ("## Fixed\n\n- Wrong level.\n", "not a section heading"),
        ("### Fixed\n\n", "has no entry"),
        ("### Fixed\n\nSome prose.\n", "text outside an entry"),
        ("### Fixed\n\n  an indented line before any entry\n", "text outside an entry"),
        ("### Fixed\n\n- One.\n\tA tab-indented line.\n", "text outside an entry"),
        ("### Fixed\n- One.\n### Added\n", "has no entry"),
    ],
)
def test_a_malformed_fragment_is_refused_with_its_line(cl: ModuleType, text: str, says: str) -> None:
    with pytest.raises(cl.FragmentError, match=says):
        cl.parse(text, "changelog.d/x.md")


@pytest.mark.parametrize("name", ["Upper.md", "under_score.md", "notes.txt", "-lead.md"])
def test_a_badly_named_file_in_the_folder_is_refused(cl: ModuleType, tmp_path: Path, name: str) -> None:
    repo = _repo(tmp_path, {name: "### Fixed\n\n- One.\n"})
    assert any("not a fragment name" in p for p in cl.check(repo))


def test_hidden_files_are_ignored_and_a_symlink_is_refused(cl: ModuleType, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("# private first line\n", encoding="utf-8")
    (tmp_path / "repo").mkdir()
    repo = _repo(tmp_path / "repo", {".DS_Store": "\0binary", "x.md": "### Fixed\n\n- One.\n"}, git=False)
    assert cl.check(repo) == []
    os.symlink(outside, repo / "changelog.d" / "linked.md")
    [problem] = cl.check(repo)
    assert "symbolic link" in problem and "private" not in problem


def test_a_missing_changelog_is_a_plain_problem(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {}, git=False)
    (repo / "CHANGELOG.md").unlink()
    [problem] = cl.check(repo)
    assert problem.startswith("CHANGELOG.md: cannot be read")


def test_an_entry_under_unreleased_is_refused(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {}, HEAD + "\n### Fixed\n\n- Added straight to CHANGELOG.md.\n" + FOOTER)
    [problem] = cl.check(repo)
    assert "changelog.d/<short-name>.md" in problem


def test_a_changelog_with_no_unreleased_heading_is_refused(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {}, "# Changelog\n")
    assert any("no '## [Unreleased]' heading" in p for p in cl.check(repo))


def test_release_writes_the_version_below_unreleased_and_deletes_the_fragments(
    cl: ModuleType, tmp_path: Path
) -> None:
    older = "\n## [0.1.0] - 2026-11-01\n\n### Added\n\n- The first release.\n"
    repo = _repo(
        tmp_path,
        {
            "b-second.md": "### Added\n\n- Second added.\n",
            "a-first.md": "### Fixed\n\n- A fix.\n\n### Added\n\n- First added.\n",
        },
        HEAD + older + FOOTER,
    )
    assert cl.main(["--root", str(repo), "release", "0.2.0", "--date", "2026-12-11"]) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text == (
        HEAD
        + "\n## [0.2.0] - 2026-12-11\n\n### Added\n\n- First added.\n- Second added.\n\n### Fixed\n\n- A fix.\n"
        + older
        + FOOTER
        + _link("0.2.0")
    )
    assert _names(repo) == {"README.md"}
    assert cl.check(repo) == []  # [Unreleased] is back to its pointer alone


def test_release_with_no_released_section_keeps_the_footer_last(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"x.md": "### Security\n\n- Tighter.\n"})
    assert cl.main(["--root", str(repo), "release", "1.0.0", "--date", "2026-12-11"]) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    section = "\n## [1.0.0] - 2026-12-11\n\n### Security\n\n- Tighter.\n"
    assert text == HEAD + section + FOOTER + _link("1.0.0")


def test_release_without_an_unreleased_link_adds_no_link(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"x.md": "### Fixed\n\n- One.\n"}, HEAD)
    assert cl.main(["--root", str(repo), "release", "1.0.0", "--date", "2026-12-11"]) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text == HEAD + "\n## [1.0.0] - 2026-12-11\n\n### Fixed\n\n- One.\n"


def test_release_names_a_fragment_it_could_not_delete(
    cl: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, {"a.md": "### Fixed\n\n- One.\n", "b.md": "### Fixed\n\n- Two.\n"})
    real_unlink = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "b.md":
            raise PermissionError(self)
        real_unlink(self, missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert cl.main(["--root", str(repo), "release", "1.0.0", "--date", "2026-12-11"]) == 1
    err = capsys.readouterr().err
    assert "could not delete changelog.d/b.md" in err and "a.md" not in err
    assert "## [1.0.0] - 2026-12-11" in (repo / "CHANGELOG.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("args", "fragments", "says"),
    [
        (["v1.0.0"], {"x.md": "### Fixed\n\n- One.\n"}, "not a version"),
        (["1.0"], {"x.md": "### Fixed\n\n- One.\n"}, "not a version"),
        (["1.0.0"], {}, "nothing to release"),
        (["1.0.0"], {"x.md": "### Nope\n\n- One.\n"}, "not a section heading"),
        (["1.0.0", "--date", "2026-13-01"], {"x.md": "### Fixed\n\n- One.\n"}, "not a date YYYY-MM-DD"),
        (["1.0.0", "--date", "20261211"], {"x.md": "### Fixed\n\n- One.\n"}, "not a date YYYY-MM-DD"),
        (["1.0.0", "--date", "2026-W50-5"], {"x.md": "### Fixed\n\n- One.\n"}, "not a date YYYY-MM-DD"),
    ],
)
def test_release_refuses_and_changes_nothing(
    cl: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    fragments: dict[str, str],
    says: str,
) -> None:
    repo = _repo(tmp_path, fragments)
    before = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    date = [] if "--date" in args else ["--date", "2026-12-11"]
    assert cl.main(["--root", str(repo), "release", *args, *date]) == 1
    assert says in capsys.readouterr().err
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == before
    assert _names(repo) == {"README.md", *fragments}


def test_release_refuses_an_untracked_fragment_and_changes_nothing(
    cl: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path, {"x.md": "### Fixed\n\n- One.\n"})
    (repo / "changelog.d" / "wip-notes.md").write_text("### Added\n\n- A draft.\n", encoding="utf-8")
    before = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert cl.main(["--root", str(repo), "release", "1.0.0", "--date", "2026-12-11"]) == 1
    assert "changelog.d/wip-notes.md" in capsys.readouterr().err
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == before
    assert _names(repo) == {"README.md", "x.md", "wip-notes.md"}


def test_release_outside_a_git_checkout_is_refused(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"x.md": "### Fixed\n\n- One.\n"}, git=False)
    with pytest.raises(cl.FragmentError, match="not a git checkout"):
        cl.release(repo, "1.0.0", "2026-12-11")


def test_release_refuses_a_version_already_there(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {"x.md": "### Fixed\n\n- One.\n"},
        HEAD + "\n## [1.0.0] - 2026-11-01\n\n### Added\n\n- Old.\n",
    )
    with pytest.raises(cl.FragmentError, match="already has"):
        cl.release(repo, "1.0.0", "2026-12-11")


def test_preview_prints_unreleased_from_the_fragments(
    cl: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path, {"x.md": "### Removed\n\n- Gone.\n"})
    assert cl.main(["--root", str(repo), "preview"]) == 0
    assert capsys.readouterr().out == "## [Unreleased]\n\n### Removed\n\n- Gone.\n"


def test_the_hook_runs_the_check_on_the_files_it_reads() -> None:
    """The check is the guard that keeps entries out of CHANGELOG.md; it runs at commit and in CI's Checks job
    (pre-commit run --all-files)."""
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    [hook] = [h for repo in config["repos"] for h in repo["hooks"] if h["id"] == "changelog"]
    assert hook["entry"] == "uv run --frozen python scripts/changelog.py check"
    assert hook["stages"] == ["pre-commit"] and hook["pass_filenames"] is False
    files = re.compile(hook["files"])
    for path in ("CHANGELOG.md", "changelog.d/x.md", "changelog.d/README.md", "scripts/changelog.py"):
        assert files.search(path), path
    assert not files.search("docs/changelog.md")


def test_notes_after_the_first_release_stop_before_the_footer(cl: ModuleType, tmp_path: Path) -> None:
    """release.yml's notes: the first release is the last section, above only the footer's link definitions."""
    repo = _repo(tmp_path, {"x.md": "### Fixed\n\n- One,\n  continued.\n"})
    assert cl.main(["--root", str(repo), "release", "0.1.0", "--date", "2026-12-11"]) == 0
    assert "[Unreleased]:" in (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert cl.notes(repo, "0.1.0") == "### Fixed\n\n- One,\n  continued.\n"


def test_notes_of_an_older_section_stop_at_the_next_heading(cl: ModuleType, tmp_path: Path) -> None:
    older = "\n## [0.1.0] - 2026-11-01\n\n### Added\n\n- The first release.\n"
    newer = "\n## [0.2.0] - 2026-12-01\n\n### Fixed\n\n- A fix.\n"
    repo = _repo(tmp_path, {}, HEAD + newer + older + FOOTER, git=False)
    assert cl.notes(repo, "0.2.0") == "### Fixed\n\n- A fix.\n"
    assert cl.notes(repo, "0.1.0") == "### Added\n\n- The first release.\n"


@pytest.mark.parametrize(
    ("version", "says"),
    [("0.3.0", "no '## [0.3.0]' section"), ("0.2", "not a version"), ("0.1.0", "has no notes")],
)
def test_notes_refuse_a_missing_or_empty_section(
    cl: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str, says: str
) -> None:
    repo = _repo(tmp_path, {}, HEAD + "\n## [0.1.0] - 2026-11-01\n" + FOOTER, git=False)
    assert cl.main(["--root", str(repo), "notes", version]) == 1
    captured = capsys.readouterr()
    assert says in captured.err and captured.out == ""


def test_the_release_workflow_takes_its_notes_from_the_script() -> None:
    """release.yml's notes step runs `changelog.py notes`, and its error names the command that cuts a section."""
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
    [step] = [s for s in wf["jobs"]["release"]["steps"] if s.get("name") == "Release notes from CHANGELOG.md"]
    assert 'python3 scripts/changelog.py notes "${version}" > notes.md' in step["run"]
    assert "make changelog VERSION=${version}" in step["run"]
