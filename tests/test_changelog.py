"""scripts/changelog.py: changelog fragments in changelog.d/, assembled into CHANGELOG.md when a version is cut."""

from __future__ import annotations

import ast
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


def _unreleased(version: str) -> str:
    """The footer's [Unreleased] line once `version` is released: the changes since it (#718)."""
    return f"\n[Unreleased]: https://github.com/example/repo/compare/v{version}...HEAD\n"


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
        + _unreleased("0.2.0")
        + _link("0.2.0")
    )
    assert _names(repo) == {"README.md"}
    assert cl.check(repo) == []  # [Unreleased] is back to its pointer alone


def test_release_with_no_released_section_keeps_the_footer_last(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"x.md": "### Security\n\n- Tighter.\n"})
    assert cl.main(["--root", str(repo), "release", "1.0.0", "--date", "2026-12-11"]) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    section = "\n## [1.0.0] - 2026-12-11\n\n### Security\n\n- Tighter.\n"
    assert text == HEAD + section + _unreleased("1.0.0") + _link("1.0.0")


def test_each_release_points_unreleased_at_the_changes_since_it(cl: ModuleType, tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"x.md": "### Fixed\n\n- One.\n"})
    assert cl.main(["--root", str(repo), "release", "0.2.0", "--date", "2026-12-11"]) == 0
    (repo / "changelog.d" / "y.md").write_text("### Fixed\n\n- Two.\n", encoding="utf-8")
    cl.git(repo, "add", "-A")
    assert cl.main(["--root", str(repo), "release", "0.3.0", "--date", "2026-12-12"]) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    footer = text[text.index("\n[Unreleased]:") :]
    assert footer == _unreleased("0.3.0") + _link("0.3.0") + _link("0.2.0")
    assert "commits/main" not in text and "compare/v0.2.0" not in text
    assert cl.check(repo) == []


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


def test_a_link_definition_inside_a_section_does_not_cut_its_notes(cl: ModuleType, tmp_path: Path) -> None:
    """A reference link inside a released section is part of its notes; only the trailing footer is dropped."""
    section = "\n## [0.2.0] - 2026-12-01\n\n### Security\n\n- See [#12].\n\n[#12]: https://x/12\n\n### Fixed\n\n- A fix.\n"
    repo = _repo(tmp_path, {}, HEAD + section + FOOTER, git=False)
    assert (
        cl.notes(repo, "0.2.0")
        == "### Security\n\n- See [#12].\n\n[#12]: https://x/12\n\n### Fixed\n\n- A fix.\n"
    )


@pytest.mark.parametrize(
    ("version", "body", "says"),
    [
        (
            "0.3.0",
            "",
            "no '## [0.3.0]' section. Cut it in the release pull request with make changelog VERSION=0.3.0",
        ),
        ("0.2", "", "not a version"),
        ("0.1.0", "", "has no notes"),
        ("0.1.0", "\n### Added\n", "has no notes (no '- ' entry). Cut it"),
    ],
)
def test_notes_refuse_a_missing_or_empty_section(
    cl: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str, body: str, says: str
) -> None:
    repo = _repo(tmp_path, {}, HEAD + "\n## [0.1.0] - 2026-11-01\n" + body + FOOTER, git=False)
    assert cl.main(["--root", str(repo), "notes", version]) == 1
    captured = capsys.readouterr()
    assert says in captured.err and captured.out == ""


def test_the_script_imports_only_the_standard_library() -> None:
    """release.yml runs it with `uv run --no-project`: nothing is installed, so a third-party import breaks a release."""
    tree = ast.parse((ROOT / "scripts" / "changelog.py").read_text(encoding="utf-8"))
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert names and names <= set(sys.stdlib_module_names) | {"__future__"}, names - set(
        sys.stdlib_module_names
    )


def test_the_release_workflow_takes_its_notes_from_the_script_in_the_read_only_job() -> None:
    """The build job (read-only token, pinned Python) makes the notes and annotates the script's own message; the
    release job, which holds contents: write, only decodes them and checks out no repository code."""
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
    build, release = wf["jobs"]["build"], wf["jobs"]["release"]
    assert "permissions" not in build and wf["permissions"] == {"contents": "read"}
    [step] = [s for s in build["steps"] if s.get("name") == "Release notes from CHANGELOG.md"]
    assert (
        'uv run --no-project python scripts/changelog.py notes "${version}" > notes.md 2> notes.err'
        in step["run"]
    )
    assert "$(tail -n 1 notes.err)" in step["run"]
    assert build["outputs"]["notes"] == "${{ steps.notes.outputs.notes }}"
    steps = release["steps"]
    assert not any("checkout" in s.get("uses", "") or "scripts/" in s.get("run", "") for s in steps)
    [decode] = [s for s in steps if s.get("name") == "Release notes from the build job"]
    assert decode["env"]["NOTES"] == "${{ needs.build.outputs.notes }}"
